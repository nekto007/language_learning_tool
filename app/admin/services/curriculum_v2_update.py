"""Correct the text of a published v2 module in place from its authored JSON.

The update keeps lesson ids, learner progress, attempts and SRS untouched.
Anything learner data or grading depends on must stay the same: the lesson
list and types, the JSON skeleton, every content key, option identities and
the correct option, and answer-bearing fields. Text around them (Russian
explanations, instructions, English stimuli, option wording) may change.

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
from app.curriculum.localizations import set_source_bindings, source_revision
from app.curriculum.models import CEFRLevel, LessonLocalization, Lessons, Module
from app.curriculum.prerequisites import normalize_prerequisites
from app.utils.db import db

# Fields a grader compares a learner's answer with, or that identify a word for
# SRS. Changing them is a new answer, not a text fix.
# Grader and completion-policy inputs, whatever their language or localization
# class: answers and accepted variants, tiles, pairs, the word of a card, and the
# writing policy inputs (template patterns, target phrases). Collected from
# grading.py, the native grade() and rows_for(), final_exam, blank_answers and
# WritingPolicy. The writing checklist and construction labels are not inputs:
# completion ignores them.
GRADED_FIELDS = frozenset({
    *ANSWER_MIRRORS, 'acceptable_answers', 'alternatives', 'alternative_answers', 'full_correct',
    'exact_answer', 'correct_order', 'left_options', 'tokens', 'words', 'word', 'pairs', 'left', 'right',
    'target_words', 'english', 'options', 'blanks', 'items_order', 'order', 'answer_key', 'template',
    'target_phrases', 'variants',
})
# Lists whose members are themselves graded values (tiles, pairs, accepted variants).
GRADED_LISTS = frozenset({
    'tokens', 'words', 'pairs', 'options', 'acceptable_answers', 'alternatives', 'alternative_answers',
    'answers', 'blanks', 'target_words', 'target_phrases', 'variants', 'left_options', 'correct_order',
})
# Fields graders dispatch on (question kind, input and checking mode, scoring).
# Collected from process_quiz_submission / grading.py, the native grade() and
# rows_for(), final_exam.eligible_row and the writing policy.
GRADING_SWITCHES = frozenset({
    'type', 'input', 'input_mode', 'mode', 'kind', 'question_type', 'answer_type', 'exercise_type',
    'prompt_role', 'order_terminal', 'exact_answer', 'correct_order', 'guided_key', 'target_construction',
    'constraints', 'required_words', 'writing_mode', 'direction', 'multiple', 'multi_select',
    'case_sensitive', 'scoring', 'partial_credit', 'weight', 'points', 'passing_score', 'min_words',
    'min_sentences', 'assessment', 'left_options', 'lesson_type',
})
# Display text of a choice question; the answer itself is the option key.
CHOICE_DISPLAY = frozenset({
    'question', 'question_ru', 'text', 'prompt', 'prompt_after', 'sentence', 'context', 'dialogue',
    'explanation', 'instruction', 'hint', 'title', 'label', 'feedback', 'statement', 'translation',
    'audio_translation', 'recording_translation',
})
# English roles of a writing task that no grader reads.
WRITING_TEXT = frozenset({'prompt', 'example_response', 'model_response', 'sample', 'sample_after_attempt',
                          'example'})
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


def _dictation_gaps(document: dict) -> bool:
    gaps = document['content'].get('gaps') if isinstance(document.get('content'), dict) else None
    return isinstance(gaps, list) and any(isinstance(gap, dict) and str(gap.get('answer') or '').strip()
                                          for gap in gaps)


def _change_problems(lesson_type: str, bindings: dict, changes: list[tuple],
                     old_document: dict, new_document: dict, old_bindings: dict) -> list[str]:
    """Allow only text that no grader compares an answer with.

    A whitelist, not a blacklist: Russian learner-facing text (translated
    fields), the text of a choice question graded by its option key, and a few
    English roles that no grader reads. Any other English (shared) text may be
    an answer source and needs a new module version.
    """
    choice_rows = {('content', *binding['path']) for binding in bindings['choices']}
    localizable = {tuple(row['path']) for row in bindings['fields']}
    was_localizable = {tuple(row['path']) for row in old_bindings['fields']}
    prefixes = {tuple(row['path']): row['prefix'] for row in old_bindings['fields'] if row.get('prefix')}
    new_prefixes = {tuple(row['path']): row['prefix'] for row in bindings['fields'] if row.get('prefix')}
    problems = []
    for path, old, new in changes:
        names = [part for part in path if isinstance(part, str)]
        leaf = names[-1]
        if leaf in GRADING_SWITCHES and path[:1] == ('content',):
            # The grader dispatches on these: a different value is a different exercise.
            problems.append(f'{_label(path)}: изменён тип или режим проверки задания '
                            f'({_show(old)} → {_show(new)})')
            continue
        if old is MISSING or new is MISSING:
            # Only Russian learner-facing text may appear or disappear: the
            # skeleton graders and stored answers rely on stays the same.
            graded = leaf in GRADED_FIELDS or any(name in GRADED_LISTS for name in names[1:-1])
            if graded or path not in (was_localizable if new is MISSING else localizable):
                problems.append(f"{_label(path)}: поле {'удалено' if new is MISSING else 'добавлено'}")
            continue
        if not isinstance(old, str) or not isinstance(new, str):
            problems.append(f'{_label(path)}: изменено значение {_show(old)} → {_show(new)}')
            continue
        graded = leaf in GRADED_FIELDS or any(name in GRADED_LISTS for name in names[1:-1])
        if path[:-1] in choice_rows and (leaf in CHOICE_DISPLAY or leaf in ANSWER_MIRRORS):
            # A choice question is graded by its option key, checked against the
            # live row: its display text and the legacy mirror of that option are text.
            continue
        if len(path) >= 2 and path[:-2] in choice_rows and path[-2] == 'options':
            # Wording of an option keyed by content_key.
            continue
        if graded:
            # Checked before any localization allowance: a Russian grader input
            # is still a grader input.
            problems.append(f'{_label(path)}: изменён ответ или текст, который участвует в проверке')
            continue
        if path[:1] in {('title',), ('description',)}:
            continue
        if path in prefixes and prefixes[path] != new_prefixes.get(path):
            # A bilingual field: only its translated suffix is text, the shared
            # English part before it is material.
            pass
        elif lesson_type == 'translation' and leaf == 'russian':
            # Accepted English variants are derived from the Russian reference.
            pass
        elif (lesson_type == 'translation_quiz' and leaf in {'russian', 'question', 'prompt'}
              and isinstance(row := _at(new_document, path[:-1]), dict) and row.get('type') == 'translation'):
            # Reviewed teacher variants are looked up by the Russian prompt.
            pass
        elif path in localizable:
            continue
        elif lesson_type == 'writing_prompt' and leaf in WRITING_TEXT:
            # Writing is self-checked against a checklist; no grader reads these.
            continue
        elif (lesson_type == 'dictation' and path == ('content', 'transcript')
              and _dictation_gaps(old_document) and _dictation_gaps(new_document)):
            # Gap dictations grade the authored gaps; the transcript is display only.
            continue
        problems.append(f'{_label(path)}: изменён ответ или текст, который может участвовать в проверке')
    return problems


def _final_test_positions(lesson_id: int, content: Any) -> list[int] | None:
    """Positions of the final-test questions a learner gets; text decides which cloze items are kept."""
    from types import SimpleNamespace

    from app.curriculum.final_exam import source_questions

    if not isinstance(content, dict):
        return None
    sections = content.get('test_sections') or content.get('sections')
    rows = ([item for section in sections for item in (section.get('exercises') or section.get('questions') or [])]
            if sections else list(content.get('questions') or content.get('exercises') or []))
    kept = {id(row) for row, _ in source_questions(SimpleNamespace(id=lesson_id), content)}
    return [index for index, row in enumerate(rows) if id(row) in kept]


def _audio_texts(lesson: Lessons, old: dict, new: dict) -> list[FieldChange]:
    before = {place.key: place.text for place in audio_places(lesson.number, lesson.type, old)}
    after = {place.key: place.text for place in audio_places(lesson.number, lesson.type, new)}
    return [
        FieldChange(f'Урок №{lesson.number}, {key[1]}.{key[2]}', before.get(key, ''), after.get(key, ''))
        for key in sorted(before.keys() | after.keys(), key=str) if before.get(key) != after.get(key)
    ]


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
                lesson_problems.extend(_change_problems(lesson_type, probe.content_keys, raw,
                                                        old_document, new_document, old_bindings))
            if old_bindings and lesson.source_revision and not probe.source_revision:
                lesson_problems.append('ключи переводов не сходятся с исходником, '
                                       'урок потерял бы переводы')
            if lesson_type == 'final_test' and (
                    _final_test_positions(lesson.id, old_content) != _final_test_positions(lesson.id, new_content)):
                # A free-input cloze without a visible gap is hidden from learners,
                # which renumbers the graded questions and their saved answers.
                lesson_problems.append('правка меняет состав вопросов итогового теста, которые видит ученик: '
                                       'вопрос с пропуском без видимого текста с «___» скрывается')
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

        now = datetime.now(UTC)
        for lesson, document, bindings in staged:
            lesson.title = document['title']
            lesson.description = document['description']
            lesson.content = document['content']
            lesson.content_keys = bindings
            lesson.source_revision = source_revision(lesson)
            lesson.updated_at = now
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
