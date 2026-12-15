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
    lessons = list(lessons)
    names = re.compile(rf'{re.escape(module_code)}_[A-Za-z0-9_-]{{1,60}}\.mp3')
    if places is None:
        places = [place for number, kind, content in lessons for place in audio_places(number, kind, content)]
    by_place = {place.key: place for place in places}
    declarations = {}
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
                if name in declarations:
                    raise ValueError(f'{location}: имя файла {name} повторяется в модуле.')
                place = by_place.get((number, path, field))
                if place is None:
                    raise ValueError(f'{location}: в этом месте урок не проигрывает аудио.')
                if not normalize_transcript(place.text, strip_labels=False):
                    raise ValueError(f'{location}: нет текста для записи {name}.')
                declarations[name] = place
    return declarations
