"""Stage, attach and check audio files in the course media directory."""

from contextlib import contextmanager, ExitStack
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import json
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
    URL_FIELDS, allows_manual_binding, audio_places, audio_slots, content_nodes, match_audio_places,
    normalize_transcript, tts_transcripts,
)
from app.curriculum.constants import COURSE_AUDIO_PREFIX
from app.curriculum.models import CourseAudioAsset, Module
from app.curriculum.mp3_duration import mp3_duration_ms
from app.utils.audio import parse_audio_filename
from app.utils.db import db
from app.utils.file_security import check_audio_mime_type, validate_audio_file_upload, validate_text_file_upload

logger = logging.getLogger(__name__)

MAX_FILE_MB = 16
MAX_BATCH_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 256
_SLOT_FILENAME = re.compile(r'(\d{2,})_([a-z]+)\.mp3', re.IGNORECASE)
_ARCHIVE_MODULE = re.compile(r'^([ABC][0-2])\.(\d{2,})(?:$|[ _.\-])', re.IGNORECASE)


def _signature(slot):
    fields = (
        slot.get('kind', ''), normalize_transcript(slot.get('text'), strip_labels=False),
        str(bool(slot.get('native_speaker'))),
    )
    return sha256('\n'.join(fields).encode()).hexdigest()


def _binding_identity(slot: dict) -> dict:
    return {'signature': _signature(slot), 'text': slot['text']}


def _unused_override(slot: dict, reason: str) -> dict:
    reason = reason.strip()
    if not 0 < len(reason) <= 500:
        raise ValueError('Укажите причину, почему запись не используется (до 500 символов).')
    return {**_binding_identity(slot), 'reason': reason}


def _module_prefix(module_id):
    return f'{COURSE_AUDIO_PREFIX}{module_id}/'


def _media_root():
    return Path(current_app.config['AUDIO_UPLOAD_FOLDER']).resolve()


def _audio_path(url):
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(parse_audio_filename(url))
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


def course_audio_file_exists(url: str | None, *, size: int | None = None) -> bool:
    try:
        path = _audio_path(url)
        if path is None or not path.is_file():
            return False
        actual = path.stat().st_size
        return actual > 0 and (size is None or actual == size)
    except (OSError, RuntimeError):
        return False


def _place_id(place):
    text = place.texts or tuple(
        place.node.get(key) for key in ('question', 'prompt', 'context', 'instruction', 'title')
    )
    return sha256(json.dumps((place.key, text), ensure_ascii=False).encode()).hexdigest()


@dataclass
class AudioReport:
    slots: dict
    assets: dict
    matched: dict
    fuzzy: set
    ambiguous: set
    manual: set
    unused: dict
    missing_slots: list
    unbound_slots: list
    missing_places: list
    required_places: list
    broken_links: list
    choices: dict
    places: list
    projected_contents: dict

    @property
    def blockers(self):
        return [
            *(f'Слот №{index:02d} ({self.slots[index]["kind"]}) без актуального файла'
              for index in self.missing_slots),
            *(f'Слот №{index:02d} ({self.slots[index]["kind"]}): файл есть, но не привязан к уроку'
              for index in self.unbound_slots),
            *(f'{place.label}: обязательная запись отсутствует' for place in self.required_places),
            *self.broken_links,
        ]


def _manual_decisions(module, slots, places, transcripts):
    available = {_place_id(place): place for place in places}
    reviews = {place.key[:2]: place for place in places if place.field == 'review_audio_url'}
    manual, unused, occupied = {}, {}, set()
    for i, slot in slots.items():
        override = (module.course_audio_overrides or {}).get(str(i), {})
        if override.get('signature') != _signature(slot) or override.get('text') != slot.get('text'):
            continue
        if reason := override.get('reason'):
            unused[i] = reason
        elif (place := available.get(override.get('place'))) is not None and place.key not in occupied:
            if allows_manual_binding(slot, transcripts.get(i), place, reviews.get(place.key[:2])):
                manual[i] = [place]
                occupied.add(place.key)
    return manual, unused, occupied


def _required_without_audio(missing, places, lesson_types):
    by_lesson = {}
    for place in places:
        if place.required:
            by_lesson.setdefault(place.lesson_number, []).append(place)
    missing_keys = {place.key for place in missing}
    required = []
    for lesson_number, positions in by_lesson.items():
        unfilled = [place for place in positions if place.key in missing_keys]
        if lesson_types[lesson_number] in {'listening_quiz', 'audio_fill_blank'}:
            # A shared recording or a complete set of item clips covers the lesson.
            root = next(place for place in positions if place.path == 'content')
            others = [place for place in positions if place is not root]
            if root not in unfilled or others and len(unfilled) == 1:
                continue
        required.extend(unfilled)
    return required


