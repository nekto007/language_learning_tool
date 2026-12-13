"""Find authored recording positions without guessing at partial transcripts."""

from collections import defaultdict
from dataclasses import dataclass
import re
import unicodedata


URL_FIELDS = ('audio_url', 'audio_clip_url')
_ROOT_RECORDINGS = {'listening_immersion', 'dictation', 'shadow_reading', 'audio_fill_blank'}
_SPEAKER = re.compile(r'(?m)^\s*[A-ZА-ЯЁ][\w-]*(?: [A-ZА-ЯЁ][\w-]*){0,2}:\s*')
_PAUSE = re.compile(r'\[(?:пауза|pause)[^\]]*\]|_{2,}', re.IGNORECASE)
_APOSTROPHES = str.maketrans('', '', "'’‘ʼ")
_WORDS = re.compile(r'[^\W_]+', re.UNICODE)


def normalize_transcript(value):
    if not isinstance(value, str):
        return ''
    text = unicodedata.normalize('NFKC', value)
    text = _SPEAKER.sub('', text)
    text = _PAUSE.sub(' audio_pause ', text)
    return ' '.join(_WORDS.findall(text.translate(_APOSTROPHES).casefold()))


def audio_slots(raw_content):
    if not isinstance(raw_content, dict):
        return {}
    module = raw_content.get('module')
    slots = module.get('audio_todo', []) if isinstance(module, dict) else []
    return {
        index: slot for index, slot in enumerate(slots if isinstance(slots, list) else [], 1)
        if isinstance(slot, dict) and slot.get('kind') != 'word'
    }


def content_nodes(value, path='content'):
    if isinstance(value, dict):
        yield path, value
        for key, child in value.items():
            yield from content_nodes(child, f'{path}.{key}')
    elif isinstance(value, list):
        for index, child in enumerate(value, 1):
            yield from content_nodes(child, f'{path}[{index}]')


def _lines(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        value = value.get('lines')
    if not isinstance(value, list):
        return ''
    lines = [line.get('text') if isinstance(line, dict) else line for line in value]
    return '\n'.join(lines) if all(isinstance(line, str) for line in lines) else ''


def _transcript(node):
    for field in ('audio_text', 'transcript', 'dialogue', 'text', 'english', 'word'):
        text = _lines(node.get(field))
        if text.strip():
            return text
    return ''


@dataclass
class AudioPlace:
    lesson_number: int
    path: str
    node: dict
    field: str
    text: str

    @property
    def label(self):
        return f'Урок №{self.lesson_number}, {self.path}.{self.field}'


def audio_places(lesson_number, lesson_type, content):
    for path, node in content_nodes(content):
        field = 'audio_clip_url' if lesson_type == 'audio_fill_blank' and path.startswith('content.items[') else 'audio_url'
        expected = (
            field in node or 'audio_text' in node
            or (path == 'content' and lesson_type in _ROOT_RECORDINGS)
            or (lesson_type == 'dialogue_completion_quiz' and isinstance(node.get('dialogue'), list))
        )
        if expected:
            yield AudioPlace(lesson_number, path, node, field, _transcript(node))


def match_audio_places(slots, places):
    by_text = defaultdict(list)
    for index, slot in slots.items():
        text = normalize_transcript(slot.get('text'))
        if text:
            by_text[text].append(index)

    matches = defaultdict(list)
    ambiguous = set()
    for place in places:
        # Vocabulary cards and single-word pronunciation use the live dictionary.
        if (place.path.startswith(('content.vocabulary[', 'content.cards['))
                or ('word' in place.node and 'audio_text' not in place.node
                    and len(place.text.split()) == 1)):
            continue
        indexes = by_text.get(normalize_transcript(place.text), ())
        if len(indexes) == 1:
            matches[indexes[0]].append(place)
        elif indexes:
            ambiguous.update(indexes)
    return matches, ambiguous
