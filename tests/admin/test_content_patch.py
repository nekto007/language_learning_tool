"""In-place editorial patches and their real confirmation flow."""
# ruff: noqa: RUF001 -- Russian UI assertions.
import io
import json
from pathlib import Path
from typing import Any

import pytest
from flask.testing import FlaskClient
from sqlalchemy.orm import scoped_session

from app.admin.audit import AdminAuditLog
from app.admin.routes import content_packages
from app.admin.services import content_patch
from app.admin.services.grammar_exercise_editor import editor_revision
from app.admin.services.grammar_exercise_import import ImportedExercise, JSON_SOURCE, plan_replacement
from app.admin.services.content_package_rows import ROW_PACKAGE, plan_row_package
from app.auth.models import User
from app.curriculum.answer_disputes import AnswerDispute, _course_rejection, keeps_applied_course_decisions
from app.curriculum.models import LessonProgress, Lessons, Module
from app.grammar_lab.models import GrammarAttempt, GrammarExercise, GrammarTopic, UserGrammarExercise
from tests.admin.test_content_package_routes import INDEX, _page

@pytest.fixture
def staged_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    from app.admin.utils import import_helpers

    monkeypatch.setattr(import_helpers, 'IMPORT_TEMP_DIR', str(tmp_path))
    return tmp_path

APPLY_PATCH = f'{INDEX}/apply-patch'
EXPORT_COMPATIBLE = f'{INDEX}/export/compatible'


@pytest.fixture
def exercise(db_session: scoped_session) -> GrammarExercise:
    topic = GrammarTopic(slug='fixture-a1-patch', title='Past tense', title_ru='Прошедшее время', level='A1',
                         content={'rule': 'Lab', 'summary': 'Unrelated'})
    db_session.add(topic)
    db_session.flush()
    row = GrammarExercise(topic_id=topic.id, exercise_type='fill_blank',
                          content={'question': 'She ___ here yesterday.', 'correct_answer': 'worked',
                                   'explanation': 'Old', 'source': 'json_import'},
                          order=4, difficulty=2)
    db_session.add(row)
    db_session.commit()
    return row


def _upload(client: FlaskClient, ops: list) -> Any:
    return _page(client, client.post(INDEX, data={
        'file': (io.BytesIO(json.dumps(content_patch.document(ops)).encode()), 'updates.json'),
    }))


def _token(page: Any) -> str:
    return page.select_one('input[name=preview_token]')['value']


def _patch(row: GrammarExercise) -> dict:
    item = content_patch.export_exercises([row])['operations'][0]
    item['set'] = {'explanation': 'Use Past Simple.'}
    return item


def test_conflict_download_and_idempotent_apply(
    admin_client: FlaskClient, admin_user: User, exercise: GrammarExercise, db_session: scoped_session,
    staged_files: Path,
) -> None:
    history = UserGrammarExercise(user_id=admin_user.id, exercise_id=exercise.id)
    attempt = GrammarAttempt(user_id=admin_user.id, exercise_id=exercise.id, is_correct=True,
                             user_answer='worked', submission_receipt={'private': 'fixture'})
    db_session.add_all([history, attempt])
    db_session.commit()
    valid = _patch(exercise)
    absent = {**valid, 'exercise_id': 2_147_483_647}
    page = _upload(admin_client, [valid, absent])
    assert 'Не найдено' in page.get_text()
    assert page.select_one('input[name=preview_token]') is None
    assert exercise.content['explanation'] == 'Old'
    assert next(staged_files.iterdir()).stat().st_mode & 0o777 == 0o600
    download = admin_client.get(EXPORT_COMPATIBLE)
    assert download.headers['Cache-Control'] == 'private, no-store'
    assert download.json == content_patch.document([valid])

    page = _upload(admin_client, download.json['operations'])
    token = _token(page)
    result = _page(admin_client, admin_client.post(APPLY_PATCH, data={'preview_token': token}))
    assert 'Изменено: 1' in result.get_text()
    db_session.refresh(exercise)
    assert exercise.content['explanation'] == 'Use Past Simple.'
    assert history.exercise_id == attempt.exercise_id == exercise.id
    assert attempt.submission_receipt == {'private': 'fixture'}
    assert AdminAuditLog.query.filter_by(action='content_patch.apply', admin_id=admin_user.id).count() == 1

    page = _upload(admin_client, [valid])
    assert 'Без изменений' in page.get_text()
    _page(admin_client, admin_client.post(APPLY_PATCH, data={'preview_token': _token(page)}))
    assert AdminAuditLog.query.filter_by(action='content_patch.apply', admin_id=admin_user.id).count() == 1


