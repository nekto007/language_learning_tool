"""Find playable destinations for authored course recordings."""

from collections import defaultdict
from dataclasses import dataclass, field
from difflib import SequenceMatcher
import re
import unicodedata

from app.curriculum.content_fields import AUDIO_DECLARATION_FIELDS


URL_FIELDS = ('audio_url', 'audio_clip_url', 'review_audio_url')
ROOT_RECORDINGS = {'listening_immersion', 'dictation', 'shadow_reading', 'audio_fill_blank', 'listening_quiz'}
QUIZ_LESSONS = {'quiz', 'dialogue_completion_quiz', 'listening_quiz', 'listening_immersion_quiz',
                'ordering_quiz', 'translation_quiz'}
READING_LESSONS = {'reading', 'text', 'listening_immersion', 'listening_immersion_quiz'}
LISTENING_TYPES = {'listening_choice', 'listening', 'dictation', 'audio_fill_blank'}
_SPEAKER = re.compile(r'(?m)^\s*[A-ZА-ЯЁ][\w-]*(?: [A-ZА-ЯЁ][\w-]*){0,2}:\s*')
_LABEL = re.compile(r'(?im)^\s*(?:lesson\s+\d+\s*:\s*|[^\n|]{1,35}\|\s*)')
_PAUSE = re.compile(
    r'\[\s*(?:(?:пауза|pause)\b[^\]]*|\d+(?:[.,]\d+)?\s+секунд[^\]]*тишины)\]|_{2,}',
    re.IGNORECASE,
)
_PAUSE_TOKEN = 'audiopausemarker'
_APOSTROPHES = str.maketrans('', '', "'’‘ʼ")
_WORDS = re.compile(r'[^\W_]+', re.UNICODE)
_INDEX = re.compile(r'\[\d+\]')
_SCENE_LABELS = {'scene', 'context', 'setting', 'сцена', 'контекст', 'опись'}


def normalize_transcript(value, *, strip_labels=True):
    if not isinstance(value, str):
        return ''
    text = unicodedata.normalize('NFKC', value)
    text = _SPEAKER.sub('', _LABEL.sub('', text) if strip_labels else text)
    text = _PAUSE.sub(f' {_PAUSE_TOKEN} ', text)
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


def _spoken_line(line: str | dict, *, speakers: bool) -> str:
    if not isinstance(line, dict):
        return line if isinstance(line, str) else ''
    keys = ('audio_text', 'transcript', 'text', 'english', 'sentence', 'example') if speakers else (
        'text', 'english', 'sentence', 'example', 'audio_text',
    )
    text = next((line[key] for key in keys
                 if isinstance(line.get(key), str) and line[key].strip()), '')
    return _with_speaker(text, line.get('speaker')) if speakers else text


def _with_speaker(text: str, speaker: object) -> str:
    if text.strip() and isinstance(speaker, str) and speaker.strip():
        return f'{speaker.strip()}: {text}'
    return text


def _lines(value: object, *, speakers: bool = False) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        value = value.get('lines') or value.get('paragraphs')
    if not isinstance(value, list):
        return ''
    lines = [_spoken_line(line, speakers=speakers) for line in value]
    return '\n'.join(lines) if lines and all(line.strip() for line in lines) else ''


def _texts(node, *keys):
    speakers = not AUDIO_DECLARATION_FIELDS.isdisjoint(node)
    texts = []
    for key in keys:
        value = node.get(key)
        text = _lines(value, speakers=speakers)
        if speakers and isinstance(value, str):
            text = _with_speaker(text, node.get('speaker'))
        if text.strip():
            texts.append(text)
    return tuple(dict.fromkeys(texts))


