"""Plan bounded editorial patches without changing the ORM session."""
# ruff: noqa: RUF001 -- Russian editorial messages.
import json
import re
from collections import Counter
from dataclasses import dataclass
from html import unescape
from types import SimpleNamespace
from typing import Any, BinaryIO

from app.admin.services.grammar_exercise_editor import _validate, editor_revision
from app.admin.services.grammar_exercise_import import (
    EDITORIAL_REPLACEMENT_DIGEST, ExerciseImportPlan, ImportedExercise, apply_replacement, guided_topic,
)
from app.curriculum.models import Lessons
from app.grammar_lab.answer_review import active_lab_override, lab_content_with_patch, rebased_lab_override
from app.grammar_lab.content_catalog import content_digest
from app.grammar_lab.content_validator import validate_exercise_content
from app.grammar_lab.models import GrammarExercise, GrammarTopic
from app.grammar_lab.theory_schema import ordered_theory_keys

MAX_BYTES = 4 * 1024 * 1024
MAX_OPERATIONS = 1000
KIND = 'content_patch'
THEORY = frozenset({'rule', 'sections', 'important_notes', 'tldr', 'summary'})
VOCABULARY = frozenset({'example', 'example_translation'})
COMMON = frozenset({'question', 'correct_answer', 'alternatives', 'explanation', 'hint'})
EXERCISE_FIELDS = {
    'fill_blank': COMMON,
    'multiple_choice': COMMON | {'options'},
    'reorder': COMMON | {'words'},
    'translation': COMMON | {'sentence'},
    'error_correction': COMMON | {'sentence', 'error_word', 'correct_word', 'correct_sentence', 'full_correct'},
    'transformation': COMMON | {'original'},
}
SHAPES = {
    'grammar_exercise.patch': {'exercise_id', 'before', 'set'},
    'grammar_exercise.replace': {'exercise_id', 'before', 'new'},
    'grammar_theory.patch': {'lesson_id', 'topic_id', 'before', 'set'},
    'grammar_theory.copy': {'lesson_id', 'topic_id', 'before', 'from', 'fields'},
    'vocabulary_example.patch': {'lesson_id', 'english', 'before', 'set'},
}
THEORY_MARKUP = re.compile(r'</?(?:b|strong|i|em|u|sub|sup|code)>|<br\s*/?>', re.I)


class Conflict(ValueError):
    """The addressed material can no longer be updated as proposed."""


@dataclass
class Change:
    status: str
    address: str
    details: Any
    writes: tuple = ()
    replacement: tuple | None = None
    revision: str | None = None

    def summary(self) -> dict:
        return {'status': self.status, 'address': self.address, 'details': self.details,
                'revision': self.revision or content_digest([
                    [model.id, fields] for model, fields in self.writes
                ] + ([self.replacement[2]] if self.replacement else []))}


def document(operations: list[dict]) -> dict:
    return {'kind': KIND, 'schema_version': 1, 'operations': operations}