def test_stale_after_preview_aborts_whole_package(
    admin_client: FlaskClient, exercise: GrammarExercise, db_session: scoped_session, test_module: Module,
    staged_files: Path,
) -> None:
    lesson = Lessons(module_id=test_module.id, number=1, title='Vocabulary', type='vocabulary',
                     content={'vocabulary': [{'english': 'museum', 'example': 'Old.'},
                                             {'english': 'library', 'example': 'Old line.'}]})
    db_session.add(lesson)
    db_session.commit()
    vocab = {'op': 'vocabulary_example.patch', 'lesson_id': lesson.id, 'english': 'museum',
             'before': {'example': {'value': 'Old.'}}, 'set': {'example': 'We went to the museum.'}}
    second = {**vocab, 'english': 'library', 'before': {'example': {'value': 'Old line.'}}}
    patch = _patch(exercise)
    page = _upload(admin_client, [patch, vocab, second])
    exercise.content = {**exercise.content, 'hint': 'Changed elsewhere'}
    db_session.commit()
    result = _page(admin_client, admin_client.post(APPLY_PATCH, data={'preview_token': _token(page)}))
    assert 'Конфликт' in result.get_text()
    assert lesson.content['vocabulary'][0]['example'] == 'Old.'
    subset = admin_client.get(EXPORT_COMPATIBLE).json['operations']
    assert subset == [vocab, second]
    page = _upload(admin_client, subset)
    _page(admin_client, admin_client.post(APPLY_PATCH, data={'preview_token': _token(page)}))
    db_session.refresh(lesson)
    assert [card['example'] for card in lesson.content['vocabulary']] == [
        'We went to the museum.', 'We went to the museum.',
    ]


def test_replace_with_retirement_is_idempotent(
    admin_client: FlaskClient, exercise: GrammarExercise, db_session: scoped_session, staged_files: Path,
) -> None:
    authored = exercise.content.copy()
    op = {'op': 'grammar_exercise.replace', 'exercise_id': exercise.id,
          'before': {'sha256': editor_revision(exercise)},
          'new': {'exercise_type': 'reorder', 'content': {'words': ['We', 'worked', 'yesterday', '.'],
                  'correct_answer': 'We worked yesterday.'}, 'difficulty': 3}}
    for expected in ('Изменится', 'Без изменений'):
        page = _upload(admin_client, [op])
        assert expected in page.get_text()
        _page(admin_client, admin_client.post(APPLY_PATCH, data={'preview_token': _token(page)}))
    db_session.refresh(exercise)
    assert exercise.content['guided_retired'] is True
    new = GrammarExercise.query.filter(GrammarExercise.topic_id == exercise.topic_id,
                                       GrammarExercise.id != exercise.id).one()
    assert new.order == 4 and new.content['source'] == 'json_import' and new.exercise_type == 'reorder'
    with pytest.raises(ValueError, match='ранее снятое упражнение'):
        plan_replacement(exercise.topic, JSON_SOURCE, [
            ImportedExercise(exercise.exercise_type, authored, exercise.order, exercise.difficulty),
        ])


