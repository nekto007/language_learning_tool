"""Find authored recording positions without guessing at partial transcripts."""

from collections import defaultdict
from dataclasses import dataclass
import re
import unicodedata


URL_FIELDS = ('audio_url', 'audio_clip_url')
_ROOT_RECORDINGS = {'listening_immersion', 'dictation', 'shadow_reading', 'audio_fill_blank'}
_SPEAKER = re.compile(r'(?m)^\s*[A-ZА-ЯЁ][\w-]*(?: [A-ZА-ЯЁ][\w-]*){0,2}:\s*')
_PAUSE = re.compile(
    r'\[\s*(?:(?:пауза|pause)\b[^\]]*|\d+(?:[.,]\d+)?\s+секунд[^\]]*тишины)\]|_{2,}',
    re.IGNORECASE,
)
_APOSTROPHES = str.maketrans('', '', "'’‘ʼ")
_WORDS = re.compile(r'[^\W_]+', re.UNICODE)


def normalize_transcript(value):
    if not isinstance(value, str):
        return ''
    text = unicodedata.normalize('NFKC', value)
    text = _SPEAKER.sub('', text)
    text = _PAUSE.sub(' audiopausemarker ', text)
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
            transcript = _transcript(node)
            if not transcript and lesson_type == 'audio_fill_blank' and path == 'content':
                items = node.get('items')
                if isinstance(items, list) and all(isinstance(item, dict) for item in items):
                    clips = [_transcript(item) for item in items]
                    if all(clips):
                        transcript = '\n'.join(clips)
            yield AudioPlace(lesson_number, path, node, field, transcript)


def match_audio_places(slots, places, transcripts=None):
    transcripts = transcripts or {}
    by_text = defaultdict(list)
    for index, slot in slots.items():
        text = normalize_transcript(transcripts.get(index, slot.get('text')))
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


def tts_transcripts(script, module_code, slots):
    """Read the speech and internal answer pauses from the TTS export."""
    if not isinstance(script, dict) or script.get('module') != module_code or not isinstance(script.get('files'), list):
        raise ValueError(f'Ожидается TTS-сценарий модуля {module_code} с массивом files.')
    transcripts = {}
    for entry in script['files']:
        if not isinstance(entry, dict) or type(entry.get('index')) is not int:
            raise ValueError('В каждой записи сценария требуется числовой index.')
        index = entry['index']
        slot = slots.get(index)
        name = f'{index:02d}_{slot.get("kind")}.mp3' if slot else None
        parts = entry.get('parts')
        if not slot or entry.get('file') != name or index in transcripts or not isinstance(parts, list):
            raise ValueError(f'Сценарий не соответствует слоту №{index:02d} модуля {module_code}.')

        spoken = []
        for part in parts:
            if not isinstance(part, dict):
                raise ValueError(f'{name}: элемент parts должен быть объектом JSON.')
            if isinstance(part.get('text'), str) and part['text'].strip():
                spoken.append(part['text'].strip())
            elif type(part.get('pause_ms')) is int and part['pause_ms'] >= 0:
                # The pilot uses 260/700 ms transitions and 1000 ms clip
                # tails. Only a longer internal pause is an answer window.
                if spoken and part['pause_ms'] >= 1500:
                    spoken.append('[pause]')
            else:
                raise ValueError(f'{name}: для parts требуется text или pause_ms.')
        while spoken and spoken[-1] == '[pause]':
            spoken.pop()
        if not spoken:
            raise ValueError(f'{name}: сценарий не содержит текста записи.')
        transcripts[index] = '\n'.join(spoken)
    return transcripts