@dataclass
class AudioPlace:
    lesson_number: int
    path: str
    node: dict
    field: str
    texts: tuple
    required: bool = False
    phrase_only: bool = False
    dialogue_role: str = ''
    gap_answer: str = ''

    @property
    def key(self):
        return (self.lesson_number, self.path, self.field)

    @property
    def label(self):
        return f'Урок №{self.lesson_number}, {self.path}.{self.field}'

    @property
    def text(self):
        return next(iter(self.texts), '')

    @property
    def preview(self):
        return self.text or next(iter(_texts(self.node, 'question', 'prompt', 'context', 'instruction', 'title')), '')

    @property
    def url(self):
        if self.field == 'review_audio_url':
            return self.node.get(self.field)
        return self.node.get(self.field) or self.node.get('audio')


def _dialogue_places(number, path, node):
    lines = node.get('dialogue')
    speakers = not AUDIO_DECLARATION_FIELDS.isdisjoint(node)
    if isinstance(lines, list):
        lines = [
            line if not isinstance(line, dict) or not line.get('blank') or _PAUSE.search(line.get('text') or '')
            else ({'speaker': line.get('speaker'), 'text': '___'} if speakers else '___')
            for line in lines if not (
                isinstance(line, dict) and str(line.get('speaker', '')).strip().casefold() in _SCENE_LABELS
            )
        ]
    dialogue = _lines(lines, speakers=speakers)
    authored = _texts(node, 'audio_text', 'transcript')
    if _PAUSE.search(dialogue):
        answer = next((node[key] for key in ('correct', 'correct_answer', 'answer', 'correct_index')
                       if node.get(key) is not None), None)
        options = node.get('options')
        if isinstance(answer, str) and answer.isdecimal() and len(answer) <= 2 and isinstance(options, list):
            if answer not in options:
                answer = int(answer)
        if type(answer) is int and isinstance(options, list) and 0 <= answer < len(options):
            answer = options[answer]
        if isinstance(answer, str) and answer.strip() and len(list(_PAUSE.finditer(dialogue))) == 1:
            filled = _PAUSE.sub(lambda _: answer, dialogue, count=1)
            yield AudioPlace(number, path, node, 'review_audio_url', (filled,), dialogue_role='review')
            authored = tuple(text for text in authored if not _contains_answer(text, answer))
        prompts = tuple(dict.fromkeys((dialogue, *authored)))
        yield AudioPlace(number, path, node, 'audio_url', prompts, node.get('prompt_role') == 'audio',
                         dialogue_role='prompt', gap_answer=answer if isinstance(answer, str) else '')
    elif authored or dialogue or 'audio_url' in node or 'audio' in node or 'audio_file' in node:
        yield AudioPlace(number, path, node, 'audio_url', authored or (dialogue,), bool(authored))


