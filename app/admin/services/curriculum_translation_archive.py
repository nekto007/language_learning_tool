"""Read portable module exports and bounded ZIP packages without extracting files."""

import json
import re
import stat
from dataclasses import dataclass
from io import BytesIO
from pathlib import PurePosixPath
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as ZlibError

from app.admin.services.curriculum_localizations import FORMAT
from app.curriculum.localizations import BASE_LOCALE, LOCALE_PATTERN

MAX_UPLOAD = 5 * 1024 * 1024
MAX_JSON = 2 * 1024 * 1024
MAX_UNPACKED = 12 * 1024 * 1024
MAX_MEMBERS = 160
MAX_LESSONS = 600
MODULE_CODE = re.compile(r'[A-Z][0-9]\.[0-9]{2,10}')
LEGACY_FILENAME = re.compile(r'(A0\.0[1-4])[_-].+\.json', re.IGNORECASE)


@dataclass(frozen=True)
class TranslationField:
    source: str
    kind: str
    text: str | None
    base_text: str | None


@dataclass(frozen=True)
class TranslationLesson:
    number: int
    title: str
    revision: str | None
    fields: dict[tuple[str, str], TranslationField]


@dataclass(frozen=True)
class TranslationModule:
    code: str
    locale: str
    base_locale: str | None
    lessons: list[TranslationLesson]
    ordered_legacy: bool


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'В JSON повторяется ключ «{key}».')
        result[key] = value
    return result


def _text(value: object, *, optional: bool = False) -> bool:
    if optional and value is None:
        return True
    if not isinstance(value, str) or chr(0) in value:
        return False
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        return False
    return True


def _fields(raw: object, regional: bool) -> dict[tuple[str, str], TranslationField]:
    if not isinstance(raw, list):
        raise ValueError('Ожидается список полей перевода.')
    fields = {}
    for row in raw:
        if not isinstance(row, dict):
            raise ValueError('Некорректная строка перевода.')
        key, field = row.get('key'), row.get('field')
        if not _text(key) or not key or not _text(field) or not field or (key, field) in fields:
            raise ValueError('В уроке есть пустой или повторяющийся ключ поля.')
        if (not _text(row.get('source')) or not _text(row.get('class'))
                or 'translation' not in row or not _text(row['translation'], optional=True)
                or regional and not _text(row.get('base_translation'), optional=True)):
            raise ValueError(f'Некорректные данные поля {key}.{field}.')
        fields[key, field] = TranslationField(row['source'], row['class'], row['translation'],
                                              row.get('base_translation') if regional else None)
    return fields


def _module(data: bytes, filename: str, folder: str | None) -> TranslationModule:
    if len(data) > MAX_JSON:
        raise ValueError('JSON превышает 2 МБ.')
    try:
        document = json.loads(data.decode('utf-8-sig'), object_pairs_hook=_unique_object)
    except (UnicodeError, RecursionError, json.JSONDecodeError) as error:
        raise ValueError('Ожидается корректный JSON в кодировке UTF-8.') from error
    if not isinstance(document, dict) or document.get('format') != FORMAT:
        raise ValueError('Ожидается JSON выгрузки переводов курса v2.')
    locale, base = document.get('locale'), document.get('base_locale')
    if (not isinstance(locale, str) or not LOCALE_PATTERN.fullmatch(locale) or locale == BASE_LOCALE
            or folder is not None and locale != folder):
        raise ValueError('Язык в JSON должен совпадать с именем папки и отличаться от русского.')
    if base is not None and (not isinstance(base, str) or not LOCALE_PATTERN.fullmatch(base) or base == locale):
        raise ValueError('Некорректный код основного варианта языка.')

    legacy_file = LEGACY_FILENAME.fullmatch(filename)
    code = document.get('module_code')
    if code is None and legacy_file:
        code = legacy_file[1].upper()
    if (not isinstance(code, str) or not MODULE_CODE.fullmatch(code)
            or code != f'{code[:2]}.{int(code[3:]):02d}' or not 1 <= int(code[3:]) <= 2_147_483_647):
        raise ValueError('Укажите код модуля в JSON или используйте исходное имя файла пакета A0.')
    if legacy_file and legacy_file[1].upper() != code:
        raise ValueError('Код модуля в имени файла отличается от кода в JSON.')

    entries = document.get('lessons')
    if not isinstance(entries, list) or not entries or not all(isinstance(entry, dict) for entry in entries):
        raise ValueError('В JSON требуется список уроков.')
    legacy = all('lesson_number' not in entry for entry in entries)
    if legacy and (not legacy_file or document.get('unavailable_lessons') or len(entries) != 6):
        raise ValueError('Укажите номера уроков или используйте полный исходный файл пакета A0.')
    lessons = []
    numbers = set()
    for position, entry in enumerate(entries, start=1):
        number = position if legacy else entry.get('lesson_number')
        if type(number) is not int or not 1 <= number <= 2_147_483_647 or number in numbers:
            raise ValueError('В файле есть некорректный или повторяющийся номер урока.')
        numbers.add(number)
        title, revision = entry.get('title'), entry.get('source_revision')
        if not _text(title) or not _text(revision, optional=True):
            raise ValueError(f'Урок {number}: некорректное название или ревизия исходника.')
        lessons.append(TranslationLesson(number, title, revision, _fields(entry.get('fields'), base is not None)))
    return TranslationModule(code, locale, base, lessons, legacy)