def course_audio_report(module: Module, *, bind: bool = False, project: bool = False,
                        include_choices: bool = False) -> AudioReport:
    """Inspect current media or evaluate the same bindings publication will stage."""
    slots = audio_slots(module.raw_content)
    matching_assets = {
        asset.slot: asset for asset in module.audio_assets
        if asset.slot in slots and asset.slot_signature == _signature(slots[asset.slot])
    }
    assets = {
        index: asset for index, asset in matching_assets.items()
        if course_audio_file_exists(asset.url, size=asset.size_bytes)
    }
    prefix = _module_prefix(module.id)
    lessons = sorted(module.lessons, key=lambda lesson: (lesson.number, lesson.id))
    contents = {
        lesson.number: deepcopy(lesson.content) if bind or project else lesson.content for lesson in lessons
    }
    places = [
        place for lesson in lessons for place in audio_places(lesson.number, lesson.type, contents[lesson.number])
    ]
    transcripts = {index: asset.spoken_text for index, asset in matching_assets.items() if asset.spoken_text}
    manual, unused, occupied = _manual_decisions(module, slots, places, transcripts)
    unused.update({
        index: reason.strip() for index, slot in slots.items()
        if index not in manual and index not in unused
        and isinstance(reason := slot.get('unused_reason'), str) and reason.strip()
    })
    auto = match_audio_places(
        {i: slot for i, slot in slots.items() if i not in manual and i not in unused},
        [place for place in places if place.key not in occupied],
        transcripts,
    )
    matched = {**auto.matched, **manual}

    if bind or project:
        for content in contents.values():
            for _, node in content_nodes(content):
                for field in URL_FIELDS:
                    if isinstance(node.get(field), str) and node[field].startswith(prefix):
                        node[field] = None
        for index, positions in matched.items():
            if asset := assets.get(index):
                for place in positions:
                    place.node[place.field] = asset.url
        if bind:
            for lesson in lessons:
                content = contents[lesson.number]
                if content != lesson.content:
                    lesson.content = content

    loaded_urls = {asset.url for asset in assets.values()}

    def playable(url):
        return (url in loaded_urls if isinstance(url, str) and url.startswith(prefix)
                else course_audio_file_exists(url))

    missing = [place for place in places if not playable(place.url)]
    unbound = sorted(
        index for index, asset in assets.items() if index not in unused
        and not any(place.url == asset.url for place in matched.get(index, ()))
    )
    broken_links = []
    for lesson_number, content in contents.items():
        for path, node in content_nodes(content):
            for field in URL_FIELDS:
                url = node.get(field)
                if url and not playable(url):
                    broken_links.append(f'Урок №{lesson_number}, {path}.{field}: файл не найден ({url})')
    broken_links.extend(f'{place.label}: файл не найден ({place.url})'
                        for place in missing if place.url and not place.node.get(place.field))

    choices = {}
    if include_choices:
        available = {_place_id(place): place for place in missing
                     if place.key not in occupied}
        reviews = {place.key[:2]: place for place in places if place.field == 'review_audio_url'}
        for i in slots:
            if i in manual or i in unused or i in unbound or i in auto.fuzzy or i not in matched:
                choices[i] = {
                    token: place for token, place in available.items()
                    if allows_manual_binding(slots[i], transcripts.get(i), place, reviews.get(place.key[:2]))
                }
                if i in manual or i in auto.fuzzy:
                    choices[i].update((_place_id(place), place) for place in matched[i])

    return AudioReport(
        slots, assets, matched, auto.fuzzy, auto.ambiguous, set(manual), unused,
        sorted(slots.keys() - assets.keys() - unused.keys()), unbound, missing,
        _required_without_audio(missing, places, {lesson.number: lesson.type for lesson in lessons}),
        broken_links, choices, places, contents if project else {},
    )


def change_audio_binding(module, index, choice, reason):
    report = course_audio_report(module, include_choices=True)
    if index not in report.choices:
        raise ValueError('Эта запись недоступна для ручной привязки.')
    overrides = dict(module.course_audio_overrides or {})
    key = str(index)
    slot = report.slots[index]
    if choice == 'auto':
        overrides.pop(key, None)
    elif choice == 'unused':
        overrides[key] = _unused_override(slot, reason)
    elif choice in report.choices[index]:
        overrides[key] = {**_binding_identity(slot), 'place': choice}
    else:
        raise ValueError('Место уже занято или изменилось. Обновите список.')
    module.course_audio_overrides = overrides
    course_audio_report(module, bind=True)


