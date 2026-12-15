"""Exact filename declarations for player locations in authored lessons."""

import re
import unicodedata
from collections.abc import Iterable
from hashlib import sha256

from app.admin.services.curriculum_audio_matching import AudioPlace, audio_places, content_nodes, normalize_transcript

from app.curriculum.content_fields import AUDIO_FILE_FIELDS

DECLARATIONS = {file: url for url, file in AUDIO_FILE_FIELDS.items()}


def has_audio_declarations(contents: Iterable[dict]) -> bool:
    return any(DECLARATIONS.keys() & node.keys() for content in contents for _, node in content_nodes(content))


def file_signature(name: str, place: AudioPlace) -> str:
    # This is an identity check, not fuzzy matching. Punctuation, case and
    # speaker labels can change what has to be read aloud.
    text = ' '.join(unicodedata.normalize('NFC', place.text).split())
    return sha256(f'{name}\n{text}'.encode()).hexdigest()


def declared_audio_files(module_code: str, lessons: Iterable[tuple[int, str, dict]], *,
                         places: list[AudioPlace] | None = None) -> dict[str, AudioPlace]:
    """Declared file name -> the place whose text the recording reads (the owner)."""
    return audio_file_declarations(module_code, lessons, places=places)[0]


def audio_file_declarations(
    module_code: str, lessons: Iterable[tuple[int, str, dict]], *, places: list[AudioPlace] | None = None,
) -> tuple[dict[str, AudioPlace], dict[str, list[AudioPlace]]]:
    """Return ``(owners, shared)`` for the module's declared recordings.

    One recording may serve several places of the same lesson (e.g. one clip
    for three test questions): the places declare the same name, exactly one
    of them carries the text to read (the owner), the others carry no text and
    share it. Any other repetition of a name is an authoring error.
    """
    lessons = list(lessons)
    names = re.compile(rf'{re.escape(module_code)}_[A-Za-z0-9_-]{{1,60}}\.mp3')
    if places is None:
        places = [place for number, kind, content in lessons for place in audio_places(number, kind, content)]
    by_place = {place.key: place for place in places}
    found: dict[str, list[tuple[str, int, AudioPlace, bool]]] = {}
    for number, _, content in lessons:
        for path, node in content_nodes(content):
            for key, field in DECLARATIONS.items():
                if key not in node:
                    continue
                location = f'Урок №{number}, {path}.{key}'
                name = node[key]
                if not isinstance(name, str) or not names.fullmatch(name):
                    raise ValueError(f'{location}: неверное имя файла. Ожидается {module_code}_имя.mp3 '
                                     '(1–60 латинских букв, цифр, дефисов или подчёркиваний).')
                place = by_place.get((number, path, field))
                if place is None:
                    raise ValueError(f'{location}: в этом месте урок не проигрывает аудио.')
                has_text = bool(normalize_transcript(place.text, strip_labels=False))
                found.setdefault(name, []).append((location, number, place, has_text))

    owners: dict[str, AudioPlace] = {}
    shared: dict[str, list[AudioPlace]] = {}
    for name, entries in found.items():
        if len(entries) == 1:
            location, _, place, has_text = entries[0]
            if not has_text:
                raise ValueError(f'{location}: нет текста для записи {name}.')
            owners[name] = place
            continue
        numbers = sorted({number for _, number, _, _ in entries})
        if len(numbers) > 1:
            lessons_list = ', '.join(f'№{number}' for number in numbers)
            raise ValueError(
                f'{entries[1][0]}: имя файла {name} повторяется в модуле (уроки {lessons_list}). '
                'Одна запись может быть общей только для мест одного урока.'
            )
        voiced = [entry for entry in entries if entry[3]]
        if len(voiced) > 1:
            where = '; '.join(location for location, _, _, _ in voiced)
            raise ValueError(
                f'{voiced[1][0]}: имя файла {name} повторяется в модуле, и текст записи указан '
                f'в нескольких местах ({where}). Оставьте текст только у одного места — '
                'остальные места используют ту же запись.'
            )
        if not voiced:
            raise ValueError(
                f'{entries[0][0]}: нет текста для записи {name}. У общей записи текст указывают '
                'ровно в одном из мест.'
            )
        owner = voiced[0][2]
        owners[name] = owner
        shared[name] = [place for _, _, place, has_text in entries if not has_text]
    return owners, shared
