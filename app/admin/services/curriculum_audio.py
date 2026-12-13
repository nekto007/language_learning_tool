"""Stage, attach and check audio files in the course media directory."""

from contextlib import contextmanager, ExitStack
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import logging
from pathlib import Path, PurePosixPath
import re
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from flask import current_app
from werkzeug.datastructures import FileStorage

from app.admin.services.curriculum_audio_matching import (
    URL_FIELDS, audio_places, audio_slots, content_nodes, match_audio_places, normalize_transcript, tts_transcripts,
)
from app.curriculum.constants import COURSE_AUDIO_PREFIX
from app.curriculum.models import CourseAudioAsset
from app.curriculum.mp3_duration import mp3_duration_ms
from app.utils.db import db
from app.utils.file_security import check_audio_mime_type, validate_audio_file_upload

logger = logging.getLogger(__name__)

MAX_FILE_MB = 16
MAX_BATCH_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 256
_SLOT_FILENAME = re.compile(r'(\d{2,})_([a-z]+)\.mp3', re.IGNORECASE)


def _signature(slot):
    fields = (slot.get('kind', ''), normalize_transcript(slot.get('text')), str(bool(slot.get('native_speaker'))))
    return sha256('\n'.join(fields).encode()).hexdigest()


def _module_prefix(module_id):
    return f'{COURSE_AUDIO_PREFIX}{module_id}/'


def _media_root():
    return Path(current_app.config['AUDIO_UPLOAD_FOLDER']).resolve()


def _audio_path(url):
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
        path = unquote(parts.path)
    except ValueError:
        return None
    if parts.scheme or parts.netloc or not path or '\x00' in path or '\\' in path:
        return None
    if path.startswith(('/static/audio/', 'static/audio/', 'audio/')):
        path = path.lstrip('/').removeprefix('static/').removeprefix('audio/')
    elif path.startswith('/'):
        return None
    root = _media_root()
    resolved = (root / path).resolve()
    return resolved if resolved.is_relative_to(root) else None


def _file_exists(url, *, size=None):
    try:
        path = _audio_path(url)
        if path is None or not path.is_file():
            return False
        actual = path.stat().st_size
        return actual > 0 and (size is None or actual == size)
    except (OSError, RuntimeError):
        return False


@dataclass
class AudioReport:
    slots: dict
    assets: dict
    matched: dict
    ambiguous: set
    missing_slots: list
    missing_places: list
    broken_links: list

    @property
    def blockers(self):
        return [
            *(f'Слот №{index:02d} ({self.slots[index]["kind"]}) без актуального файла'
              for index in self.missing_slots),
            *self.broken_links,
        ]


def course_audio_report(module, *, bind=False):
    """Report readiness and optionally bind current files to authored positions."""
    slots = audio_slots(module.raw_content)
    current_assets = {
        asset.slot: asset for asset in module.audio_assets
        if asset.slot in slots and asset.slot_signature == _signature(slots[asset.slot])
    }
    assets = {
        index: asset for index, asset in current_assets.items()
        if _file_exists(asset.url, size=asset.size_bytes)
    }
    prefix = _module_prefix(module.id)
    lessons = sorted(module.lessons, key=lambda lesson: (lesson.number, lesson.id))
    contents = {
        lesson.number: deepcopy(lesson.content) if bind else lesson.content for lesson in lessons
    }
    places = [
        place for lesson in lessons for place in audio_places(lesson.number, lesson.type, contents[lesson.number])
    ]
    transcripts = {index: asset.spoken_text for index, asset in current_assets.items() if asset.spoken_text}
    matched, ambiguous = match_audio_places(slots, places, transcripts)

    if bind:
        for content in contents.values():
            for _, node in content_nodes(content):
                for field in URL_FIELDS:
                    if isinstance(node.get(field), str) and node[field].startswith(prefix):
                        node[field] = None
        for index, positions in matched.items():
            asset = assets.get(index)
            if asset:
                for place in positions:
                    place.node[place.field] = asset.url
        for lesson in lessons:
            content = contents[lesson.number]
            if content != lesson.content:
                lesson.content = content

    missing_places = [place for place in places if not (place.node.get(place.field) or place.node.get('audio'))]
    loaded_urls = {asset.url for asset in assets.values()}
    broken_links = []
    for lesson_number, content in contents.items():
        for path, node in content_nodes(content):
            for field in URL_FIELDS:
                url = node.get(field)
                if url and not (
                    url in loaded_urls if isinstance(url, str) and url.startswith(prefix) else _file_exists(url)
                ):
                    broken_links.append(f'Урок №{lesson_number}, {path}.{field}: файл не найден ({url})')

    return AudioReport(
        slots, assets, dict(matched), ambiguous, sorted(slots.keys() - assets.keys()),
        missing_places, broken_links,
    )


def _sources(source, license_name, source_url):
    source, license_name, source_url = source.strip(), license_name.strip(), source_url.strip()
    if not 0 < len(source) <= 200 or not 0 < len(license_name) <= 200:
        raise ValueError('Укажите источник и лицензию, до 200 символов в каждом поле.')
    if source_url:
        parts = urlsplit(source_url)
        if len(source_url) > 2048 or parts.scheme not in ('http', 'https') or not parts.hostname or parts.username:
            raise ValueError('Укажите корректный URL источника.')
    return source, license_name, source_url or None


