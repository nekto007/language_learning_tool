"""Read a course bundle: every upload for course levels in one archive, split into parts.

A bundle is one or more ZIP parts. Each part carries the same ``manifest.json``
except for its ``part`` number, and the manifest lists every file of the whole
bundle with its part, size and SHA-256, so a missing, extra or damaged part is
refused before anything is planned. Parts exist because a request is limited to
16 MB while the audio of one level is larger; the owner selects all parts in
one file input and the page sends them one request each.

Layout inside the parts::

    manifest.json
    modules/<any>.json                 module JSON, as in «Модули → Загрузить JSON»
    audio/<MODULE>/<file>.mp3          recordings named as the module declares them
    dictionary/<file>.csv              «Слова → Импорт переводов» format, listed in the manifest
    translations/<locale>/<file>.json  lesson translation package files
    words/<locale>/<LEVEL>.csv         course word translations of a level

Nothing here touches the database.
"""
# ruff: noqa: RUF001 -- messages are shown to the owner in Russian.
from __future__ import annotations

import json
import re
import shutil
import stat
import time
import uuid
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import BinaryIO
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo
from zlib import error as ZlibError

from flask import current_app

from app.curriculum.localizations import LOCALE_PATTERN

FORMAT = 'llt-course-bundle/1'
MANIFEST = 'manifest.json'
LEVELS = ('A0', 'A1', 'A2', 'B1', 'B2', 'C1', 'C2')
# The proxy in front of the app is known to pass 14.4 MB uploads; Flask allows 16 MB.
MAX_PART_BYTES = 16 * 1024 * 1024
MAX_PARTS = 64
MAX_FILES = 6000
MAX_TEXT_FILE = 4 * 1024 * 1024
MAX_AUDIO_FILE = 16 * 1024 * 1024
MAX_UNPACKED = 1024 * 1024 * 1024
STAGING_LIFETIME = 24 * 3600

_MODULE_CODE = r'[A-C][0-2]\.\d{2,3}'
_PATHS = (
    ('modules', re.compile(r'modules/(?P<name>[^/]+\.json)')),
    ('audio', re.compile(rf'audio/(?P<module>{_MODULE_CODE})/(?P<name>[^/]+\.mp3)')),
    ('dictionary', re.compile(r'dictionary/(?P<name>[^/]+\.csv)')),
    ('translations', re.compile(r'translations/(?P<locale>[^/]+)/(?P<name>[^/]+\.json)')),
    ('words', re.compile(r'words/(?P<locale>[^/]+)/(?P<level>[A-C][0-2])\.csv')),
)
_IGNORED = ('__MACOSX/', '.DS_Store')
_HEX64 = re.compile(r'[0-9a-f]{64}')


class BundleError(ValueError):
    """The bundle cannot be read. The message is shown to the owner."""


@dataclass(frozen=True)
class AudioEntry:
    module: str
    name: str
    part: Path
    member: str
    size: int
    sha256: str

    def read(self) -> bytes:
        with ZipFile(self.part) as archive, archive.open(self.member) as stream:
            return stream.read()


@dataclass(frozen=True)
class DictionaryFile:
    name: str
    level: str
    add_new: bool
    data: bytes


@dataclass(frozen=True)
class TranslationFile:
    locale: str
    name: str
    data: bytes


@dataclass(frozen=True)
class WordFile:
    locale: str
    level: str
    data: bytes


@dataclass
class Bundle:
    manifest: dict
    digest: str
    modules: dict[str, bytes] = field(default_factory=dict)
    audio: dict[str, list[AudioEntry]] = field(default_factory=dict)
    dictionary: list[DictionaryFile] = field(default_factory=list)
    translations: list[TranslationFile] = field(default_factory=list)
    words: list[WordFile] = field(default_factory=list)

    @property
    def levels(self) -> list[str]:
        return list(self.manifest['levels'])

    @property
    def audio_meta(self) -> dict:
        return self.manifest.get('audio') or {}

    @property
    def translation_mode(self) -> str:
        return (self.manifest.get('translations') or {}).get('mode', 'publish')


