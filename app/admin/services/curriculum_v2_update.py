"""Correct the text of a published v2 module in place from its authored JSON.

The update keeps lesson ids, learner progress, attempts and SRS untouched.
Anything learner data or grading depends on must stay the same: the lesson
list and types, the JSON skeleton, every content key, option identities and
the correct option, the fields graders dispatch on, and what the graders
accept. The last one is decided by ``grading_fingerprint``, computed by the
graders' own derivations, so any text that does not change it may change.

The plan is staged on the live rows without flushing. The preview discards it
with a rollback; the apply commits it with the audit entry, all modules of an
upload in one transaction.
"""
# ruff: noqa: RUF001 -- messages are shown to the owner in Russian.

import json
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

from sqlalchemy.orm.attributes import set_committed_value

from app.admin.services.curriculum_audio import check_published_audio_change, course_audio_report
from app.admin.services.curriculum_audio_matching import audio_places, audio_slots
from app.admin.services.curriculum_v2_import import (
    _authored_lessons, _lesson_description, _title, draft_key, lock_curriculum_level,
)
from app.curriculum.answer_disputes import keeps_applied_course_decisions, preserve_approved_answers
from app.curriculum.answer_keys import reconcile_choice_bindings
from app.curriculum.content_fields import ANSWER_MIRRORS, LOCALIZABLE
from app.curriculum.grading_fingerprint import grading_fingerprint
from app.curriculum.localizations import set_source_bindings, source_revision
from app.curriculum.models import CEFRLevel, LessonLocalization, Lessons, Module
from app.curriculum.prerequisites import normalize_prerequisites
from app.utils.db import db

# Fields graders dispatch on (question kind, input and checking mode, scoring).
# Collected from process_quiz_submission / grading.py, the native grade() and
# rows_for(), final_exam.eligible_row and the writing policy.
GRADING_SWITCHES = frozenset({
    'type', 'input', 'input_mode', 'mode', 'kind', 'question_type', 'answer_type', 'exercise_type',
    'prompt_role', 'order_terminal', 'exact_answer', 'correct_order', 'guided_key', 'target_construction',
    'constraints', 'required_words', 'writing_mode', 'direction', 'multiple', 'multi_select',
    'case_sensitive', 'scoring', 'partial_credit', 'weight', 'points', 'passing_score', 'min_words',
    'min_sentences', 'assessment', 'left_options', 'lesson_type', 'same_sentence',
})
# Ids and references the projections resolve (guided steps, recall maps,
# audio declarations): their internal paths come from the keyed source, and
# these names cover the same roles in rows the keyed walk does not classify.
REFERENCE_FIELDS = frozenset({
    'id', 'ids', 'ref', 'refs', 'key', 'step', 'steps', 'target', 'anchor', 'anchors', 'question_ids',
    'content_key', 'correct_option_key', 'external_key', 'guided_key', 'recording_ref', 'script_ref',
})
REFERENCE_SUFFIXES = ('_id', '_ids', '_key', '_keys', '_ref', '_refs', '_file')
# Recording URLs belong to the audio workflow, not to the authored text.
_AUDIO_URL_KEYS = frozenset({'audio', 'audio_url', 'audio_clip_url', 'review_audio_url', 'audio_id', 'audio_ref'})
STATUS_NAMES = {'published': 'опубликованный', 'reviewed': 'проверенный', 'draft': 'черновик'}


class PublishedUpdateError(ValueError):
    """The upload cannot be applied in place. The message lists every reason."""


@dataclass
class FieldChange:
    path: str
    old: str
    new: str


@dataclass
class LessonChange:
    lesson_id: int
    number: int
    title: str
    type: str
    changes: list[FieldChange]
    new_revision: bool
    # locale -> status of the translation that becomes outdated
    outdated: dict[str, str] = field(default_factory=dict)
    audio_texts: list[FieldChange] = field(default_factory=list)