def audio_places(lesson_number, lesson_type, content):
    """Enumerate fields exposed by a web player and the native course API."""
    if not isinstance(content, dict):
        return
    question_ids = _question_ids(lesson_type, content)
    for path, node in content_nodes(content):
        shape = _INDEX.sub('[]', path)
        field = 'audio_url'
        required = phrase_only = False
        declared = any(key in node for key in ('audio_text', 'audio_url', 'audio', 'audio_file'))
        if shape == 'content' and (
            lesson_type in ROOT_RECORDINGS or lesson_type == 'reading' and (declared or _has_reading_passage(content))
            or lesson_type in QUIZ_LESSONS | {'text'} and declared
        ):
            required = lesson_type in ROOT_RECORDINGS
            texts = _texts(node, 'audio_text', 'transcript', 'dialogue', 'text', 'sentences')
            if not texts and lesson_type in ('reading', 'text') and 'audio_file' in node:
                texts = _texts(node, 'content')
            if lesson_type == 'audio_fill_blank' and not texts:
                texts = _texts(node, 'items')
        elif lesson_type == 'audio_fill_blank' and shape == 'content.items[]':
            field = 'audio_clip_url'
            required = True
            texts = _texts(node, 'audio_text', 'transcript', 'sentence')
        elif id(node) in question_ids:
            if node.get('type') == 'dialogue_completion':
                yield from _dialogue_places(lesson_number, path, node)
                continue
            required = (lesson_type == 'listening_quiz' or node.get('type') in LISTENING_TYPES
                        or bool(node.get('audio_text')) or lesson_type == 'final_test' and declared)
            if not (required or declared):
                continue
            texts = _texts(node, 'audio_text', 'transcript', 'dialogue', 'text', 'english')
        elif (lesson_type, shape) in {('vocabulary', 'content.vocabulary[]'), ('card', 'content.cards[]')}:
            texts = _texts(node, 'english', 'front', 'word')
            phrase_only = True
            if len(next(iter(texts), '').split()) < 2:
                continue
        elif lesson_type == 'grammar' and shape == 'content' and (declared or node.get('examples')):
            texts = _texts(node, 'audio_text', 'transcript', 'examples')
        elif lesson_type == 'grammar' and shape in {
            'content.sections[]', 'content.sections[].rules[]', 'content.examples[]',
            'content.sections[].examples[]', 'content.sections[].rules[].examples[]',
        } and (declared or shape.endswith('.examples[]') or shape == 'content.sections[]' and node.get('table')):
            texts = _texts(node, 'audio_text', 'transcript', 'english', 'sentence', 'example',
                           'text', 'examples', 'table')
        elif lesson_type == 'reading' and shape in {
            'content.text.lines[]', 'content.text.paragraphs[]', 'content.content.lines[]', 'content.content.paragraphs[]',
        } and node.get('text'):
            texts = _texts(node, 'audio_text', 'text')
        elif lesson_type == 'pronunciation' and shape in {'content.items[]', 'content.exercises[]'}:
            texts = _texts(node, 'audio_text', 'transcript') or _texts(node, 'word', 'phrase')
            if shape == 'content.items[]' and len(normalize_transcript(next(iter(texts), '')).split()) < 2:
                continue
            required = bool(node.get('audio_text')) or shape == 'content.exercises[]' and declared
            if shape == 'content.exercises[]' and not declared:
                continue
        elif lesson_type == 'vocabulary' and shape in {
            'content.starter', 'content.starter.lines[]', 'content.starter.grammar.examples[]',
        } and (declared or shape.endswith('.lines[]')):
            texts = _texts(node, 'audio_text', 'transcript', 'english', 'sentence', 'text', 'lines')
        elif lesson_type == 'sentence_completion' and shape == 'content.items[]' and declared:
            required = bool(node.get('audio_text') or 'audio_url' in node or 'audio_file' in node)
            texts = _texts(node, 'audio_text', 'transcript', 'example', 'text')
        else:
            continue
        yield AudioPlace(lesson_number, path, node, field, texts, required, phrase_only)


def _has_reading_passage(content):
    source = content.get('text') or content.get('content')
    return isinstance(source, str) or (
        isinstance(source, dict) and len(source.get('lines') or source.get('paragraphs') or []) > 1
    )


def _question_ids(lesson_type, content):
    def selected(node, first, second):
        value = node.get(first) or node.get(second)
        return value if isinstance(value, list) else []

    if lesson_type == 'final_test':
        sections = selected(content, 'test_sections', 'sections')
        if sections:
            return {id(row) for section in sections if isinstance(section, dict)
                    for row in selected(section, 'exercises', 'questions')}
    if lesson_type in READING_LESSONS:
        rows = content.get('comprehension_questions') or selected(content, 'exercises', 'questions')
        return {id(row) for row in rows} if isinstance(rows, list) else set()
    if lesson_type == 'grammar':
        rows = content.get('exercises')
        return {id(row) for row in rows} if isinstance(rows, list) else set()
    if lesson_type in QUIZ_LESSONS | {'final_test'}:
        return {id(row) for row in selected(content, 'questions', 'exercises')}
    return set()


@dataclass
class AudioMatches:
    matched: dict = field(default_factory=lambda: defaultdict(list))
    fuzzy: set = field(default_factory=set)
    ambiguous: set = field(default_factory=set)


def _forms(texts):
    return {text for raw in texts if (text := normalize_transcript(raw))}


def _without_pauses(text):
    return ' '.join(token for token in text.split() if token != _PAUSE_TOKEN)


def _contains_answer(text, answer):
    return f' {normalize_transcript(answer)} ' in f' {normalize_transcript(text)} '


