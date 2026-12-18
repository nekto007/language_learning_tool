"""Field policy and stable addresses for authored curriculum v2 lessons."""

import re
from dataclasses import dataclass

from app.curriculum.validators import LessonContentValidator, TextContentSchema

SHARED = 'shared'
TRANSLATABLE = 'translatable'
ADAPTATION = 'adaptation'
INTERNAL = 'internal'
AUDIO_FILE_FIELDS = {
    'audio_url': 'audio_file',
    'audio_clip_url': 'audio_clip_file',
    'review_audio_url': 'review_audio_file',
}
AUDIO_DECLARATION_FIELDS = frozenset(AUDIO_FILE_FIELDS.values())
LOCALIZABLE = frozenset({TRANSLATABLE, ADAPTATION})
CONTENT_KEY = 'content_key'
CORRECT_OPTION_KEY = 'correct_option_key'
ANSWER_MIRRORS = ('answer', 'correct_answer', 'correct', 'answers', 'correct_index', 'correct_sentence')
ROW_ANCHORS = ('id', 'type', 'question', 'prompt', 'sentence', 'context', 'dialogue')
CYRILLIC = re.compile(r'[\u0400-\u052f]')
KEY_PATTERN = re.compile(r'[a-z][a-z0-9-]{0,63}\Z')
RUSSIAN_REFERENCE = re.compile(r'по[-‑– ]русски|русск[а-яё]+|кириллиц[а-яё]*', re.IGNORECASE)

V2_TYPES = frozenset(LessonContentValidator.SCHEMAS)


def omit_audio_declarations(value: object) -> object:
    """Copy JSON for learner rendering without author-only recording names."""
    if isinstance(value, dict):
        return {key: omit_audio_declarations(item) for key, item in value.items()
                if key not in AUDIO_DECLARATION_FIELDS}
    if isinstance(value, list):
        return [omit_audio_declarations(item) for item in value]
    return value


# Field names have the same policy across types unless overridden by path.
_SHARED = frozenset("""
    acceptable_answers alternatives answer_after_attempt answers audio audio_id audio_ref
    audio_url audio_clip_url example_audio_url image_url review_audio_url english example
    correct_sentence incorrect_sentence
    follow_up gap_text helper_reply hint_words left model_response placeholder possible_questions
    possible_response possible_responses phrasing questions receptive_units sample
    sample_after_attempt script_after_answer sentence spoken_response target_phrases tokens exclude_variants
    target_words transcript variants vocabulary_highlight voices witness_response word words
    written_response wrong prompt_after
""".split())
_TRANSLATABLE = frozenset("""
    annotation audio_translation button_label checklist criteria cue description dialogue_translation
    dialogue_translation_after_answer example_response_translation example_translation explanation
    error_type_ru feedback goal helper_reply_translation important_notes instruction instructions label learning_goal
    meaning model_translation possible_response_translation placement prompt_ru question_ru question_translations
    recording_translation result_title review_day_1 review_day_7 rule russian sample_translation
    statement_ru stimulus subtitle title topic translation translation_after_answer
    translation_after_attempt usage witness_response_translation
""".split())
_INTERNAL = frozenset("""
    audio_file audio_clip_file review_audio_file audio_note card_id cards delayed_recall delayed_retrieval delayed_return delayed_review direction
    encounters error_type external_key first_deck first_introduction first_recall id in_course_modules level
    lexical_line mode name next_encounter note pause_direction previous_exposure practice production
    prompt_role recall recall_id recall_task recognition_return recording_note recording_ref
    recording_script recording_text recording_title reencounter ref refs retrieval return reuse reveal
    revisit review_mode review_tasks scoring script_ref seen_again skill_tag source_id source_module
    status tag tags task_id role delivery transliteration_mode type writing_mode lesson_type same_sentence
""".split())
# These roles have both English stimuli and native-language text in the corpus.
# Cyrillic in embedded instructions or sound/letter comparisons needs editorial review.
_BILINGUAL = frozenset("""
    alternative_answers answer audio_text back context cues evidence example_response examples
    dialogue form front grammar_focus hint key operation options phrase prompt pronoun pronunciation_hint
    pronunciation question right section self_check source speaker statement subject target_construction template text text_with_gap tldr
""".split())
_AUTHOR_MAPS = (
    'content.encounter_map.', 'content.receptive_returns.', 'content.retrieval_plan.',
    'content.retrieval_schedule.', 'content.review_plan.', 'settings.',
)
_KEYED_CUE = re.compile(r'content\.starter\.delayed_recall\.day_[17]\.[RT][0-9]{2}\Z')
_AUDIO_GAP_PATH = 'content.items[].text_with_gap'
_AUDIO_GAP_SEPARATOR = ' · '
_PRONUNCIATION_HINT_PATH = 'content.items[].pronunciation_hint'
_LISTENING_EVIDENCE_PATH = 'content.comprehension_questions[].evidence'
_PASSAGE_TITLES = frozenset({
    ('listening_immersion', 'content.title'),
    ('listening_quiz', 'content.supplementary_reading[].title'),
    ('reading', 'content.companion_reading.sources[].title'),
    ('reading', 'content.companion_reading.title'),
    ('reading', 'content.supplementary_reading[].title'),
    ('reading', 'content.text.lines[].title'),
    ('reading', 'content.text.title'),
    ('shadow_reading', 'content.title'),
})