def mark_unbound_audio_unused(module: Module, reason: str) -> int:
    report = course_audio_report(module)
    if not report.unbound_slots:
        raise ValueError('В модуле больше нет файлов без привязки.')
    module.course_audio_overrides = {
        **(module.course_audio_overrides or {}),
        **{str(index): _unused_override(report.slots[index], reason) for index in report.unbound_slots},
    }
    course_audio_report(module, bind=True)
    return len(report.unbound_slots)


def check_published_audio_change(module: Module, previous_blockers: set[str]) -> None:
    if module.is_published:
        new_blockers = [problem for problem in course_audio_report(module).blockers if problem not in previous_blockers]
        if new_blockers:
            raise ValueError('Изменение нарушит воспроизведение опубликованного урока. ' + ' '.join(new_blockers))


def load_audio_script(file: FileStorage | None) -> dict | None:
    if not file or not file.filename:
        return None
    valid, error = validate_text_file_upload(file, allowed_extensions={'json'}, max_size_mb=1)
    if not valid:
        raise ValueError(f'TTS-сценарий: {error}')
    script = json.load(file)
    if not isinstance(script, dict):
        raise ValueError('TTS-сценарий должен быть объектом JSON.')
    return script


def _sources(source, license_name, source_url):
    source, license_name, source_url = source.strip(), license_name.strip(), source_url.strip()
    if not 0 < len(source) <= 200 or not 0 < len(license_name) <= 200:
        raise ValueError('Укажите источник и лицензию, до 200 символов в каждом поле.')
    if source_url:
        parts = urlsplit(source_url)
        if len(source_url) > 2048 or parts.scheme not in ('http', 'https') or not parts.hostname or parts.username:
            raise ValueError('Укажите корректный URL источника.')
    return source, license_name, source_url or None


def _check_archive_module(name: str, module_code: str) -> None:
    match = _ARCHIVE_MODULE.match(name)
    if match:
        declared = f'{match[1].upper()}.{int(match[2]):02d}'
        if declared != module_code:
            raise ValueError(f'Архив подписан {declared}, а сейчас открыт модуль {module_code}. Выберите его архив.')


def _unpack(files, stack, staging, module_code: str):
    if len(files) != 1 or not files[0].filename.lower().endswith('.zip'):
        return files
    _check_archive_module(PurePosixPath(files[0].filename).name, module_code)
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
        if len(name.parts) > 1:
            _check_archive_module(name.parts[0], module_code)
        if entry.file_size > MAX_FILE_MB * 1024 * 1024 or not _SLOT_FILENAME.fullmatch(name.name):
            raise ValueError(f'{name.name}: ожидается NN_kind.mp3 размером до {MAX_FILE_MB} МБ.')
        target = staging / f'{len(files)}.entry'
        with archive.open(entry) as stream, target.open('wb') as output:
            copyfileobj(stream, output)
        files.append(FileStorage(stack.enter_context(target.open('rb')), filename=name.name))
    return files


def _stage_files(files, staging, slots, module_code):
    seen = set()
    for file in files:
        parsed = _SLOT_FILENAME.fullmatch(file.filename)
        if not parsed:
            raise ValueError(f'{file.filename}: ожидается имя NN_kind.mp3.')
        index = int(parsed[1])
        slot = slots.get(index)
        if not slot or slot.get('kind') != parsed[2].lower():
            raise ValueError(
                f'Файл {file.filename} не входит в список записей модуля: в {module_code} '
                f'нет записи №{index:02d} типа {parsed[2].lower()}. Возможно, выбран архив другого модуля.'
            )
        if index in seen:
            raise ValueError(f'Запись №{index:02d} указана в загрузке несколько раз.')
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
    module_code = f'{module.level.code}.{module.number:02d}'
    transcripts = tts_transcripts(script, module_code, slots) if script is not None else {}
    media_root = _media_root()
    root = media_root / 'curriculum-v2' / str(module.id)
    created = []
    try:
        with TemporaryDirectory(dir=media_root) as directory, ExitStack() as stack:
            staging = Path(directory)
            try:
                uploads = _unpack(files, stack, staging, module_code)
            except (BadZipFile, NotImplementedError, RuntimeError) as error:
                raise ValueError('Не удалось прочитать ZIP-архив.') from error
            staged = list(_stage_files(uploads, staging, slots, module_code))
            if not staged:
                raise ValueError('Пачка не содержит MP3-файлов.')
            root.mkdir(parents=True, exist_ok=True)
            by_slot = {asset.slot: asset for asset in module.audio_assets}
            for index, slot, temporary, duration in staged:
                # Saved exam editions and attempt reviews can still reference earlier files.
                name = f'{index:02d}_{slot["kind"]}_{uuid4().hex}.mp3'
                path = root / name
                temporary.replace(path)
                created.append(path)
                asset = by_slot.get(index)
                if asset is None:
                    asset = CourseAudioAsset(slot=index)
                    module.audio_assets.append(asset)
                else:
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