@dataclass
class ModuleUpdatePlan:
    code: str
    module_id: int
    title: str
    digest: str
    module_changes: list[FieldChange]
    lessons: list[LessonChange]
    audio_texts: list[FieldChange]
    audio_blocker: str | None

    @property
    def field_count(self) -> int:
        return len(self.module_changes) + sum(len(lesson.changes) for lesson in self.lessons)

    @property
    def revised_lessons(self) -> list[LessonChange]:
        return [lesson for lesson in self.lessons if lesson.new_revision]

    @property
    def outdated_by_locale(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for lesson in self.lessons:
            for locale, status in lesson.outdated.items():
                if status == 'published':
                    counts[locale] = counts.get(locale, 0) + 1
        return dict(sorted(counts.items()))

    @property
    def all_audio_texts(self) -> list[FieldChange]:
        return [*self.audio_texts, *(change for lesson in self.lessons for change in lesson.audio_texts)]


def _label(path: tuple) -> str:
    text = ''
    for part in path:
        text += f'[{part}]' if isinstance(part, int) else (f'.{part}' if text else str(part))
    return text


class _Missing:
    """A field present on one side only."""

    def __repr__(self) -> str:
        return '<missing>'


MISSING = _Missing()


def _show(value: Any) -> str:
    if value is MISSING:
        return '(нет поля)'
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _keep_live_audio(new: Any, live: Any) -> Any:
    """Copy the managed recording URLs of the live rows onto the authored rows."""
    if isinstance(new, dict) and isinstance(live, dict):
        result = {}
        for key, value in new.items():
            if key in _AUDIO_URL_KEYS:
                if key in live:
                    result[key] = live[key]
                continue
            result[key] = _keep_live_audio(value, live.get(key))
        for key in _AUDIO_URL_KEYS & live.keys() - result.keys():
            result[key] = live[key]
        return result
    if isinstance(new, list) and isinstance(live, list) and len(new) == len(live):
        return [_keep_live_audio(item, other) for item, other in zip(new, live, strict=True)]
    return new


def _diff(old: Any, new: Any, path: tuple, changes: list, problems: list) -> None:
    if type(old) is not type(new) and not (isinstance(old, (int, float)) and isinstance(new, (int, float))
                                           and not isinstance(old, bool) and not isinstance(new, bool)):
        problems.append(f'{_label(path)}: изменился тип значения')
    elif isinstance(old, dict):
        # A text field added or removed is judged with the other text changes.
        for key in sorted(old.keys() - new.keys()):
            if isinstance(old[key], str):
                changes.append(((*path, key), old[key], MISSING))
            else:
                problems.append(f'{_label((*path, key))}: поле удалено')
        for key in sorted(new.keys() - old.keys()):
            if isinstance(new[key], str):
                changes.append(((*path, key), MISSING, new[key]))
            else:
                problems.append(f'{_label((*path, key))}: поле добавлено')
        for key in old.keys() & new.keys():
            _diff(old[key], new[key], (*path, key), changes, problems)
    elif isinstance(old, list):
        if len(old) != len(new):
            problems.append(f'{_label(path)}: было элементов {len(old)}, в файле {len(new)}')
        else:
            for index, (left, right) in enumerate(zip(old, new, strict=True)):
                _diff(left, right, (*path, index), changes, problems)
    elif old != new:
        changes.append((path, old, new))


def _binding_identity(bindings: dict | None) -> dict | None:
    if not bindings:
        return None
    return {
        # Translation addresses by position. A field may enter or leave the
        # translated set when its text gains or loses Cyrillic; its key may not move.
        'fields': {(tuple(row['path']), row['field']): row['key'] for row in bindings['fields']},
        'choices': sorted(
            (tuple(row['path']), row['key'], tuple(row['option_keys']), row['correct_key'] or '')
            for row in bindings['choices']
        ),
        'selections': sorted(
            (tuple(row['path']), row['key'], row['field'], tuple(row['items'])) for row in bindings['selections']
        ),
        'internal': sorted(tuple(path) for path in bindings.get('internal_paths', [])),
    }


UNBOUND_MESSAGE = ('опубликованный урок не привязан к ключам исходника, поэтому нельзя проверить, '
                   'что верный вариант ответа не меняется. Сначала загрузите опубликованный JSON без правок '
                   'в «Переводы → Привязать исходник», затем повторите исправление')


def _key_problems(live: dict | None, new: dict) -> list[str]:
    before, after = _binding_identity(live), _binding_identity(new)
    if before is None:
        # Without stored keys the live correct option cannot be identified, and
        # a changed ``correct_option_key`` together with its mirror would pass.
        return [UNBOUND_MESSAGE]
    problems = []
    if before['choices'] != after['choices']:
        problems.append('изменились задания с выбором: ключи вариантов, их порядок или верный вариант')
    if before['selections'] != after['selections']:
        problems.append('изменились задания на порядок или соответствие: ключи элементов или их порядок')
    if before['internal'] != after['internal']:
        problems.append('изменился состав служебных полей')
    moved = sorted(_label(path) for path, name in before['fields'].keys() & after['fields'].keys()
                   if before['fields'][path, name] != after['fields'][path, name])
    if moved:
        problems.append(f"изменились ключи content_key у полей {', '.join(moved[:5])}")
    return problems


def _live_choice_problems(lesson_type: str, content: Any, bindings: dict) -> list[str]:
    """The stored keys may predate an edit of the live row: check the answer the live row grades."""
    from app.curriculum.grading import legacy_choice_index

    problems = []
    for binding in bindings['choices']:
        try:
            row = _at(content, binding['path'])
        except (KeyError, IndexError, TypeError):
            row = None
        options = row.get('options') if isinstance(row, dict) else None
        if (not isinstance(options, list) or len(options) != len(binding['option_keys'])
                or legacy_choice_index(row, grammar=lesson_type == 'grammar')
                != binding['option_keys'].index(binding['correct_key'])):
            problems.append(f"{_label(('content', *binding['path']))}: верный вариант в опубликованном уроке "
                            'не совпадает с привязкой ключей. Сначала привяжите исходник заново '
                            '(«Переводы → Привязать исходник»)')
    return problems


def _at(document: Any, path: Any) -> Any:
    for part in path:
        document = document[part]
    return document


def reference_paths(bindings: dict) -> set:
    """Internal paths of a keyed lesson that act as references.

    The legacy answer mirror of a keyed choice is internal too, but it follows
    its option's wording and is checked by the option key instead.
    """
    mirrors = {('content', *binding['path'], name) for binding in bindings['choices'] for name in ANSWER_MIRRORS}
    return {tuple(path) for path in bindings.get('internal_paths', [])} - mirrors


def _is_reference(path: tuple, internal: set) -> bool:
    """Ids, references, keys and file names: projections look them up, learners never read them."""
    names = [part for part in path if isinstance(part, str)]
    return path in internal or any(
        name in REFERENCE_FIELDS or name.endswith(REFERENCE_SUFFIXES) for name in names[1:]
    )


def _first_line_problems(changes: list[tuple], localizable: set, was_localizable: set,
                         internal: set) -> list[str]:
    """Structural limits that hold before any grading comparison."""
    problems = []
    for path, old, new in changes:
        leaf = [part for part in path if isinstance(part, str)][-1]
        if leaf in GRADING_SWITCHES and path[:1] == ('content',):
            # The grader dispatches on these: a different value is a different exercise.
            problems.append(f'{_label(path)}: изменён тип или режим проверки задания '
                            f'({_show(old)} → {_show(new)})')
        elif _is_reference(path, internal) and path not in localizable | was_localizable:
            problems.append(f'{_label(path)}: изменена служебная ссылка или идентификатор '
                            f'({_show(old)} → {_show(new)})')
        elif old is MISSING or new is MISSING:
            # Only Russian learner-facing text may appear or disappear.
            if path not in (was_localizable if new is MISSING else localizable):
                problems.append(f"{_label(path)}: поле {'удалено' if new is MISSING else 'добавлено'}")
        elif not isinstance(old, str) or not isinstance(new, str):
            problems.append(f'{_label(path)}: изменено значение {_show(old)} → {_show(new)}')
    return problems


def _with_change(document: dict, path: tuple, value: Any) -> dict:
    changed = deepcopy(document)
    parent = _at(changed, path[:-1])
    if value is MISSING:
        del parent[path[-1]]
    else:
        parent[path[-1]] = value
    return changed


def _grading_problems(lesson_type: str, lesson_id: int, changes: list[tuple], old_document: dict,
                      new_document: dict, old_bindings: dict, new_bindings: dict) -> list[str]:
    """Refuse when what the graders accept differs, naming the fields responsible.

    The fingerprint is computed by the graders' own derivations, so a field is
    judged by its effect on grading, whatever its name, language or
    localization class.
    """
    before = grading_fingerprint(lesson_type, old_document['content'], old_bindings, lesson_id)
    after = grading_fingerprint(lesson_type, new_document['content'], new_bindings, lesson_id)
    if isinstance(before.get('rows'), dict) or isinstance(after.get('rows'), dict):
        return ['не удалось проверить, как правка влияет на оценку ответов урока']
    if before == after:
        return []
    named = [
        path for path, _old, new in changes if path[:1] == ('content',)
        and grading_fingerprint(lesson_type, _with_change(old_document, path, new)['content'],
                                old_bindings, lesson_id) != before
    ] or [path for path, _old, _new in changes]
    return [f'{_label(path)}: изменён ответ или текст, который участвует в проверке' for path in named]


def _projections(lesson: Lessons) -> dict[str, str | None]:
    """Run the learner-facing projections of a lesson; map each to its error, or None.

    Works on the in-memory lesson, so the staged content is checked before
    anything is written.
    """
    from app.admin.services.curriculum_audio_matching import audio_places as places
    from app.api.native_content import EXTENDED, content_for, rows_for
    from app.api.native_lessons import project_course_document, project_questions
    from app.curriculum.localizations import localized_lesson_content, source_rows
    from app.curriculum.validators import LessonContentValidator

    def attempt(call) -> str | None:
        try:
            call()
        except Exception as error:  # Any failure means the lesson will not open.
            return getattr(error, 'code', None) or type(error).__name__
        return None

    def native() -> None:
        if lesson.type in EXTENDED or lesson.type in ('grammar', 'quiz'):
            questions = project_questions(lesson)
            project_course_document(lesson, questions, content_for(lesson))

    def translations() -> None:
        for item in LessonLocalization.query.filter_by(lesson_id=lesson.id, status='published'):
            localized_lesson_content(lesson, item.locale, require_enabled=False)

    results = {
        'проверка содержимого урока на сайте': attempt(
            lambda: LessonContentValidator.validate(lesson.type, deepcopy(lesson.content))),
        'урок в мобильном приложении': attempt(native),
        'вопросы урока': attempt(lambda: rows_for(lesson)) if lesson.type in EXTENDED else None,
        'места для аудио': attempt(lambda: list(places(lesson.number, lesson.type, lesson.content))),
        'поля переводов': attempt(lambda: source_rows(lesson) if lesson.content_keys else None),
        'переводы для учеников': attempt(translations),
    }
    if lesson.type == 'final_test':
        from app.curriculum.final_exam import source_questions

        results['вопросы итогового теста'] = attempt(lambda: source_questions(lesson, content_for(lesson)))
    return results


def _audio_texts(lesson: Lessons, old: dict, new: dict) -> list[FieldChange]:
    """Audio places whose text changes, labelled with the declared recording to re-upload."""
    from app.curriculum.content_fields import AUDIO_FILE_FIELDS

    before = {place.key: place.text for place in audio_places(lesson.number, lesson.type, old)}
    after = {place.key: place for place in audio_places(lesson.number, lesson.type, new)}
    changes = []
    for key in sorted(before.keys() | after.keys(), key=str):
        place = after.get(key)
        text = place.text if place else ''
        if before.get(key) == text:
            continue
        name = place.node.get(AUDIO_FILE_FIELDS.get(key[2], '')) if place else None
        label = f'Урок №{lesson.number}, {key[1]}.{key[2]}' + (f' · {name}' if isinstance(name, str) else '')
        changes.append(FieldChange(label, before.get(key, ''), text))
    return changes


def _slot_texts(old_raw: Any, new_raw: Any) -> list[FieldChange]:
    before, after = audio_slots(old_raw), audio_slots(new_raw)
    return [
        FieldChange(f'audio_todo №{index:02d}', (before.get(index) or {}).get('text', ''),
                    (after.get(index) or {}).get('text', ''))
        for index in sorted(before.keys() | after.keys())
        if (before.get(index) or {}).get('text') != (after.get(index) or {}).get('text')
    ]


def published_module(data: dict, *, lock: bool) -> Module | None:
    """The published v2 module an upload addresses, or None."""
    level_code, number = draft_key(data)
    level = CEFRLevel.query.filter_by(code=level_code).one_or_none()
    if level is None:
        return None
    if lock:
        lock_curriculum_level(level.id)
    query = Module.query.filter_by(level_id=level.id, number=number, curriculum_version=2).populate_existing()
    module = (query.with_for_update() if lock else query).one_or_none()
    return module if module is not None and module.is_published else None


def stage_published_update(data: dict, *, lock: bool) -> ModuleUpdatePlan:
    """Stage the in-place update on the live rows without flushing it.

    Raises ``PublishedUpdateError`` with every structural reason. The caller
    commits (apply) or rolls back (preview).
    """
    level_code, number = draft_key(data)
    code = f'{level_code}.{number:02d}'
    source = data['module']
    title = _title(source.get('title'), code)
    authored = _authored_lessons(source)
    with db.session.no_autoflush:
        module = published_module(data, lock=lock)
        if module is None:
            raise PublishedUpdateError(f'{code}: опубликованный модуль v2 не найден.')
        query = Lessons.query.filter_by(module_id=module.id).order_by(Lessons.id).populate_existing()
        lessons = (query.with_for_update() if lock else query).all()
        problems: list[str] = []
        live: dict[int, Lessons] = {}
        for lesson in lessons:
            if lesson.number in live:
                problems.append(f'Урок №{lesson.number}: номер повторяется в опубликованном модуле')
            live[lesson.number] = lesson
        for lesson_number in sorted(authored.keys() - live.keys()):
            problems.append(f'Урок №{lesson_number}: нет в опубликованном модуле')
        for lesson_number in sorted(live.keys() - authored.keys()):
            problems.append(f'Урок №{lesson_number}: нет в файле')
        for lesson_number in sorted(authored.keys() & live.keys()):
            if authored[lesson_number][1] != live[lesson_number].type:
                problems.append(f'Урок №{lesson_number}: тип {live[lesson_number].type} → '
                                f'{authored[lesson_number][1]}')
        if (module.input_mode or 'selection_only') != source.get('input_mode', 'selection_only'):
            problems.append('Изменился режим ввода модуля (input_mode)')
        prerequisites = normalize_prerequisites(source.get('prerequisites', []), module.level_id,
                                                curriculum_version=2)
        if (module.prerequisites or []) != prerequisites:
            problems.append('Изменились условия доступа модуля (prerequisites)')
        if problems:
            raise PublishedUpdateError('\n'.join([f'{code}: структура отличается от опубликованного модуля.',
                                                  *problems]))

        previous_blockers = set(course_audio_report(module).blockers)
        module_changes = [
            FieldChange(f'Модуль · {name}', getattr(module, name) or '', value)
            for name, value in (('title', title), ('description', source.get('description', '')))
            if (getattr(module, name) or '') != value
        ]
        plans: list[LessonChange] = []
        staged: list[tuple[Lessons, dict, Any]] = []
        for lesson_number, (entry, lesson_type, content, keyed) in sorted(authored.items()):
            lesson = live[lesson_number]
            original = lesson.content
            old_content = deepcopy(original)
            old_bindings = deepcopy(lesson.content_keys)
            new_content = _keep_live_audio(content, old_content)
            old_document = {'title': lesson.title, 'description': lesson.description or '', 'content': old_content}
            lesson.content = new_content
            if lesson_type in ('quiz', 'grammar', 'translation_quiz', 'translation', 'final_test'):
                # The same owner decisions a draft re-import keeps.
                preserve_approved_answers(db.session, lesson)
            if lesson_type in ('quiz', 'grammar', 'translation_quiz'):
                reconcile_choice_bindings(keyed, lesson.content, grammar=lesson_type == 'grammar')
            new_content = lesson.content
            # Restore the live value without recording a change on this row.
            set_committed_value(lesson, 'content', original)
            new_document = {'title': entry['title'], 'description': _lesson_description(entry),
                            'content': new_content}
            raw: list[tuple] = []
            lesson_problems: list[str] = []
            _diff(old_document, new_document, (), raw, lesson_problems)
            if not raw and not lesson_problems:
                continue
            probe = Lessons(type=lesson_type, title=new_document['title'],
                            description=new_document['description'], content=new_content)
            set_source_bindings(probe, keyed)
            lesson_problems.extend(_key_problems(old_bindings, probe.content_keys))
            if old_bindings:
                lesson_problems.extend(_live_choice_problems(lesson_type, old_content, old_bindings))
                first_line = _first_line_problems(
                    raw, {tuple(row['path']) for row in probe.content_keys['fields']},
                    {tuple(row['path']) for row in old_bindings['fields']},
                    reference_paths(old_bindings))
                lesson_problems.extend(first_line or _grading_problems(
                    lesson_type, lesson.id, raw, old_document, new_document, old_bindings, probe.content_keys))
            if old_bindings and lesson.source_revision and not probe.source_revision:
                lesson_problems.append('ключи переводов не сходятся с исходником, '
                                       'урок потерял бы переводы')
            if raw and not keeps_applied_course_decisions(lesson, new_content):
                lesson_problems.append('правка затрагивает задание с применённым решением спора об ответе')
            if lesson_problems:
                problems.extend(f'Урок №{lesson_number} ({lesson.title}): {problem}' for problem in lesson_problems)
                continue
            staged.append((lesson, new_document, probe.content_keys))
            plans.append(LessonChange(
                lesson.id, lesson_number, lesson.title, lesson_type,
                [FieldChange(_label(path), _show(old), _show(new)) for path, old, new in sorted(raw, key=str)],
                probe.source_revision != lesson.source_revision,
                audio_texts=_audio_texts(lesson, old_content, new_content),
            ))
        if problems:
            raise PublishedUpdateError('\n'.join([f'{code}: правка меняет то, от чего зависят ответы '
                                                  'и прогресс учеников. Оформите её новой версией модуля.',
                                                  *problems]))

        before_projection = {lesson.id: _projections(lesson) for lesson, _document, _bindings in staged}
        now = datetime.now(UTC)
        for lesson, document, bindings in staged:
            lesson.title = document['title']
            lesson.description = document['description']
            lesson.content = document['content']
            lesson.content_keys = bindings
            lesson.source_revision = source_revision(lesson)
            lesson.updated_at = now
        broken = [
            f'Урок №{lesson.number} ({lesson.title}): урок перестанет открываться: {where} ({error})'
            for lesson, _document, _bindings in staged
            for where, error in _projections(lesson).items()
            if error is not None and before_projection[lesson.id].get(where) is None
        ]
        if broken:
            raise PublishedUpdateError('\n'.join([f'{code}: исправленный урок не собирается для учеников.',
                                                  *broken]))
        audio_texts = _slot_texts(module.raw_content, data)
        if module_changes or staged:
            module.title = title
            module.description = source.get('description', '')
            module.raw_content = data
        audio_blocker = None
        try:
            check_published_audio_change(module, previous_blockers)
        except ValueError as error:
            audio_blocker = str(error)

        revised = [plan for plan in plans if plan.new_revision]
        if revised:
            for item in LessonLocalization.query.filter(
                LessonLocalization.lesson_id.in_([plan.lesson_id for plan in revised]),
            ).order_by(LessonLocalization.locale):
                next(plan for plan in revised if plan.lesson_id == item.lesson_id).outdated[item.locale] = item.status

    digest = sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return ModuleUpdatePlan(code, module.id, title, digest, module_changes, plans, audio_texts, audio_blocker)


def plan_fingerprint(plans: list[ModuleUpdatePlan]) -> str:
    return sha256(json.dumps([asdict(plan) for plan in plans], sort_keys=True,
                             ensure_ascii=False).encode()).hexdigest()