def classify_field(lesson_type, path, value, *, choice=False):
    """Classify a string at a schema path, with [] for array members."""
    if lesson_type not in V2_TYPES:
        raise ValueError(f'Неизвестный тип урока v2: {lesson_type}')
    field = path.rsplit('.', 1)[-1].removesuffix('[]')
    if field in {CONTENT_KEY, CORRECT_OPTION_KEY}:
        return SHARED
    if path == 'content.external_key':
        return SHARED
    if path.startswith(_AUTHOR_MAPS):
        return INTERNAL
    if lesson_type == 'audio_fill_blank' and path == _AUDIO_GAP_PATH:
        return SHARED
    if (lesson_type, path) in _PASSAGE_TITLES and not CYRILLIC.search(value):
        return SHARED
    if lesson_type == 'grammar' and path in {'content.summary.table[].example', 'content.summary.Исполнитель'}:
        return SHARED
    if lesson_type == 'grammar':
        if path in {'content.content', 'content.rules[].note', 'content.sections[].rules[].note',
                    'content.learning_steps[].theory[].body'}:
            return ADAPTATION if RUSSIAN_REFERENCE.search(value) else TRANSLATABLE
        if path == 'content.learning_steps[].question_ids[]':
            return INTERNAL
    if path == 'content.content' and LessonContentValidator.SCHEMAS[lesson_type] is TextContentSchema:
        return TRANSLATABLE if CYRILLIC.search(value) else SHARED
    if lesson_type == 'card' and path in {'content.cards[].front', 'content.cards[].back'}:
        return TRANSLATABLE if CYRILLIC.search(value) else SHARED
    if lesson_type == 'pronunciation' and path == _PRONUNCIATION_HINT_PATH:
        if RUSSIAN_REFERENCE.search(value):
            return ADAPTATION
        return TRANSLATABLE if CYRILLIC.search(value) else SHARED
    if path == 'content.summary' or path.startswith('content.summary.'):
        return ADAPTATION if path.endswith(('.Перевод', '.Поручение', '.Что сравниваем')) else TRANSLATABLE
    if _KEYED_CUE.fullmatch(path):
        return TRANSLATABLE
    if field in {'Перевод', 'Поручение', 'Что сравниваем'}:
        return ADAPTATION
    if field == 'Пример':
        return SHARED
    if field == 'transliteration':
        return ADAPTATION
    if field in {'correct', 'correct_answer', 'answer'} and choice:
        # Legacy mirror of the correct option. The durable answer is its key.
        return INTERNAL
    if field in {'correct', 'correct_answer', 'full_correct'}:
        return ADAPTATION if CYRILLIC.search(value) else SHARED
    if field in _INTERNAL or (field in {'day_1', 'day_7', 'listening', 'reading', 'items'}
                              and '.encounters.' in path):
        return INTERNAL
    if field in _TRANSLATABLE:
        return ADAPTATION if RUSSIAN_REFERENCE.search(value) else TRANSLATABLE
    if field in _SHARED:
        return SHARED
    if field in _BILINGUAL or field in {'day_1', 'day_7', 'items'}:
        if not CYRILLIC.search(value):
            return SHARED
        if field in {'alternative_answers', 'answer', 'audio_text', 'evidence', 'example_response',
                     'form', 'phrase', 'pronunciation_hint', 'text', 'template'} or RUSSIAN_REFERENCE.search(value):
            return ADAPTATION
        return TRANSLATABLE
    raise ValueError(f'{lesson_type}: не классифицировано поле {path}')