def test_mirrors_validate_and_roll_back_on_failed_audit(
    admin_client: FlaskClient, exercise: GrammarExercise, db_session: scoped_session, test_module: Module,
    staged_files: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    topic = exercise.topic
    lesson = Lessons(module_id=test_module.id, number=2, title='Grammar', type='grammar',
                     grammar_topic_id=topic.id, content={'rule': 'Course', 'description': 'Keep'})
    db_session.add(lesson)
    db_session.commit()
    assert admin_client.get(f'{INDEX}/theory/{topic.id}').status_code == 200
    before = {'lesson_sha256': content_patch.theory_revision(lesson), 'topic_sha256': content_patch.theory_revision(topic)}
    op = {'op': 'grammar_theory.patch', 'lesson_id': lesson.id, 'topic_id': topic.id, 'before': before,
          'set': {'lesson': {'rule': 'Shared'}, 'topic': {'sections': [{'table': [['Invisible']]}]}}}
    page = _upload(admin_client, [op])
    assert 'Ошибка структуры' in page.get_text()
    assert page.select_one('input[name=preview_token]') is None
    op['set']['topic'] = {'rule': 'Shared'}
    page = _upload(admin_client, [op])

    def fail_audit(*args: Any, **kwargs: Any) -> None:
        db_session.flush()
        raise RuntimeError('audit unavailable')

    with monkeypatch.context() as m:
        m.setattr(content_packages, 'log_admin_action', fail_audit)
        _page(admin_client, admin_client.post(APPLY_PATCH, data={'preview_token': _token(page)}))
    db_session.refresh(lesson)
    db_session.refresh(topic)
    assert lesson.content['rule'] == 'Course' and topic.content['rule'] == 'Lab'
    page = _upload(admin_client, [op])
    _page(admin_client, admin_client.post(APPLY_PATCH, data={'preview_token': _token(page)}))
    assert lesson.content == {'rule': 'Shared', 'description': 'Keep'}
    assert topic.content == {'rule': 'Shared', 'summary': 'Unrelated'}

    exported = admin_client.get(f'{INDEX}/theory/{topic.id}?download=1').json
    assert exported['operations'][0]['before']['lesson_values']['description'] == {'value': 'Keep'}
    assert exported['operations'][0]['set'] == {'lesson': {}, 'topic': {}}
    response = admin_client.post(INDEX, data={
        'action': 'theory', 'topic_id': str(topic.id), 'source': 'topic', 'fields': ['summary'],
        'lesson_sha256': content_patch.theory_revision(lesson), 'topic_sha256': content_patch.theory_revision(topic),
    })
    page = _page(admin_client, response)
    assert 'Изменится' in page.get_text()
    assert 'summary' not in lesson.content
    _page(admin_client, admin_client.post(APPLY_PATCH, data={'preview_token': _token(page)}))
    assert lesson.content['summary'] == topic.content['summary']


def test_q5_applied_alias_remains_at_its_original_address(
    admin_user: User, db_session: scoped_session, test_module: Module,
) -> None:
    from copy import deepcopy
    from app.api.native_lessons import project_questions

    q5 = {'type': 'translation', 'question': 'Его настроение улучшилось после начала психотерапии.',
          'correct': 'His mood improved after he started therapy.'}
    rows = [{'type': 'translation', 'question': f'Переведите фразу {i}.',
             'correct': f'Translate sentence {i}.'} for i in range(4)] + [q5]
    lesson = Lessons(module_id=test_module.id, number=12, title='B2 QA', type='translation_quiz',
                     content={'external_key': 'qa:course-q5', 'exercises': rows})
    db_session.add(lesson)
    db_session.flush()
    answer = 'His mood has improved since he started seeing a psychotherapist'
    question = next(row for row in project_questions(lesson) if row['id'] == '4')
    claims = _course_rejection(lesson, question, answer)
    patch = {'alternative_answers': [answer]}
    dispute = AnswerDispute(**claims, status='applied', review={
        'label': 'valid_variant', 'patch': patch, 'decided_by_user_id': admin_user.id,
    })
    progress = LessonProgress(user_id=admin_user.id, lesson_id=lesson.id, status='completed', score=87)
    db_session.add_all([dispute, progress])
    lesson.content = {**lesson.content, 'exercises': [*rows[:4], {**q5, **patch}]}
    db_session.flush()
    candidate = deepcopy(lesson.content)
    candidate['exercises'][3]['explanation'] = 'Nearby edit'
    entry = {'name': 'q5-neighbor.json', 'data': {
        'kind': ROW_PACKAGE, 'external_key': lesson.content['external_key'],
        'level': test_module.level.code, 'module_number': test_module.number, 'lesson_type': lesson.type,
        'changes': [{'path': ['exercises', 3], 'before': rows[3], 'after': candidate['exercises'][3]}],
    }}
    _, changes = plan_row_package([entry], lock=True)
    assert changes == [(lesson, candidate)]
    lesson.content = changes[0][1]
    db_session.flush()
    assert progress.score == 87 and dispute.status == 'applied'
    assert lesson.content['exercises'][4]['alternative_answers'] == [answer]
    assert keeps_applied_course_decisions(lesson, candidate)
    displaced = deepcopy(candidate)
    displaced['exercises'][4]['alternative_answers'] = []
    assert not keeps_applied_course_decisions(lesson, displaced)


def test_download_excludes_one_conflict_from_400_operations(
    admin_client: FlaskClient, exercise: GrammarExercise, db_session: scoped_session,
    test_module: Module, staged_files: Path,
) -> None:
    lesson = Lessons(module_id=test_module.id, number=6, title='Vocabulary', type='vocabulary',
                     content={'vocabulary': [{'english': f'card {index}', 'example': 'Old'}
                                             for index in range(400)]})
    db_session.add(lesson)
    db_session.commit()
    entries = [
        {'op': 'vocabulary_example.patch', 'lesson_id': lesson.id, 'english': f'card {index}',
         'before': {'example': {'value': 'Stale' if index == 212 else 'Old'}}, 'set': {'example': 'New'}}
        for index in range(400)
    ]
    page = _upload(admin_client, entries)
    assert 'Требуют проверки 1' in page.get_text()
    assert page.select_one(f'a[href="{EXPORT_COMPATIBLE}"]')
    assert admin_client.get(EXPORT_COMPATIBLE).json['operations'] == entries[:212] + entries[213:]
    assert lesson.content['vocabulary'][0]['example'] == 'Old'


def test_confirmation_rejects_bad_token_and_rechecks_moderator_role(
    admin_client: FlaskClient, admin_user: User, exercise: GrammarExercise,
    db_session: scoped_session, staged_files: Path,
) -> None:
    page = _upload(admin_client, [_patch(exercise)])
    assert admin_client.post(APPLY_PATCH, data={'preview_token': 'bad'}).status_code == 400
    admin_user.is_admin = False
    admin_user.is_moderator = True
    db_session.commit()
    assert admin_client.post(APPLY_PATCH, data={'preview_token': _token(page)}).status_code == 403
    assert exercise.content['explanation'] == 'Old'


def test_csrf_required_for_json_apply(
    admin_client: FlaskClient, exercise: GrammarExercise, staged_files: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from flask import current_app

    page = _upload(admin_client, [_patch(exercise)])
    monkeypatch.setitem(current_app.config, 'WTF_CSRF_ENABLED', True)
    denied = admin_client.post(APPLY_PATCH, data={'preview_token': _token(page)})
    assert denied.status_code == 302
    assert exercise.content['explanation'] == 'Old'
    csrf_token = page.select_one(f'form[action="{APPLY_PATCH}"] input[name="csrf_token"]')['value']
    result = admin_client.post(APPLY_PATCH, data={'preview_token': _token(page), 'csrf_token': csrf_token})
    assert 'Изменено: 1' in _page(admin_client, result).get_text()


def test_replacement_without_visible_prompt_is_rejected(
    admin_client: FlaskClient, exercise: GrammarExercise, db_session: scoped_session, staged_files: Path,
) -> None:
    """practice.js drops a transformation with no prompt, so the patch must not create one."""
    op = {'op': 'grammar_exercise.replace', 'exercise_id': exercise.id,
          'before': {'sha256': editor_revision(exercise)},
          'new': {'exercise_type': 'transformation', 'content': {'correct_answer': 'She worked yesterday.'},
                  'difficulty': 2}}
    page = _upload(admin_client, [op])
    assert 'не покажется в практике' in page.get_text()
    assert page.select_one('input[name=preview_token]') is None
    assert GrammarExercise.query.filter_by(topic_id=exercise.topic_id).count() == 1

    op['new']['content']['original'] = 'She works here. (yesterday)'
    assert 'Изменится' in _upload(admin_client, [op]).get_text()


@pytest.mark.parametrize(('kind', 'content', 'expected'), [
    ('transformation', {'correct_answer': 'x'}, False),
    ('transformation', {'question': '', 'original': 'He goes.'}, True),
    ('translation', {'sentence': '  '}, False),
    ('fill_blank', {'question': 'She ___ here.'}, True),
    ('fill_blank', {'question': 'She _ here.'}, False),
    ('error_correction', {'question': 'He go home.'}, True),
    ('reorder', {'words': []}, False),
    ('multiple_choice', {'options': ['a', 'b']}, True),
])
def test_practice_renderable_matches_the_practice_page(kind: str, content: dict, expected: bool) -> None:
    assert content_patch.practice_renderable(kind, content) is expected


@pytest.mark.parametrize(('summary', 'error'), [
    ({'rules': 1}, 'summary.rules'),
    ({'rules': ['ok', 2]}, 'summary.rules'),
    ({'table': [{'audio': 'x.mp3'}]}, 'видимых ячеек'),
    ('Just text', 'строка не отображается'),
    ({'title': 'Итог'}, 'нечего показать'),
    ({'rows': []}, 'неизвестные ключи'),
])
def test_theory_summary_rejects_shapes_the_topic_page_cannot_render(summary: object, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        content_patch._theory_summary(summary)


@pytest.mark.parametrize('summary', [
    {},
    {'title': 'Итог', 'rules': ['Use did for questions.']},
    {'affirmative': 'I worked.', 'negative': "I didn't work."},
    [{'form': 'worked', 'example': 'I worked.'}],
    {'table': [{'pronoun': 'I', 'form': 'worked'}]},
])
def test_theory_summary_accepts_rendered_shapes(summary: object) -> None:
    content_patch._theory_summary(summary)


def test_topic_summary_patch_that_would_break_the_page_is_rejected(db_session: scoped_session, test_module: Module) -> None:
    from app.grammar_lab.content_catalog import content_digest

    topic = GrammarTopic(slug='fixture-summary-patch', title='Past', title_ru='Прошедшее', level='A1',
                         content={'rule': 'R'})
    db_session.add(topic)
    db_session.flush()
    lesson = Lessons(module_id=test_module.id, number=90, title='Grammar', type='grammar',
                     content={'rule': 'R'}, grammar_topic_id=topic.id)
    db_session.add(lesson)
    db_session.flush()

    def op(summary: object) -> dict:
        return {'op': 'grammar_theory.patch', 'lesson_id': lesson.id, 'topic_id': topic.id,
                'before': {'lesson_sha256': content_digest([lesson.id, lesson.content]),
                           'topic_sha256': content_digest([topic.id, topic.content]),
                           'topic_values': {'summary': {'missing': True}}},
                'set': {'topic': {'summary': summary}}}

    broken = content_patch.plan([op({'rules': 1})])[0]
    assert broken.status not in ('change', 'noop') and 'summary.rules' in str(broken.details)
    assert content_patch.plan([op({'rules': ['Use did.']})])[0].status == 'change'