def _text(value: object, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit and '\x00' not in value


def read_manifest(raw: bytes) -> dict:
    """Validate one part's manifest."""
    try:
        manifest = json.loads(raw.decode('utf-8-sig'))
    except (UnicodeError, ValueError, RecursionError) as error:
        raise BundleError('manifest.json: ожидается JSON в UTF-8.') from error
    if not isinstance(manifest, dict) or manifest.get('format') != FORMAT:
        raise BundleError(f'manifest.json: ожидается формат {FORMAT}.')
    if not _text(manifest.get('bundle_id'), 100) or not re.fullmatch(r'[\w.\-]+', manifest['bundle_id']):
        raise BundleError('manifest.json: некорректный bundle_id.')
    levels = manifest.get('levels')
    if (not isinstance(levels, list) or not levels or len(set(levels)) != len(levels)
            or any(level not in LEVELS for level in levels)):
        raise BundleError('manifest.json: укажите уровни списком, например ["A1", "A2"].')
    parts, part = manifest.get('parts'), manifest.get('part')
    if type(parts) is not int or type(part) is not int or not 1 <= part <= parts <= MAX_PARTS:
        raise BundleError('manifest.json: некорректные part/parts.')
    files = manifest.get('files')
    if not isinstance(files, dict) or not files or len(files) > MAX_FILES:
        raise BundleError('manifest.json: нет списка файлов комплекта.')
    for path, entry in files.items():
        if (not isinstance(entry, dict) or type(entry.get('part')) is not int or not 1 <= entry['part'] <= parts
                or type(entry.get('size')) is not int or entry['size'] < 0
                or not isinstance(entry.get('sha256'), str) or not _HEX64.fullmatch(entry['sha256'])):
            raise BundleError(f'manifest.json: некорректная запись файла {path}.')
        if _kind(path) is None:
            raise BundleError(f'manifest.json: недопустимый путь {path}.')
    audio = manifest.get('audio', {})
    if not isinstance(audio, dict) or any(
            key not in ('source', 'license', 'source_url') or not isinstance(value, str) for key, value in audio.items()):
        raise BundleError('manifest.json: audio должен содержать строки source, license, source_url.')
    translations = manifest.get('translations', {})
    if not isinstance(translations, dict) or translations.get('mode', 'publish') not in ('publish', 'draft'):
        raise BundleError('manifest.json: translations.mode — publish или draft.')
    dictionary = manifest.get('dictionary', [])
    if not isinstance(dictionary, list) or any(
            not isinstance(item, dict) or not _text(item.get('file'), 200) or item.get('level') not in LEVELS
            or type(item.get('add_new', False)) is not bool for item in dictionary):
        raise BundleError('manifest.json: dictionary — список {file, level, add_new}.')
    names = [item['file'] for item in dictionary]
    if len(set(names)) != len(names):
        raise BundleError('manifest.json: файл словаря указан дважды.')
    return manifest


def _kind(path: str) -> tuple[str, re.Match] | None:
    for kind, pattern in _PATHS:
        if match := pattern.fullmatch(path):
            if 'locale' in match.groupdict() and not LOCALE_PATTERN.fullmatch(match['locale']):
                return None
            return kind, match
    return None


def _safe_member(info: ZipInfo) -> str | None:
    """The member path, None for an ignored entry. Raises on anything unsafe."""
    name = info.orig_filename
    if name != info.filename or '\\' in name or ':' in name or name.startswith('/'):
        raise BundleError(f'Недопустимый путь в архиве: {name}')
    if name.startswith(_IGNORED) or PurePosixPath(name).name == '.DS_Store':
        return None
    parts = name.rstrip('/').split('/')
    if any(part in ('', '.', '..') for part in parts):
        raise BundleError(f'Недопустимый путь в архиве: {name}')
    if stat.S_ISLNK(info.external_attr >> 16) or info.flag_bits & 1:
        raise BundleError(f'Ссылки и зашифрованные файлы недопустимы: {name}')
    if info.is_dir():
        if info.file_size:
            raise BundleError(f'Папка в архиве содержит данные: {name}')
        return None
    if info.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
        raise BundleError(f'Неподдерживаемое сжатие: {name}')
    if info.file_size > 1024 * 1024 and info.file_size > 200 * max(info.compress_size, 1):
        raise BundleError(f'Файл сжат подозрительно сильно: {name}')
    return name


def part_manifest(path: Path) -> dict:
    """Read and validate the manifest of one stored part."""
    try:
        with ZipFile(path) as archive:
            try:
                info = archive.getinfo(MANIFEST)
            except KeyError as error:
                raise BundleError('В архиве нет manifest.json — это не часть комплекта.') from error
            if info.file_size > 4 * 1024 * 1024:
                raise BundleError('manifest.json больше 4 МБ.')
            return read_manifest(archive.read(info))
    except (BadZipFile, EOFError, NotImplementedError, RuntimeError, ZlibError, OSError) as error:
        raise BundleError('Не удалось прочитать ZIP-архив.') from error


def _shared(manifest: dict) -> dict:
    return {key: value for key, value in manifest.items() if key != 'part'}


def bundle_digest(manifest: dict) -> str:
    """Identity of the bundle content: the inventory of files and their hashes."""
    inventory = sorted((path, entry['sha256']) for path, entry in manifest['files'].items())
    return sha256(json.dumps([_shared(manifest) | {'files': inventory}], sort_keys=True,
                             ensure_ascii=False).encode()).hexdigest()


def open_bundle(paths: list[Path]) -> Bundle:
    """Merge the stored parts into one bundle, checking it is complete and intact."""
    if not paths:
        raise BundleError('Выберите файлы комплекта.')
    manifests = {}
    for path in paths:
        manifest = part_manifest(path)
        if manifest['part'] in manifests:
            raise BundleError(f'Часть {manifest["part"]} выбрана дважды.')
        manifests[manifest['part']] = (path, manifest)
    first = next(iter(manifests.values()))[1]
    if any(_shared(manifest) != _shared(first) for _, manifest in manifests.values()):
        raise BundleError('Выбраны части разных комплектов. Выберите все части одного комплекта.')
    missing = sorted(set(range(1, first['parts'] + 1)) - manifests.keys())
    if missing:
        raise BundleError(f'Не хватает частей комплекта: {", ".join(map(str, missing))} из {first["parts"]}.')

    bundle = Bundle(manifest=_shared(first), digest=bundle_digest(first))
    expected = first['files']
    dictionary = {item['file']: item for item in first.get('dictionary', [])}
    seen: set[str] = set()
    unpacked = 0
    for number, (path, _manifest) in sorted(manifests.items()):
        try:
            with ZipFile(path) as archive:
                for info in archive.infolist():
                    name = _safe_member(info)
                    if name is None or name == MANIFEST:
                        continue
                    entry = expected.get(name)
                    if entry is None or entry['part'] != number:
                        raise BundleError(f'Файл {name} не указан в manifest.json для части {number}.')
                    if name in seen:
                        raise BundleError(f'Файл {name} повторяется.')
                    seen.add(name)
                    kind, match = _kind(name)
                    limit = MAX_AUDIO_FILE if kind == 'audio' else MAX_TEXT_FILE
                    if info.file_size != entry['size'] or info.file_size > limit:
                        raise BundleError(f'{name}: размер отличается от manifest.json или превышает лимит.')
                    unpacked += info.file_size
                    if unpacked > MAX_UNPACKED:
                        raise BundleError('Комплект больше 1 ГБ после распаковки.')
                    digest = sha256()
                    data = bytearray()
                    with archive.open(info) as stream:
                        while chunk := stream.read(1024 * 1024):
                            digest.update(chunk)
                            if kind != 'audio':
                                data.extend(chunk)
                    if digest.hexdigest() != entry['sha256']:
                        raise BundleError(f'{name}: файл повреждён (контрольная сумма не совпадает).')
                    _add(bundle, kind, match, bytes(data), path, name, entry, dictionary)
        except (BadZipFile, EOFError, NotImplementedError, RuntimeError, ZlibError, OSError) as error:
            raise BundleError(f'Часть {number}: не удалось прочитать ZIP-архив.') from error
    absent = sorted(expected.keys() - seen)
    if absent:
        raise BundleError('В частях нет файлов из manifest.json: ' + ', '.join(absent[:10]))
    unlisted = sorted(dictionary.keys() - {item.name for item in bundle.dictionary})
    if unlisted:
        raise BundleError('В manifest.json указаны файлы словаря, которых нет: ' + ', '.join(unlisted))
    order = {item['file']: index for index, item in enumerate(first.get('dictionary', []))}
    bundle.dictionary.sort(key=lambda item: order[item.name])
    return bundle


def _add(bundle: Bundle, kind: str, match: re.Match, data: bytes, part: Path, name: str, entry: dict,
         dictionary: dict) -> None:
    if kind == 'modules':
        bundle.modules[match['name']] = data
    elif kind == 'audio':
        bundle.audio.setdefault(match['module'], []).append(
            AudioEntry(match['module'], match['name'], part, name, entry['size'], entry['sha256']))
    elif kind == 'dictionary':
        item = dictionary.get(match['name'])
        if item is None:
            raise BundleError(f'{name}: укажите файл в manifest.json (dictionary: level и add_new).')
        bundle.dictionary.append(DictionaryFile(match['name'], item['level'], item.get('add_new', False), data))
    elif kind == 'translations':
        bundle.translations.append(TranslationFile(match['locale'], match['name'], data))
    else:
        bundle.words.append(WordFile(match['locale'], match['level'], data))


# --- Staged uploads ------------------------------------------------------------

def _staging_root() -> Path:
    # Parts arrive in separate requests that may reach different web containers:
    # app/temp/import_translations is the import staging volume they share.
    configured = current_app.config.get('COURSE_BUNDLE_STAGING')
    return Path(configured or Path(current_app.root_path) / 'temp' / 'import_translations' / 'course-bundles')


def _upload_dir(upload_id: str, admin_id: int) -> Path | None:
    try:
        canonical = uuid.UUID(hex=upload_id).hex
    except (ValueError, TypeError, AttributeError):
        return None
    if canonical != upload_id:
        return None
    directory = _staging_root() / canonical
    try:
        if (directory / 'owner').read_text() != str(admin_id):
            return None
    except OSError:
        return None
    return directory


def _cleanup(root: Path) -> None:
    cutoff = time.time() - STAGING_LIFETIME
    for directory in root.iterdir() if root.is_dir() else ():
        try:
            if directory.is_dir() and directory.stat().st_mtime < cutoff:
                shutil.rmtree(directory, ignore_errors=True)
        except OSError:
            continue


def new_upload(admin_id: int) -> str:
    root = _staging_root()
    root.mkdir(parents=True, exist_ok=True)
    _cleanup(root)
    upload_id = uuid.uuid4().hex
    directory = root / upload_id
    directory.mkdir(mode=0o700)
    (directory / 'owner').write_text(str(admin_id))
    return upload_id


def store_part(upload_id: str, admin_id: int, stream: BinaryIO) -> dict:
    """Store one part of the bundle; returns the bundle id, its part and the parts received."""
    directory = _upload_dir(upload_id, admin_id)
    if directory is None:
        raise BundleError('Загрузка не найдена или устарела. Выберите файлы ещё раз.')
    data = stream.read(MAX_PART_BYTES + 1)
    if len(data) > MAX_PART_BYTES:
        raise BundleError('Часть больше 16 МБ. Пересоберите комплект с меньшими частями.')
    digest = sha256(data).hexdigest()
    target = directory / f'{digest}.zip'
    temporary = directory / f'{digest}.part'
    temporary.write_bytes(data)
    try:
        manifest = part_manifest(temporary)
    except BundleError:
        temporary.unlink(missing_ok=True)
        raise
    for other in stored_parts(upload_id, admin_id):
        if other == target:
            continue
        existing = part_manifest(other)
        if _shared(existing) != _shared(manifest):
            temporary.unlink(missing_ok=True)
            raise BundleError('Эта часть из другого комплекта. Выберите части одного комплекта.')
        if existing['part'] == manifest['part']:
            temporary.unlink(missing_ok=True)
            raise BundleError(f'Часть {manifest["part"]} уже загружена другим файлом.')
    temporary.replace(target)
    received = sorted(part_manifest(path)['part'] for path in stored_parts(upload_id, admin_id))
    return {'bundle_id': manifest['bundle_id'], 'part': manifest['part'], 'parts': manifest['parts'],
            'received': received}


def stored_parts(upload_id: str, admin_id: int) -> list[Path]:
    directory = _upload_dir(upload_id, admin_id)
    if directory is None:
        raise BundleError('Загрузка не найдена или устарела. Выберите файлы ещё раз.')
    return sorted(directory.glob('*.zip'))


def discard_upload(upload_id: str, admin_id: int) -> None:
    directory = _upload_dir(upload_id, admin_id)
    if directory is not None:
        shutil.rmtree(directory, ignore_errors=True)