def _compatible(slot, place, forms):
    if slot.get('kind') == 'phrase':
        return any(len(text.split()) >= 2 for text in forms)
    return not place.phrase_only


def _ratio(left, right):
    left, right = left.split(), right.split()
    if left.count(_PAUSE_TOKEN) != right.count(_PAUSE_TOKEN):
        return 0
    return SequenceMatcher(None, left, right, autojunk=False).ratio()


def _sources_for(place, forms, spoken, expected):
    if place.dialogue_role == 'prompt':
        # A leading/trailing pause can be omitted from the script's speech.
        # Only accept a script without a pause when its words match the prompt.
        if spoken and spoken not in expected:
            if _PAUSE_TOKEN not in spoken.split() or place.gap_answer and _contains_answer(spoken, place.gap_answer):
                return set()
        return forms | {_without_pauses(text) for text in forms
                        if text.startswith(_PAUSE_TOKEN + ' ') or text.endswith(' ' + _PAUSE_TOKEN)}
    if place.dialogue_role == 'review':
        # The source transcript may also describe a different edit with a gap.
        if spoken and _PAUSE_TOKEN in spoken.split():
            return set()
        return {text for text in forms if _PAUSE_TOKEN not in text.split()}
    return {_without_pauses(text) for text in forms}


def _place_forms(place):
    forms = _forms(place.texts)
    if place.dialogue_role == 'prompt':
        return _sources_for(place, forms, '', set())
    return forms if place.dialogue_role else {_without_pauses(text) for text in forms}


def allows_manual_binding(slot, spoken, place, review_place):
    forms = _forms((slot.get('text'), spoken))
    # A known full recording belongs in the review player.
    if place.dialogue_role == 'prompt' and review_place:
        if forms & _place_forms(review_place) and not forms & _place_forms(place):
            return False
        if normalize_transcript(spoken) in _place_forms(review_place):
            return False
        if spoken and place.gap_answer and _contains_answer(spoken, place.gap_answer):
            if normalize_transcript(spoken) not in _place_forms(place):
                return False
    return _compatible(slot, place, forms)


def _unique_best(candidates):
    best = None
    score = 0
    for candidate, ratio in candidates:
        if ratio > score:
            best, score = candidate, ratio
        elif ratio == score:
            best = None
    return best


def match_audio_places(slots, places, transcripts=None):
    """Match both authored and spoken forms, then use mutual unique fuzzy matches."""
    transcripts = transcripts or {}
    spoken = {i: normalize_transcript(transcripts.get(i)) for i in slots}
    sources = {i: _forms((slot.get('text'), transcripts.get(i))) for i, slot in slots.items()}
    texts = {place.key: _place_forms(place) for place in places}
    result = AudioMatches()
    exact_positions = set()
    for place in places:
        forms = texts[place.key]
        indexes = [
            i for i, slot in slots.items()
            if forms & _sources_for(place, sources[i], spoken[i], forms) and _compatible(slot, place, sources[i])
        ]
        if indexes:
            exact_positions.add(place.key)
        if len(indexes) == 1:
            result.matched[indexes[0]].append(place)
        elif indexes:
            result.ambiguous.update(indexes)

    by_slot, by_place = defaultdict(list), defaultdict(list)
    for place in places:
        if place.key in exact_positions or not texts[place.key]:
            continue
        for i in slots.keys() - result.matched.keys():
            if not _compatible(slots[i], place, sources[i]):
                continue
            forms = _sources_for(place, sources[i], spoken[i], texts[place.key])
            score = max((_ratio(a, b) for a in forms for b in texts[place.key]), default=0)
            if score >= 0.9:
                by_slot[i].append((place, score))
                by_place[place.key].append((i, score))
    for i, candidates in by_slot.items():
        best = _unique_best(candidates)
        if best and _unique_best(by_place[best.key]) == i:
            result.matched[i].append(best)
            result.fuzzy.add(i)
        else:
            result.ambiguous.add(i)
    result.ambiguous.difference_update(result.matched)
    return result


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