def _members(data: bytes) -> list[tuple[str, str, bytes]]:
    files = []
    try:
        with ZipFile(BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > MAX_MEMBERS or sum(item.file_size for item in members) > MAX_UNPACKED:
                raise ValueError('В ZIP слишком много файлов или больше 12 МБ после распаковки.')
            seen = set()
            for item in members:
                name = item.orig_filename
                directory = item.is_dir()
                parts = (name[:-1] if directory else name).split('/')
                if (name != item.filename or name in seen or '\\' in name or ':' in name
                        or any(part in {'', '.', '..'} for part in parts)
                        or len(parts) != (1 if directory else 2) or not LOCALE_PATTERN.fullmatch(parts[0])
                        or stat.S_ISLNK(item.external_attr >> 16)):
                    raise ValueError('В ZIP допустимы только пути вида <язык>/<файл>.json.')
                seen.add(name)
                if directory:
                    if item.file_size:
                        raise ValueError('Папка в ZIP содержит данные.')
                    continue
                if PurePosixPath(parts[1]).suffix.lower() != '.json':
                    raise ValueError('В папках языков допустимы только JSON-файлы.')
                if (item.flag_bits & 1 or item.compress_type not in {ZIP_STORED, ZIP_DEFLATED}
                        or item.file_size > MAX_JSON or item.file_size > 200 * max(item.compress_size, 1)):
                    raise ValueError('ZIP зашифрован, слишком сильно сжат или использует недопустимый формат.')
                with archive.open(item) as stream:
                    content = stream.read(item.file_size + 1)
                if len(content) != item.file_size:
                    raise ValueError('Размер файла в ZIP отличается от заявленного.')
                files.append((parts[0], parts[1], content))
    except (BadZipFile, EOFError, NotImplementedError, RuntimeError, ZlibError) as error:
        raise ValueError('Не удалось прочитать ZIP-архив.') from error
    if not files:
        raise ValueError('В ZIP нет модульных JSON-файлов.')
    return files


def read_translation_package(data: bytes, filename: str) -> list[TranslationModule]:
    if len(data) > MAX_UPLOAD:
        raise ValueError('Размер файла превышает 5 МБ.')
    extension = PurePosixPath(filename).suffix.lower()
    if extension == '.zip':
        members = _members(data)
    elif extension == '.json':
        members = [(None, PurePosixPath(filename).name, data)]
    else:
        raise ValueError('Выберите ZIP-архив или модульный JSON.')
    modules = []
    seen = set()
    for folder, name, content in members:
        try:
            module = _module(content, name, folder)
            key = module.code, module.locale
            if key in seen:
                raise ValueError('Модуль и язык повторяются в пакете.')
        except ValueError as error:
            raise ValueError(f'{name}: {error}') from error
        seen.add(key)
        modules.append(module)
    if sum(len(module.lessons) for module in modules) > MAX_LESSONS:
        raise ValueError(f'В одном пакете должно быть не больше {MAX_LESSONS} уроков.')
    return modules


def read_translation_module(data: bytes, filename: str, locale: str) -> TranslationModule:
    """One module file of a package, read as if it were ``<locale>/<filename>`` in the ZIP."""
    return _module(data, filename, locale)