@dataclass(frozen=True)
class Field:
    key: str
    name: str
    kind: str
    path: tuple
    value: str
    prefix: str = ''


@dataclass
class AuthoredLesson:
    content: dict
    fields: list[Field]
    choices: list[dict]
    selections: list[dict]
    keys: set[str]


def _claim(key, path, keys):
    if not isinstance(key, str) or not KEY_PATTERN.fullmatch(key):
        raise ValueError(f'{path}: требуется корректный {CONTENT_KEY}')
    if key in keys:
        raise ValueError(f'{path}: повторяется {CONTENT_KEY} {key!r}')
    keys.add(key)


def _localizable_suffix(lesson_type, schema, value):
    """Split display strings that append directions or a translation to shared material."""
    if (lesson_type, schema) == ('listening_immersion', _LISTENING_EVIDENCE_PATH):
        prefix, separator, suffix = value.partition('\n\nПеревод:\n')
        if separator and prefix.strip() and not CYRILLIC.search(prefix):
            return 'translation', prefix + '\n\n', 'Перевод:\n' + suffix
    elif (lesson_type, schema) in {
        ('audio_fill_blank', _AUDIO_GAP_PATH), ('pronunciation', _PRONUNCIATION_HINT_PATH),
    }:
        prefix, separator, suffix = value.partition(_AUDIO_GAP_SEPARATOR)
        if (separator and prefix.strip() and not CYRILLIC.search(prefix)
                and CYRILLIC.match(suffix.lstrip())):
            return 'instruction', prefix + separator, suffix
    return None