def _unique_pairs(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('JSON содержит повторяющиеся ключи.')
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError(f'Число {value} недопустимо в JSON.')


def read_package(stream: BinaryIO) -> list:
    data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError('Размер JSON превышает 4 МБ.')
    try:
        package = json.loads(data.decode('utf-8'), object_pairs_hook=_unique_pairs, parse_constant=_invalid_constant)
        json.dumps(package, allow_nan=False, ensure_ascii=False).encode()
    except (UnicodeError, RecursionError, ValueError) as error:
        raise ValueError('Загрузите корректный JSON в UTF-8 без повторяющихся ключей.') from error
    if (not isinstance(package, dict) or package.keys() != {'kind', 'schema_version', 'operations'}
            or package['kind'] != KIND or type(package['schema_version']) is not int or package['schema_version'] != 1
            or not isinstance(package['operations'], list) or not 1 <= len(package['operations']) <= MAX_OPERATIONS):
        raise ValueError('Ожидается content_patch v1 с 1–1000 операциями.')
    return package['operations']


def needs_admin(operations: list) -> bool:
    return any(isinstance(op, dict) and isinstance(op.get('op'), str)
               and op['op'].startswith(('grammar_exercise.', 'grammar_theory.')) for op in operations)


def _mapping(value: object, allowed: set | frozenset, *, required: bool = False) -> dict:
    if not isinstance(value, dict) or not value.keys() <= allowed or (required and value.keys() != allowed):
        raise ValueError('Проверьте поля и структуру операции.')
    return value


def _valid_id(value: object) -> bool:
    return type(value) is int and 0 < value <= 2_147_483_647


def _operation(op: object) -> tuple:
    name = op.get('op') if isinstance(op, dict) else None
    if not isinstance(name, str) or name not in SHAPES:
        raise ValueError('Тип операции не поддерживается.')
    _mapping(op, SHAPES[name] | {'op'}, required=True)
    for field in ('exercise_id', 'topic_id', 'lesson_id'):
        if field in op and not _valid_id(op[field]):
            raise ValueError(f'Проверьте {field}.')
    if name.startswith('grammar_exercise.'):
        return ('exercise', op['exercise_id'])
    if name.startswith('grammar_theory.'):
        return ('theory', op['lesson_id'])
    _text(op['english'], 500)
    return ('vocabulary', op['lesson_id'], op['english'])


def field_snapshot(row: dict, key: str) -> dict:
    return {'value': row[key]} if key in row else {'missing': True}


def _restore(row: dict, values: dict) -> dict:
    restored = row.copy()
    for key, slot in values.items():
        if isinstance(slot, dict) and slot.keys() == {'value'}:
            restored[key] = slot['value']
        elif isinstance(slot, dict) and slot.keys() == {'missing'} and slot['missing'] is True:
            restored.pop(key, None)
        else:
            raise ValueError(f'Неверный снимок поля {key}.')
    return restored


def _sha(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch('[a-f0-9]{64}', value):
        raise ValueError('Нужен SHA-256 из выгрузки.')
    return value


def _text(value: object, limit: int = 4000, *, empty: bool = False) -> None:
    if (not isinstance(value, str) or len(value) > limit or (not empty and not value.strip())
            or any(ord(char) < 32 and char not in '\n\t' for char in value) or '<' in value or '>' in value):
        raise ValueError('Ожидается обычный текст допустимой длины.')


def _diff(before: dict, after: dict, keys: Any) -> dict:
    return {key: {'before': field_snapshot(before, key), 'after': field_snapshot(after, key)}
            for key in sorted(keys) if field_snapshot(before, key) != field_snapshot(after, key)}


def export_exercises(exercises: list[GrammarExercise]) -> dict:
    return document([
        {'op': 'grammar_exercise.patch', 'exercise_id': exercise.id,
         'before': {'sha256': editor_revision(exercise),
                    'values': {key: field_snapshot({**exercise.content, 'difficulty': exercise.difficulty}, key)
                               for key in sorted(EXERCISE_FIELDS[exercise.exercise_type] | {'difficulty'})}},
         'set': {}}
        for exercise in exercises if exercise.exercise_type in EXERCISE_FIELDS
        and not guided_topic(exercise.topic) and not exercise.content.get('guided_key')
    ])


def _difficulty(value: object) -> None:
    if type(value) is not int or not 1 <= value <= 3:
        raise ValueError('Сложность должна быть от 1 до 3.')


def _validate_exercise(exercise: Any, content: dict, fields: dict) -> None:
    for key, value in fields.items():
        if key == 'difficulty':
            _difficulty(value)
        elif key in ('words', 'options', 'alternatives') or (key == 'correct_answer' and isinstance(value, list)):
            if not isinstance(value, list) or len(value) > 40:
                raise ValueError(f'{key}: ожидается список до 40 строк.')
            for item in value:
                _text(item, 500)
        elif key == 'correct_answer' and exercise.exercise_type == 'multiple_choice' and type(value) is int:
            continue
        else:
            _text(value, empty=key in ('hint', 'explanation'))
    kind = exercise.exercise_type
    canonical = content
    if kind == 'multiple_choice':
        options = content.get('options')
        if (not isinstance(options, list) or not 2 <= len(options) <= 12
                or any(not isinstance(option, str) or not option.strip() for option in options)
                or len({option.strip() for option in options}) != len(options)):
            raise ValueError('Укажите от 2 до 12 разных непустых вариантов.')
        if 'correct_answer' not in content and 'correct_index' in content:
            canonical = {**content, 'correct_answer': content['correct_index']}
    validate_exercise_content(kind, canonical)
    if not practice_renderable(kind, content):
        raise ValueError('Задание без видимого условия не покажется в практике: заполните условие.')
    if kind in EXERCISE_FIELDS.keys() - {'transformation'}:
        _validate(exercise, content)


def practice_renderable(kind: str, content: dict) -> bool:
    """Mirror ``isRenderable`` in static/js/grammar/practice.js, which silently drops the rest."""
    def text(*keys: str) -> str:
        # Same short-circuit as the JS ``a || b || c``: the first non-empty value wins.
        return next((str(content[key]).strip() for key in keys
                     if content.get(key) not in (None, '') and str(content[key]).strip()), '')

    if kind == 'reorder':
        return isinstance(content.get('words'), list) and len(content['words']) > 0
    if kind == 'multiple_choice':
        return isinstance(content.get('options'), list) and len(content['options']) >= 2
    if kind == 'matching':
        return isinstance(content.get('pairs'), list) and len(content['pairs']) > 0
    if kind == 'true_false':
        return bool(text('statement', 'question'))
    if kind == 'error_correction':
        return bool(text('sentence', 'question'))
    if kind == 'fill_blank':
        return bool(re.search(r'_{2,}', str(content.get('question') or ''))) or bool(text('sentence'))
    return bool(text('question', 'sentence', 'statement', 'original'))


def _exercise(op: dict, exercise: GrammarExercise, topic: GrammarTopic) -> Change:
    address = f'Упражнение №{exercise.id}'
    if guided_topic(topic) or exercise.content.get('guided_key'):
        raise Conflict('Это задание правится через редактор guided-материала.')
    replacing = op['op'].endswith('.replace')
    before = _mapping(op['before'], {'sha256'} if replacing else {'sha256', 'values'})
    expected = _sha(before.get('sha256'))
    if exercise.content.get('guided_retired'):
        if replacing and exercise.content.get(EDITORIAL_REPLACEMENT_DIGEST) == content_digest(op):
            return Change('noop', address, {})
        raise Conflict('Задание снято с показа.')
    current = editor_revision(exercise)
    active = active_lab_override(exercise)
    if replacing:
        if expected != current or exercise.answer_review_override:
            raise Conflict('Ревизия задания изменилась или на нём есть решение по ответу.')
        new = _mapping(op['new'], {'exercise_type', 'content', 'difficulty'}, required=True)
        kind, data, difficulty = new['exercise_type'], new['content'], new['difficulty']
        if not isinstance(kind, str) or kind not in EXERCISE_FIELDS:
            raise ValueError('Тип нового упражнения не поддерживается.')
        data = _mapping(data, EXERCISE_FIELDS[kind])
        _difficulty(difficulty)
        _validate_exercise(SimpleNamespace(id=exercise.id, exercise_type=kind), data, data)
        if 'source' in exercise.content:
            data = {**data, 'source': exercise.content['source']}
        if (kind, data) == (exercise.exercise_type, exercise.content):
            raise ValueError('Для правки существующего задания используйте patch.')
        replacement = ImportedExercise(kind, data, exercise.order, difficulty)
        return Change('change', address, {'Замена · старое задание будет снято, история сохранится': {
            'before': {'type': exercise.exercise_type, 'difficulty': exercise.difficulty, 'content': exercise.content},
            'after': {'type': kind, 'difficulty': difficulty, 'content': data},
        }},
                      replacement=(exercise, replacement, content_digest(op)))
    allowed = EXERCISE_FIELDS.get(exercise.exercise_type)
    if allowed is None:
        raise ValueError('Тип задания не поддерживается.')
    fields = _mapping(op['set'], allowed | {'difficulty'})
    base = {**exercise.content, 'difficulty': exercise.difficulty}
    values = _mapping(before.get('values', {}), allowed | {'difficulty'})
    after = {**base, **fields}
    if expected != current:
        if fields.keys() <= values.keys() and after == base:
            restored = _restore(base, {key: values[key] for key in fields})
            raw = {key: value for key, value in restored.items() if key != 'difficulty'}
            override = rebased_lab_override(exercise, raw, {})
            if expected == content_digest([exercise.id, exercise.topic_id, exercise.exercise_type,
                                           raw, override, exercise.order, restored.get('difficulty')]):
                return Change('noop', address, {})
        raise Conflict('Ревизия задания изменилась. Выгрузите текущую версию.')
    if after == base:
        return Change('noop', address, {})
    if exercise.answer_review_override and fields.keys() - {'difficulty', 'hint', 'explanation'}:
        raise Conflict('Правка может изменить действие принятого решения по ответу.')
    authored = {key: value for key, value in after.items() if key != 'difficulty'}
    override = rebased_lab_override(exercise, authored, {})
    effective = lab_content_with_patch(authored, active['patch']) if active else authored
    _validate_exercise(exercise, effective, fields)
    return Change('change', address, _diff(base, after, fields), (
        (exercise, {'content': authored, 'difficulty': after['difficulty'], 'answer_review_override': override}),
    ))


def theory_revision(row: Any) -> str:
    return content_digest([row.id, row.content])


def _theory_leaf(value: object) -> None:
    if isinstance(value, str):
        _text(THEORY_MARKUP.sub('', unescape(value)), 12000, empty=True)
    elif isinstance(value, (list, dict)):
        for child in value.values() if isinstance(value, dict) else value:
            _theory_leaf(child)
    elif type(value) not in (int, float, bool, type(None)):
        raise ValueError('Неподдерживаемое значение теории.')


_SUMMARY_KEYS = frozenset({'title', 'table', 'rules', 'affirmative', 'negative', 'question'})


def _summary_rows(rows: object) -> None:
    if not isinstance(rows, list) or not all(isinstance(row, dict) and row for row in rows):
        raise ValueError('summary: таблица должна быть списком объектов-строк.')
    for row in rows:
        if not any(cell != 'audio' and isinstance(row[cell], (str, int, float)) and str(row[cell]).strip()
                   for cell in ordered_theory_keys(row)):
            raise ValueError('summary: строка таблицы не содержит видимых ячеек.')


def _theory_summary(value: object) -> None:
    """Accept only the shapes grammar_lab/topic_detail.html renders; an empty value clears the block."""
    if value in ({}, []):
        return
    if isinstance(value, list):
        _summary_rows(value)
        return
    if not isinstance(value, dict):
        raise ValueError('summary: строка не отображается на странице темы — нужна таблица или объект.')
    unknown = value.keys() - _SUMMARY_KEYS
    if unknown:
        raise ValueError(f'summary: неизвестные ключи {", ".join(sorted(unknown))}.')
    if 'title' in value and not isinstance(value['title'], str):
        raise ValueError('summary.title: ожидается текст.')
    for key in ('affirmative', 'negative', 'question'):
        if key in value and not isinstance(value[key], str):
            raise ValueError(f'summary.{key}: ожидается текст.')
    if 'rules' in value and (not isinstance(value['rules'], list) or not value['rules']
                             or any(not isinstance(rule, str) or not rule.strip() for rule in value['rules'])):
        raise ValueError('summary.rules: ожидается непустой список строк.')
    if 'table' in value:
        _summary_rows(value['table'])
    if not (value.get('table') or value.get('rules')
            or any(str(value.get(key) or '').strip() for key in ('affirmative', 'negative', 'question'))):
        raise ValueError('summary: нечего показать — добавьте table, rules или affirmative/negative/question.')


def _theory_sections(sections: object) -> None:
    if not isinstance(sections, list) or not all(isinstance(item, dict) for item in sections):
        raise ValueError('sections должен быть списком объектов.')
    for index, section in enumerate(sections, 1):
        for key in ('table', 'rules'):
            if key not in section:
                continue
            rows = section[key]
            if not isinstance(rows, list) or not all(isinstance(row, dict) and row for row in rows):
                raise ValueError(f'Раздел {index}: {key} должен содержать объекты.')
            for row in rows:
                if key == 'table' and not any(
                    cell != 'audio' and isinstance(row[cell], (str, int, float)) and str(row[cell]).strip()
                    for cell in ordered_theory_keys(row)
                ):
                    raise ValueError(f'Раздел {index}: строка таблицы не содержит видимых ячеек.')
                if key == 'rules' and (not isinstance(row.get('rule'), str) or not row['rule'].strip()
                                       or not isinstance(row.get('examples'), list) or not row['examples']
                                       or any(not isinstance(example, str) or not example.strip()
                                              for example in row['examples'])):
                    raise ValueError(f'Раздел {index}: в rules нужны rule и examples.')


def _theory(op: dict, lesson: Lessons, topic: GrammarTopic) -> Change:
    address = f'Теория · урок №{lesson.id} · тема №{topic.id}'
    if lesson.type != 'grammar' or lesson.grammar_topic_id != topic.id or guided_topic(topic):
        raise Conflict('Урок и тема не образуют редактируемую пару.')
    before = _mapping(op['before'], {'lesson_sha256', 'topic_sha256', 'lesson_values', 'topic_values'})
    models = {'lesson': lesson, 'topic': topic}
    allowed = {'lesson': THEORY | {'description'}, 'topic': THEORY}
    if op['op'].endswith('.copy'):
        source, fields = op['from'], op['fields']
        if (source not in ('lesson', 'topic') or not isinstance(fields, list) or not fields
                or any(not isinstance(key, str) or key not in THEORY for key in fields)
                or len(fields) != len(set(fields))):
            raise ValueError('Выберите источник и общие поля теории.')
        if any(key not in models[source].content for key in fields):
            raise ValueError('В источнике отсутствует выбранное поле. Уточните список полей.')
        updates = {'topic' if source == 'lesson' else 'lesson': {key: models[source].content[key] for key in fields}}
    else:
        updates = _mapping(op['set'], {'lesson', 'topic'})
    writes, changes, already = [], {}, False
    for side, model in models.items():
        expected = _sha(before.get(f'{side}_sha256'))
        fields = _mapping(updates.get(side, {}), allowed[side])
        values = _mapping(before.get(f'{side}_values', {}), allowed[side])
        after = {**model.content, **fields}
        if expected != theory_revision(model):
            restores = {key: values[key] for key in fields if key in values}
            if (not fields or fields.keys() != restores.keys() or after != model.content
                    or expected != content_digest([model.id, _restore(model.content, restores)])):
                raise Conflict(f'Версия «{side}» изменилась.')
            already = True
        if after != model.content:
            for field, value in fields.items():
                _theory_leaf(value)
                if field in ('rule', 'description') and not isinstance(value, str):
                    raise ValueError(f'{field}: ожидается текст.')
                if field in ('important_notes', 'tldr') and (
                    not isinstance(value, list) or any(not isinstance(item, str) for item in value)
                ):
                    raise ValueError(f'{field}: ожидается список строк.')
                if field == 'summary' and side == 'topic':
                    # Only the Lab topic page renders summary; the course lesson keeps it as a mirror.
                    _theory_summary(value)
                if field == 'sections':
                    _theory_sections(value)
            changes[side] = _diff(model.content, after, fields)
            writes.append((model, {'content': after}))
    if already and writes:
        raise Conflict('Одно из зеркал изменилось. Нужен свежий предпросмотр.')
    return Change('change' if writes else 'noop', address, changes, tuple(writes))


def _vocabulary(op: dict, lesson: Lessons, working: dict) -> Change:
    address = f'Урок №{lesson.id} · {op["english"]}'
    cards = working.get('vocabulary')
    if lesson.type != 'vocabulary' or not isinstance(cards, list):
        raise Conflict('Урок не содержит редактируемых карточек словаря.')
    matches = [i for i, card in enumerate(cards) if isinstance(card, dict) and card.get('english') == op['english']]
    if not matches:
        raise LookupError('Карточка не найдена.')
    if len(matches) != 1:
        raise Conflict('Найдено несколько карточек с этим ключом.')
    fields = _mapping(op['set'], VOCABULARY)
    before = _mapping(op['before'], VOCABULARY)
    if not fields or 'example' not in before or not fields.keys() <= before.keys():
        raise ValueError('Нужны прежний пример и прежние значения всех меняемых полей.')
    for value in fields.values():
        _text(value)
    index = matches[0]
    card = cards[index]
    for key, slot in before.items():
        restored = _restore({}, {key: slot})
        # The comparison preserves absent, null and empty.
        if field_snapshot(card, key) != field_snapshot(restored, key) and (key not in fields or card.get(key) != fields[key]):
            raise Conflict(f'Прежнее значение {key} изменилось.')
    after = {**card, **fields}
    if after == card:
        return Change('noop', address, {})
    if any(field_snapshot(card, key) != value for key, value in before.items()):
        raise Conflict('Пример изменился частично. Нужна актуальная выгрузка.')
    result = {**working, 'vocabulary': [*cards[:index], after, *cards[index + 1:]]}
    return Change('change', address, _diff(card, after, fields), ((lesson, {'content': result}),),
                  revision=content_digest([lesson.id, op['english'], before]))


def _load(model: Any, ids: set[int], lock: bool) -> dict:
    if not ids:
        return {}
    query = model.query.filter(model.id.in_(ids)).populate_existing().order_by(model.id)
    return {row.id: row for row in (query.with_for_update() if lock else query).all()}


def plan(operations: list, *, lock: bool = False) -> list[Change]:
    addresses = []
    for op in operations:
        try:
            addresses.append(_operation(op))
        except ValueError as error:
            addresses.append(str(error))
    exercises = {key[1] for key in addresses if isinstance(key, tuple) and key[0] == 'exercise'}
    exercise_topics = _load(GrammarExercise, exercises, False)
    theory_topics = {op['topic_id'] for op, key in zip(operations, addresses, strict=True)
                     if isinstance(key, tuple) and key[0] == 'theory'}
    topics = _load(GrammarTopic, {row.topic_id for row in exercise_topics.values()} | theory_topics, lock)
    linked_counts = Counter(
        topic_id for (topic_id,) in Lessons.query.with_entities(Lessons.grammar_topic_id)
        .filter(Lessons.grammar_topic_id.in_(theory_topics), Lessons.type == 'grammar').all()
    ) if theory_topics else {}
    exercise_rows = _load(GrammarExercise, exercises, lock) if lock else exercise_topics
    lessons = _load(Lessons, {key[1] for key in addresses if isinstance(key, tuple) and key[0] != 'exercise'}, lock)
    working = {}
    counts = Counter(key for key in addresses if isinstance(key, tuple))
    # A topic is one of the two write targets of a theory operation.
    topic_counts = Counter(op['topic_id'] for op, key in zip(operations, addresses, strict=True)
                           if isinstance(key, tuple) and key[0] == 'theory')
    changes = []
    for index, (op, key) in enumerate(zip(operations, addresses, strict=True), 1):
        label = f'Операция {index}'
        if isinstance(key, tuple):
            if key[0] == 'exercise':
                label = f'Упражнение №{key[1]}'
            elif key[0] == 'theory':
                label = f'Теория · урок №{key[1]} · тема №{op["topic_id"]}'
            else:
                label = f'Урок №{key[1]} · {key[2]}'
        try:
            if isinstance(key, str):
                raise ValueError(key)
            if counts[key] != 1 or (key[0] == 'theory' and topic_counts[op['topic_id']] != 1):
                raise Conflict('Адрес встречается несколько раз в пакете.')
            if key[0] == 'exercise':
                row = exercise_rows[key[1]]
                change = _exercise(op, row, topics[row.topic_id])
            elif key[0] == 'theory':
                lesson, topic = lessons[key[1]], topics[op['topic_id']]
                if linked_counts.get(topic.id) != 1:
                    raise Conflict('Тема должна быть связана ровно с одним уроком грамматики.')
                change = _theory(op, lesson, topic)
            else:
                lesson = lessons[key[1]]
                change = _vocabulary(op, lesson, working.get(lesson.id, lesson.content))
                if change.writes:
                    working[lesson.id] = change.writes[0][1]['content']
        except (KeyError, LookupError) as error:
            change = Change('missing', label, error.args[0] if isinstance(error.args[0], str) else 'Материал не найден.')
        except Conflict as error:
            change = Change('conflict', label, str(error))
        except ValueError as error:
            change = Change('invalid', label, str(error))
        changes.append(change)
    return changes


def write(changes: list[Change]) -> None:
    for change in changes:
        for model, fields in change.writes:
            for field, value in fields.items():
                setattr(model, field, value)
        if change.replacement:
            old, new, digest = change.replacement
            apply_replacement(old.topic, ExerciseImportPlan(0, [new], [old], []))
            old.content = {**old.content, EDITORIAL_REPLACEMENT_DIGEST: digest}