def _unpack(files, stack, staging):
    if len(files) != 1 or not files[0].filename.lower().endswith('.zip'):
        return files
    archive = stack.enter_context(ZipFile(files[0].stream))
    entries = archive.infolist()
    if len(entries) > MAX_ARCHIVE_ENTRIES or sum(entry.file_size for entry in entries) > MAX_BATCH_BYTES:
        raise ValueError('ZIP превышает лимит распакованного размера или количества файлов.')
    files = []
    for entry in entries:
        name = PurePosixPath(entry.filename)
        if name.is_absolute() or '..' in name.parts or '\\' in entry.filename:
            raise ValueError(f'Некорректный путь в ZIP: {entry.filename}')
        if entry.is_dir() or '__MACOSX' in name.parts or name.name == '.DS_Store':
            continue
        if entry.file_size > MAX_FILE_MB * 1024 * 1024 or not _SLOT_FILENAME.fullmatch(name.name):
            raise ValueError(f'{name.name}: ожидается NN_kind.mp3 размером до {MAX_FILE_MB} МБ.')
        target = staging / f'{len(files)}.entry'
        with archive.open(entry) as stream, target.open('wb') as output:
            copyfileobj(stream, output)
        files.append(FileStorage(stack.enter_context(target.open('rb')), filename=name.name))
    return files


def _stage_files(files, staging, slots):
    seen = set()
    for file in files:
        parsed = _SLOT_FILENAME.fullmatch(file.filename)
        if not parsed:
            raise ValueError(f'{file.filename}: ожидается имя NN_kind.mp3.')
        index = int(parsed[1])
        slot = slots.get(index)
        if not slot or slot.get('kind') != parsed[2].lower():
            raise ValueError(f'{file.filename}: нет подходящего слота. Для kind=word используется словарь.')
        if index in seen:
            raise ValueError(f'Слот №{index:02d} указан в пачке несколько раз.')
        seen.add(index)
        valid, error = validate_audio_file_upload(file, max_size_mb=MAX_FILE_MB)
        if not valid:
            raise ValueError(f'{file.filename}: {error}')
        mime = check_audio_mime_type(file.read(12))
        file.seek(0)
        temp_file = staging / f'{index}.mp3'
        file.save(temp_file)
        duration = mp3_duration_ms(temp_file) if mime == 'audio/mpeg' else None
        if not duration:
            raise ValueError(f'{file.filename}: не удалось прочитать звуковые кадры MP3.')
        yield index, slot, temp_file, duration


def _remove_files(paths):
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.exception('Could not remove course media file %s', path)


@contextmanager
def stage_audio_batch(module, files, *, source, license_name, source_url, admin_id, script=None):
    """Stage a batch and keep new files only if the caller commits successfully."""
    files = [file for file in files if file.filename]
    if not files:
        raise ValueError('Выберите MP3-файлы или один ZIP-архив.')
    source, license_name, source_url = _sources(source, license_name, source_url)
    slots = audio_slots(module.raw_content)
    transcripts = tts_transcripts(script, f'{module.level.code}.{module.number:02d}', slots) if script is not None else {}
    root = _media_root() / 'curriculum-v2' / str(module.id)
    root.mkdir(parents=True, exist_ok=True)
    created = []
    replaced = []
    try:
        with TemporaryDirectory(dir=root) as directory, ExitStack() as stack:
            staging = Path(directory)
            try:
                uploads = _unpack(files, stack, staging)
            except (BadZipFile, NotImplementedError, RuntimeError) as error:
                raise ValueError('Не удалось прочитать ZIP-архив.') from error
            staged = list(_stage_files(uploads, staging, slots))
            if not staged:
                raise ValueError('Пачка не содержит MP3-файлов.')
            by_slot = {asset.slot: asset for asset in module.audio_assets}
            for index, slot, temporary, duration in staged:
                name = f'{index:02d}_{slot["kind"]}_{uuid4().hex}.mp3'
                path = root / name
                temporary.replace(path)
                created.append(path)
                asset = by_slot.get(index)
                if asset is None:
                    asset = CourseAudioAsset(slot=index)
                    module.audio_assets.append(asset)
                else:
                    old_path = _audio_path(asset.url)
                    if old_path and old_path.is_relative_to(root):
                        replaced.append(old_path)
                    asset.uploaded_at = db.func.now()
                asset.slot_signature = _signature(slot)
                asset.spoken_text = transcripts.get(index)
                asset.url = _module_prefix(module.id) + name
                asset.source = source
                asset.license = license_name
                asset.source_url = source_url
                asset.size_bytes = path.stat().st_size
                asset.duration_ms = duration
                asset.uploaded_by = admin_id
            db.session.flush()
            course_audio_report(module, bind=True)
        yield sorted(index for index, _, _, _ in staged)
    except Exception:
        _remove_files(created)
        raise
    else:
        _remove_files(replaced)