def read_authored_lesson(entry: dict) -> AuthoredLesson:
    """Validate identities and project the keyed source onto the legacy shape."""
    from app.curriculum.grading import legacy_choice_index

    lesson_type = entry.get('lesson_type', entry.get('type'))
    keys = set()
    fields = []
    choices = []
    selections = []

    def record(key, name, path, schema, value, choice=False):
        if isinstance(value, str):
            kind = classify_field(lesson_type, schema, value, choice=choice)
            if CYRILLIC.search(value):
                if fragment := _localizable_suffix(lesson_type, schema, value):
                    fragment_name, prefix, suffix = fragment
                    shared_text = prefix.removesuffix(_AUDIO_GAP_SEPARATOR).removesuffix('\n\n')
                    fields.append(Field(key, name, SHARED, path, shared_text))
                    fields.append(Field(key, f'{name}.{fragment_name}',
                                        classify_field(lesson_type, fragment_name, suffix),
                                        path, suffix, prefix=prefix))
                    return value
                if kind == SHARED:
                    raise ValueError(f'{schema}: кириллица в общем поле ({key})')
            fields.append(Field(key, name, kind, path, value))
        return value

    def walk(value, path, schema, owner, name, *, array_item=False, choice=False):
        if isinstance(value, list):
            return [walk(item, (*path, i), schema + '[]', owner, 'value', array_item=True)
                    for i, item in enumerate(value)]
        if not isinstance(value, dict):
            if array_item and value is not None:
                raise ValueError(f'{schema} {path}: требуется {CONTENT_KEY} элемента массива')
            return record(owner, name, path, schema, value, choice)
        key = value.get(CONTENT_KEY)
        _claim(key, f'{schema} {path}', keys)
        record(key, CONTENT_KEY, (*path, CONTENT_KEY), f'{schema}.{CONTENT_KEY}', key)
        if array_item and set(value) == {CONTENT_KEY, 'value'}:
            if isinstance(value['value'], (dict, list)):
                raise ValueError(f'{schema} {path}: значение элемента должно быть скаляром')
            return record(key, 'value', path, schema, value['value'])
        kind = value.get('type')
        if 'type' in value and not isinstance(kind, str):
            raise ValueError(f'{schema} {path}: type должен быть строкой')
        options = value.get('options')
        if not isinstance(options, list):
            options = []
        projected = {field: walk(item, (*path, field), f'{schema}.{field}', key, field, choice=bool(options))
                     for field, item in value.items() if field not in {CONTENT_KEY, CORRECT_OPTION_KEY}}
        if options:
            if not all(isinstance(option, str) and option.strip() for option in projected['options']):
                raise ValueError(f'{schema} {path}: варианты ответа должны быть непустыми строками')
            option_keys = [option[CONTENT_KEY] for option in options]
            correct_key = value.get(CORRECT_OPTION_KEY)
            if correct_key is None:
                raise ValueError(f'{schema} {path}: требуется {CORRECT_OPTION_KEY}')
            if correct_key not in option_keys:
                raise ValueError(f'{schema} {path}: неизвестный {CORRECT_OPTION_KEY} {correct_key!r}')
            record(key, CORRECT_OPTION_KEY, (*path, CORRECT_OPTION_KEY),
                   f'{schema}.{CORRECT_OPTION_KEY}', correct_key)
            index = option_keys.index(correct_key)
            if legacy_choice_index(projected, grammar=lesson_type == 'grammar') != index:
                # A moved option keeps the legacy correct label/index consistent.
                mirror = next((name for name in ANSWER_MIRRORS if name in projected), 'correct_index')
                projected[mirror] = index if mirror == 'correct_index' else projected['options'][index]
                if 'correct_index' in projected:
                    projected['correct_index'] = index
            choices.append({
                'path': list(path[1:]), 'key': key, 'option_keys': option_keys, 'correct_key': correct_key,
                'source': projected['options'],
                'anchors': {name: projected[name] for name in (*ROW_ANCHORS, *ANSWER_MIRRORS) if name in projected},
            })
        elif CORRECT_OPTION_KEY in value:
            raise ValueError(f'{schema} {path}: {CORRECT_OPTION_KEY} без вариантов')
        if kind in {'matching', 'match'} or (path == ('content',) and lesson_type in {'collocation_matching', 'matching'}):
            field = 'pairs'
        elif kind in {'ordering', 'reorder', 'sentence_builder'}:
            field = 'words' if value.get('words') else 'tokens'
        else:
            field = None
        if field and isinstance(value.get(field), list) and all(isinstance(item, dict) for item in value[field]):
            selections.append({
                'path': list(path[1:]), 'key': key, 'field': field, 'source': projected[field],
                'items': [item[CONTENT_KEY] for item in value[field]],
                'anchors': {name: projected[name] for name in ROW_ANCHORS if name in projected},
            })
        return projected

    content = entry.get('content')
    if not isinstance(content, dict):
        raise ValueError('Ожидается объект content')
    projected = walk(content, ('content',), 'content', None, None)
    root = content[CONTENT_KEY]
    for name, value in entry.items():
        if name == 'content':
            continue
        if name == 'settings' and isinstance(value, dict):
            walk(value, (name,), name, root, name)
        elif isinstance(value, (dict, list)):
            raise ValueError(f'{name}: неизвестное структурированное поле урока')
        else:
            record(root, f'lesson.{name}', (name,), name, value)
    return AuthoredLesson(projected, fields, choices, selections, keys)
