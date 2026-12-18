"""Exercise the private answer-review inbox through the actual editor forms."""
from __future__ import annotations

from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from bs4 import BeautifulSoup
from flask import Flask, g
from flask.testing import FlaskClient
from sqlalchemy import event
from sqlalchemy.orm import scoped_session
from werkzeug.test import TestResponse

from app.admin.audit import AdminAuditLog
from app.admin.routes import answer_disputes as routes
from app.api.native_lessons import project_questions
from app.auth.models import User
from app.curriculum.answer_disputes import (
    AnswerDispute, AnswerDisputeReport, record_lab_rejected_answer, record_rejected_answer,
)
from app.curriculum.models import Lessons, Module
from app.grammar_lab.answer_review import effective_content
from app.grammar_lab.models import GrammarExercise, GrammarTopic
from app.notifications.models import Notification
from app.utils.db import db

INDEX = '/admin/answer-disputes'


def _page(resp: TestResponse) -> BeautifulSoup:
    assert resp.status_code == 200
    assert resp.headers['Cache-Control'] == 'private, no-store'
    return BeautifulSoup(resp.data, 'html.parser')


def _field(page: BeautifulSoup, name: str) -> str:
    field = page.select_one(f'input[name="{name}"]')
    assert field is not None
    return str(field['value'])


def _login(client: FlaskClient, user: User) -> None:
    g.pop('_login_user', None)
    with client.session_transaction() as session:
        session['_user_id'] = user.get_id()
        session['_fresh'] = True
        session['user_id'] = user.id


@pytest.fixture
def lab_case(db_session: scoped_session, test_user: User) -> tuple[AnswerDispute, GrammarExercise]:
    topic = GrammarTopic(slug='editor-' + uuid4().hex, title='Shades', title_ru='Цвета одежды', level='A1')
    db_session.add(topic)
    db_session.flush()
    ex = GrammarExercise(topic_id=topic.id, exercise_type='translation',
                         content={'sentence': 'Красивые туфли', 'correct_answer': 'Nice shoes',
                                  'instruction': 'Translate the phrase.'})
    db_session.add(ex)
    db_session.flush()
    record_lab_rejected_answer(db_session, ex, 'Pretty shoes', 'pretty shoes', user_id=test_user.id)
    db_session.commit()
    return AnswerDispute.query.filter_by(grammar_exercise_id=ex.id).one(), ex


def test_search_filter_page_and_constant_queries(
    admin_client: FlaskClient, test_module: Module, db_session: scoped_session,
    lab_case: tuple[AnswerDispute, GrammarExercise], monkeypatch: pytest.MonkeyPatch,
) -> None:
    case, _ = lab_case
    lesson = Lessons(module_id=test_module.id, number=87, title='A special lesson', type='quiz', content={})
    db_session.add(lesson)
    db_session.flush()
    course_cases = []
    for i, status in enumerate(['pending', 'manual', 'revise', 'applied']):
        c = AnswerDispute(lesson_id=lesson.id, question_id=str(i), status=status, grader_version=1,
                          normalized_answer_hash=str(i), question_revision='v',
                          evidence={'row': {}, 'question': {'prompt': 'Question ' + str(i)}, 'answer': str(i)})
        db_session.add(c)
        course_cases.append(c)
    db_session.commit()
    ids = [c.id for c in course_cases]
    assert _page(admin_client.get(INDEX + '?q=одежды')).select_one('.disputes-open')['href'].endswith('/' + str(case.id))
    for params, expected in [
        ('?source=course&q=special&sort=oldest', ids[:2]),
        ('?q=Pretty+shoes', [case.id]),
        ('?q=%23' + str(case.id) + '&source=lab', [case.id]),
        ('?queue=revise&source=course', [ids[2]]), ('?queue=history&source=course', [ids[3]]),
        ('?q=%25', []),
    ]:
        rows = _page(admin_client.get(INDEX + params)).select('.disputes-open')
        assert [int(link['href'].split('/')[-1]) for link in rows] == expected
    monkeypatch.setattr(routes, '_PER_PAGE', 2)
    sql = []

    def record(_connection: object, _cursor: object, statement: str, *_args: object) -> None:
        if statement.lstrip().lower().startswith('select') and 'answer_dispute' in statement.lower():
            sql.append(statement)

    event.listen(db.engine, 'before_cursor_execute', record)
    try:
        page = _page(admin_client.get(INDEX + '?queue=all&source=course&sort=oldest&page=2'))
    finally:
        event.remove(db.engine, 'before_cursor_execute', record)
    assert [int(a['href'].split('/')[-1]) for a in page.select('.disputes-open')] == ids[2:]
    assert len(sql) == 3


def test_real_preview_apply_and_open_next(
    admin_client: FlaskClient, lab_case: tuple[AnswerDispute, GrammarExercise],
    test_user: User, db_session: scoped_session,
) -> None:
    case, ex = lab_case
    path = f'{INDEX}/{case.id}'
    record_lab_rejected_answer(db_session, ex, 'Lovely shoes', 'lovely shoes')
    db_session.commit()
    other = AnswerDispute.query.filter(AnswerDispute.id != case.id, AnswerDispute.grammar_exercise_id == ex.id).one()
    page = _page(admin_client.get(path))
    assert test_user.username in page.get_text()
    assert page.select_one(f'a[href="/admin/users/{test_user.id}"]')
    assert page.select_one(f'a[href="/admin/grammar-lab/exercises/{ex.id}/edit"]')
    assert 'Красивые туфли' in page.get_text() and 'Nice shoes' in page.get_text()
    form = {'version': _field(page, 'version'), 'action': 'add', 'answer': 'Pretty shoes'}
    preview = _page(admin_client.post(path + '/preview', data=form))
    assert 'Pretty shoes' in preview.get_text() and 'Nice shoes' in preview.get_text()
    assert 'alternatives' not in effective_content(ex)
    token = _field(preview, 'preview_token')

    assert admin_client.post(path + '/decide', data=form).status_code == 409
    assert admin_client.post(f'{INDEX}/{other.id}/decide', data={'preview_token': token}).status_code == 409
    # Additional untrusted form fields never replace the reviewed content.
    applied = admin_client.post(path + '/decide', data={'preview_token': token, 'answer': 'Other',
                                                        'action': 'replace', 'next': '1'})
    assert applied.status_code == 303 and urlsplit(applied.location).path == f'{INDEX}/{other.id}'
    assert case.status == 'applied'
    assert effective_content(ex)['alternatives'] == ['Pretty shoes']
    assert Notification.query.filter_by(user_id=test_user.id, type='answer_review').one().popup_pending
    assert admin_client.post(path + '/decide', data={'preview_token': token}).status_code == 409
    assert AdminAuditLog.query.filter_by(action='answer_dispute.add', target_type='answer_dispute',
                                         target_id=case.id).count() == 1
    assert not _page(admin_client.get(path)).select_one('input[name=version]')


def test_guest_and_learner_cannot_read_or_decide(
    client: FlaskClient, test_user: User, lab_case: tuple[AnswerDispute, GrammarExercise],
) -> None:
    path = f'{INDEX}/{lab_case[0].id}'
    for signed_in in (False, True):
        if signed_in:
            _login(client, test_user)
        for response in (client.get(INDEX), client.get(path), client.post(path + '/preview'), client.post(path + '/decide')):
            assert response.status_code in (302, 403)
            assert 'Pretty shoes' not in response.text


@pytest.mark.parametrize('is_admin', [True, False], ids=['admin', 'editor'])
def test_stale_source_links_only_to_permitted_material_and_makes_no_writes(
    client: FlaskClient, admin_user: User, test_user: User, test_module: Module,
    db_session: scoped_session, is_admin: bool,
) -> None:
    prompt = {'type': 'translation', 'question': 'Красивые туфли.', 'correct': 'Nice shoes.'}
    lesson = Lessons(module_id=test_module.id, number=87, title='Synthetic translation', type='translation_quiz',
                     content={'exercises': [prompt]})
    db_session.add(lesson)
    if not is_admin:
        test_user.is_moderator = True
    db_session.flush()
    answer = 'Pretty shoes.'
    record_rejected_answer(db_session, lesson, project_questions(lesson)[0], answer, user_id=test_user.id)
    db_session.commit()
    case = AnswerDispute.query.filter_by(lesson_id=lesson.id).one()
    path = f'{INDEX}/{case.id}'
    source_url = f'/curriculum/admin/lesson/{lesson.id}/view'
    _login(client, admin_user if is_admin else test_user)
    form = {'version': _field(_page(client.get(path)), 'version'), 'action': 'add', 'answer': answer}

    field_error = client.post(path + '/preview', data={**form, 'answer': ' '})
    assert field_error.status_code == 400
    field_page = BeautifulSoup(field_error.data, 'html.parser')
    assert field_page.select_one('#dispute-form-error a')['href'] == '#dispute-answer'
    assert 'dispute-form-error' in field_page.select_one('#dispute-answer')['aria-describedby']
    token = _field(_page(client.post(path + '/preview', data=form)), 'preview_token')

    lesson.content = {'exercises': [{**prompt, 'correct': 'I like these shoes.'}]}
    db_session.commit()
    writes: list[str] = []

    def collect_writes(_connection: object, _cursor: object, _statement: str,
                       _parameters: object, context: object, _executemany: bool) -> None:
        # An independent diagnostic insert is allowed. The preview/receipt
        # transaction still must not write any application state.
        if _statement.lstrip().upper().startswith('INSERT INTO LEARNER_FAILURE_EVENTS '):
            return
        for operation in ('insert', 'update', 'delete'):
            if getattr(context, f'is{operation}', False):
                writes.append(operation)

    event.listen(db.engine, 'before_cursor_execute', collect_writes)
    try:
        for endpoint, body, status in (
            ('preview', form, 400),
            ('decide', {'preview_token': token}, 409),
        ):
            response = client.post(f'{path}/{endpoint}', data=body)
            assert response.status_code == status
            page = BeautifulSoup(response.data, 'html.parser')
            error = page.select_one('#dispute-form-error')
            assert 'Задание изменилось после обращения' in error.get_text()
            assert not page.select_one('input[name="preview_token"]')
            assert 'dispute-form-error' not in page.select_one('#dispute-answer')['aria-describedby']
            if is_admin:
                link = error.select_one('a')
                assert link['href'] == source_url and link.get_text() == 'Открыть актуальный материал'
            else:
                assert not error.select_one('a') and not page.select_one(f'a[href="{source_url}"]')
    finally:
        event.remove(db.engine, 'before_cursor_execute', collect_writes)

    assert writes == []
    assert case.status == 'pending' and case.review is None
    assert lesson.content['exercises'][0]['correct'] == 'I like these shoes.'


def test_translation_quiz_manual_add_after_explanation_edit_and_current_key_view(
    admin_client: FlaskClient, test_user: User, test_module: Module, db_session: scoped_session,
) -> None:
    prompt = {'type': 'translation', 'question': 'Красивые туфли.', 'correct': 'Nice shoes.',
              'acceptable_answers': ['Lovely shoes.'], 'explanation': ''}
    lesson = Lessons(module_id=test_module.id, number=87, title='Synthetic translation', type='translation_quiz',
                     content={'exercises': [prompt]})
    db_session.add(lesson)
    db_session.flush()
    answer = 'Pretty shoes.'
    record_rejected_answer(db_session, lesson, project_questions(lesson)[0], answer, user_id=test_user.id)
    db_session.commit()
    case = AnswerDispute.query.filter_by(lesson_id=lesson.id).one()
    path = f'{INDEX}/{case.id}'
    view = f'/curriculum/admin/lesson/{lesson.id}/view'
    form = {'version': _field(_page(admin_client.get(path)), 'version'), 'action': 'add', 'answer': answer}
    changed = {**prompt, 'explanation': 'Уточнено только пояснение.'}
    for rejected_content in (
        {'exercises': [{**changed, 'correct': 'Beautiful shoes.'}]},
        {'exercises': [{**changed, 'question': 'Удобные туфли.'}]},
        {'exercises': [{**changed, 'acceptable_answers': ['New shoes.']}]},
        {'exercises': [changed], 'instruction': 'Сохрани точные знаки.'},
        {'exercises': [changed], 'audio_url': '/audio/other.mp3'},
    ):
        lesson.content = rejected_content
        db_session.commit()
        response = admin_client.post(path + '/preview', data=form)
        assert response.status_code == 400
        assert 'Задание изменилось после обращения' in response.text

    lesson.content = {'exercises': [changed]}
    db_session.commit()
    for override in ({'action': 'replace'}, {'answer': 'Cute shoes.'}):
        response = admin_client.post(path + '/preview', data={**form, **override})
        assert response.status_code == 400
        assert 'Задание изменилось после обращения' in response.text
    preview = _page(admin_client.post(path + '/preview', data=form))
    approval = admin_client.post(path + '/decide', data={'preview_token': _field(preview, 'preview_token')})
    assert approval.status_code == 303
    assert case.status == 'applied'
    assert lesson.content['exercises'][0] == {**changed, 'alternative_answers': [answer]}

    page = BeautifulSoup(admin_client.get(view).data, 'html.parser')
    pretty = page.select_one('#pretty-view .card')
    assert pretty.select_one('.text-success').get_text(strip=True) == 'Nice shoes.'
    assert 'Доп. варианты: Lovely shoes., Pretty shoes.' in pretty.get_text(' ', strip=True)
    assert 'Уточнено только пояснение.' in pretty.get_text()


def test_translation_quiz_confirm_revalidates_signed_preview_under_lock(
    admin_client: FlaskClient, test_user: User, test_module: Module, db_session: scoped_session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.curriculum import answer_review_editor

    original = {'type': 'translation', 'question': 'Красивые туфли.', 'correct': 'Nice shoes.'}
    lesson = Lessons(module_id=test_module.id, number=87, title='Synthetic translation', type='translation_quiz',
                     content={'exercises': [original]})
    db_session.add(lesson)
    db_session.flush()
    answer = 'Pretty shoes.'
    record_rejected_answer(db_session, lesson, project_questions(lesson)[0], answer, user_id=test_user.id)
    db_session.commit()
    case = AnswerDispute.query.filter_by(lesson_id=lesson.id).one()
    path = f'{INDEX}/{case.id}'
    form = {'version': _field(_page(admin_client.get(path)), 'version'), 'action': 'add', 'answer': answer}
    signed = _field(_page(admin_client.post(path + '/preview', data=form)), 'preview_token')
    decide = answer_review_editor.editor_decide

    def update_source_before_lock(*args: object, **kwargs: object) -> str:
        assert kwargs['expected_preview']['source_revision'] == case.question_revision
        lesson.content = {'exercises': [{**original, 'explanation': 'Уточнено после проверки токена.'}]}
        db_session.commit()
        return decide(*args, **kwargs)

    with monkeypatch.context() as change:
        change.setattr(answer_review_editor, 'editor_decide', update_source_before_lock)
        refused = admin_client.post(path + '/decide', data={'preview_token': signed})
    assert refused.status_code == 409
    assert 'Откройте новый предпросмотр' in refused.text
    assert case.status == 'pending' and case.review is None
    assert 'alternative_answers' not in lesson.content['exercises'][0]
    assert AdminAuditLog.query.filter_by(target_type='answer_dispute', target_id=case.id).count() == 0
    assert Notification.query.filter_by(type='answer_review', user_id=test_user.id).count() == 0

    fresh = _field(_page(admin_client.post(path + '/preview', data=form)), 'preview_token')
    assert admin_client.post(path + '/decide', data={'preview_token': fresh}).status_code == 303
    assert lesson.content['exercises'][0]['alternative_answers'] == [answer]


@pytest.mark.parametrize('label', ['valid_variant', 'manual'])
@pytest.mark.parametrize(('reason', 'visible', 'emphasized'), [
    ('Plain phrase with 2 * 3, an open ** and ***three***.',
     'Plain phrase with 2 * 3, an open ** and ***three***.', []),
    ('Keep **this phrase** and **2 * 3**; then **<em>literal</em> & text**. End with **unfinished.',
     'Keep this phrase and 2 * 3; then <em>literal</em> & text. End with **unfinished.',
     ['this phrase', '2 * 3', '<em>literal</em> & text']),
])
def test_legacy_dispute_reason_renders_only_paired_emphasis(
    app: Flask, admin_user: User, db_session: scoped_session,
    lab_case: tuple[AnswerDispute, GrammarExercise], label: str, reason: str, visible: str, emphasized: list[str],
) -> None:
    case, _ = lab_case
    moderator = User(username=f'mod-{uuid4().hex[:10]}', active=True, is_admin=False, is_moderator=True,
                     onboarding_completed=True)
    moderator.email = f'{moderator.username}@example.invalid'
    moderator.set_password('synthetic local password')
    db_session.add(moderator)
    case.review = {'label': label, 'reason': reason}
    db_session.commit()
    client = app.test_client()
    for user in (moderator, admin_user):
        _login(client, user)
        page = _page(client.get(f'{INDEX}/{case.id}'))
        result = page.select_one('.disputes-ai p')
        assert result.get_text() == visible
        assert [part.get_text() for part in result.select('strong')] == emphasized
        assert not result.select('em')
    assert case.review['reason'] == reason


def test_history_shows_editors_variant_and_preserves_reported_answer(
    admin_client: FlaskClient, admin_user: User, lab_case: tuple[AnswerDispute, GrammarExercise],
) -> None:
    case, ex = lab_case
    path = f'{INDEX}/{case.id}'
    page = _page(admin_client.get(path))
    form = {'version': _field(page, 'version'), 'action': 'add', 'answer': 'Attractive shoes'}
    token = _field(_page(admin_client.post(path + '/preview', data=form)), 'preview_token')
    assert admin_client.post(path + '/decide', data={'preview_token': token}).status_code == 303
    assert effective_content(ex)['alternatives'] == ['Attractive shoes']
    page = _page(admin_client.get(path))
    history = page.select_one('section[aria-labelledby="history-heading"]').get_text(' ', strip=True)
    assert 'Attractive shoes' in history and 'Pretty shoes' not in history
    assert admin_user.username in history
    assert 'Pretty shoes' in page.select_one('section[aria-labelledby="exercise-heading"]').get_text()


def test_moderator_can_decide_without_reporter_data(
    client: FlaskClient, db_session: scoped_session, test_user: User, lab_case: tuple[AnswerDispute, GrammarExercise],
) -> None:
    case, ex = lab_case
    moderator = User(username='mod_' + uuid4().hex[:8], email=uuid4().hex + '@example.invalid',
                     is_moderator=True, active=True, onboarding_completed=True)
    moderator.set_password('Synthetic-moderator-test-password')
    db_session.add(moderator)
    db_session.commit()
    _login(client, moderator)
    path = f'{INDEX}/{case.id}'
    page = _page(client.get(path))
    for output in (page, _page(client.get(INDEX))):
        assert test_user.username not in output.get_text()
        assert not output.select_one(f'a[href="/admin/users/{test_user.id}"]')
        assert not output.select_one(f'a[href="/admin/grammar-lab/exercises/{ex.id}/edit"]')
    assert not _page(client.get(INDEX, query_string={'q': test_user.username})).select_one('.disputes-open')
    form = {'action': 'revise', 'version': _field(page, 'version'), 'answer': ''}
    token = _field(_page(client.post(path + '/preview', data=form)), 'preview_token')
    assert client.post(path + '/decide', data={'preview_token': token}).status_code == 303
    assert case.status == 'revise'
    page = _page(client.get(path))
    assert not page.select_one('a[href^="/admin/users/"]')
    moderator.is_moderator = False
    db_session.commit()
    assert client.post(path + '/decide', data={'preview_token': token}).status_code in (302, 403)


def test_replacement_preview_shows_only_answers_the_grader_will_reject(
    admin_client: FlaskClient, db_session: scoped_session, test_user: User,
    lab_case: tuple[AnswerDispute, GrammarExercise],
) -> None:
    _, exercise = lab_case
    exercise.content = {
        **exercise.content,
        'alternatives': ['NICE SHOES!', 'Lovely shoes'],
        'alternative_answers': ['Fine footwear'],
        'acceptable_answers': ['LOVELY SHOES.', 'Elegant footwear'],
    }
    record_lab_rejected_answer(db_session, exercise, 'Heavy boots', 'heavy boots', user_id=test_user.id)
    case = AnswerDispute.query.filter_by(grammar_exercise_id=exercise.id).order_by(AnswerDispute.id.desc()).first()
    path = f'{INDEX}/{case.id}'
    page = _page(admin_client.get(path))
    card = page.select_one('section[aria-labelledby="exercise-heading"]').get_text(' ', strip=True)
    assert all(answer in card for answer in ('NICE SHOES!', 'Fine footwear', 'Elegant footwear'))
    preview = _page(admin_client.post(path + '/preview', data={
        'action': 'replace', 'answer': 'Lovely shoes', 'version': _field(page, 'version'),
    }))
    removed = preview.select_one('#preview-removed-answers').get_text(' ', strip=True)
    assert 'Nice shoes' in removed and 'NICE SHOES!' in removed
    assert all(answer not in removed for answer in ('Lovely shoes', 'LOVELY SHOES.', 'Fine footwear', 'Elegant footwear'))
    token = _field(preview, 'preview_token')
    assert admin_client.post(path + '/decide', data={'preview_token': token}).status_code == 303
    updated = effective_content(exercise)
    assert updated['correct_answer'] == 'Lovely shoes'
    assert updated['alternatives'] == []
    assert updated['alternative_answers'] == ['Fine footwear']
    assert updated['acceptable_answers'] == ['Elegant footwear']


def test_confirmation_requires_same_actor_fresh_source_and_csrf(
    app: Flask, admin_client: FlaskClient, admin_user: User, test_user: User,
    db_session: scoped_session, lab_case: tuple[AnswerDispute, GrammarExercise], monkeypatch: pytest.MonkeyPatch,
) -> None:
    case, ex = lab_case
    path = f'{INDEX}/{case.id}'
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    page = _page(admin_client.get(path))
    csrf = _field(page, 'csrf_token')
    form = {'action': 'add', 'version': _field(page, 'version'), 'answer': 'Pretty shoes'}
    headers = {'Accept': 'application/json'}
    assert admin_client.post(path + '/preview', data=form, headers=headers).status_code == 400
    preview = _page(admin_client.post(path + '/preview', data=form | {'csrf_token': csrf}))
    token = _field(preview, 'preview_token')
    assert admin_client.post(path + '/decide', data={'preview_token': token}, headers=headers).status_code == 400
    test_user.is_moderator = True
    db_session.commit()
    _login(admin_client, test_user)
    data = {'preview_token': token, 'csrf_token': csrf}
    assert admin_client.post(path + '/decide', data=data).status_code == 409
    _login(admin_client, admin_user)
    with monkeypatch.context() as patch:
        patch.setattr(routes, '_PREVIEW_TTL', -1)
        assert admin_client.post(path + '/decide', data=data).status_code == 409
    ex.content = {**ex.content, 'correct_answer': 'Changed key'}
    db_session.commit()
    assert admin_client.post(path + '/decide', data=data).status_code == 409
    assert case.status == 'pending'
    assert 'alternatives' not in effective_content(ex)
    assert AnswerDisputeReport.query.filter_by(dispute_id=case.id).one().thanked_at is None


def test_rejection_previews_and_notifies_only_its_reporters_once(
    admin_client: FlaskClient, client: FlaskClient, admin_user: User, test_user: User,
    db_session: scoped_session, lab_case: tuple[AnswerDispute, GrammarExercise],
) -> None:
    case, exercise = lab_case
    path = f'{INDEX}/{case.id}'
    case.review = {'reason': 'Служебное замечание модератора'}
    db_session.commit()
    form = {'action': 'reject', 'version': _field(_page(admin_client.get(path)), 'version')}
    preview = admin_client.post(path + '/preview', data=form | {'rejection_explanation': '   '})
    assert preview.status_code == 400
    assert 'Укажите объяснение' in preview.get_data(as_text=True)
    explanation = 'В задании нужно перевести фразу.\nУточните значение прилагательного.'
    preview = _page(admin_client.post(path + '/preview', data=form | {'rejection_explanation': explanation}))
    assert preview.select_one('#preview-rejection-explanation').get_text() == explanation
    assert Notification.query.filter_by(type='answer_review').count() == 0

    data = {'preview_token': _field(preview, 'preview_token'), 'rejection_explanation': 'Другой текст'}
    assert admin_client.post(path + '/decide', data=data).status_code == 303
    assert admin_client.post(path + '/decide', data=data).status_code == 409
    assert case.status == 'dismissed'
    assert effective_content(exercise)['correct_answer'] == 'Nice shoes'
    report = AnswerDisputeReport.query.filter_by(dispute_id=case.id).one()
    assert report.credited_at is None
    notification = Notification.query.filter_by(type='answer_review').one()
    assert notification.user_id == test_user.id
    assert notification.link == f'/grammar-lab/topic/{exercise.topic.slug}'
    assert notification.message.endswith(explanation)
    assert 'Служебное' not in notification.message
    assert _page(admin_client.get(path)).select_one('.disputes-message').get_text() == explanation

    headers = {'Accept': 'application/json'}
    _login(client, admin_user)
    assert client.post('/api/notifications/answer-review-popup', headers=headers).get_json()['notification'] is None
    _login(client, test_user)
    assert client.get('/api/notifications/unread-count').get_json()['answer_review_pending'] is True
    assert client.post('/api/notifications/answer-review-popup').get_json()['notification']['id'] == notification.id
    assert client.post('/api/notifications/answer-review-popup').get_json()['notification'] is None
    unread = client.get('/api/notifications/unread-count').get_json()
    assert unread['answer_review_pending'] is False
    assert unread['count'] == 1
    assert client.get('/api/notifications/list').get_json()['notifications'][0]['message'] == notification.message


def test_legacy_rejection_without_reporters_can_close(
    admin_client: FlaskClient, db_session: scoped_session, test_user: User, admin_user: User, lab_case: tuple[AnswerDispute, GrammarExercise],
) -> None:
    _, exercise = lab_case
    record_lab_rejected_answer(db_session, exercise, 'Other shoes', 'other shoes')
    db_session.commit()
    case = AnswerDispute.query.filter_by(grammar_exercise_id=exercise.id).order_by(AnswerDispute.id.desc()).first()
    path = f'{INDEX}/{case.id}'
    form = {'action': 'reject', 'version': _field(_page(admin_client.get(path)), 'version')}
    preview = _page(admin_client.post(path + '/preview', data=form))
    assert 'У обращения нет сохранённого автора.' in preview.get_text()
    data = {'preview_token': _field(preview, 'preview_token')}
    assert admin_client.post(path + '/decide', data=data).status_code == 303
    assert case.status == 'dismissed'
    assert Notification.query.filter_by(type='answer_review').count() == 0

    from tests.api.test_grammar_lab_disputes import browser, submit, dispute

    learner, headers = browser(admin_client.application, test_user)
    token = submit(learner, headers, exercise, 'Other shoes')['dispute_token']
    for _ in range(2):
        assert dispute(learner, headers, exercise, token, 'Other shoes').status_code == 200
    db_session.refresh(case)
    assert case.status == 'manual' and case.review['late_report_requires_comment'] is True
    assert AnswerDisputeReport.query.filter_by(dispute_id=case.id).count() == 1
    _login(admin_client, admin_user)
    version = _field(_page(admin_client.get(path)), 'version')
    for action in ('accept', 'reject', 'add'):
        refused = admin_client.post(path + '/preview', data={'action': action, 'version': version, 'answer': 'Other shoes'})
        assert refused.status_code == 400
        assert 'комментарий' in refused.get_data(as_text=True)
    preview = _page(admin_client.post(path + '/preview', data={
        'action': 'reject', 'version': version, 'rejection_explanation': 'Пояснение ученику.',
    }))
    assert admin_client.post(path + '/decide', data={'preview_token': _field(preview, 'preview_token')}).status_code == 303
    assert case.status == 'dismissed' and not case.review.get('late_report_requires_comment')
    g.pop('_login_user', None)
    for _ in range(2):
        assert dispute(learner, headers, exercise, token, 'Other shoes').status_code == 200
    assert case.status == 'dismissed'
    notice = Notification.query.filter_by(user_id=test_user.id, type='answer_review').one()
    assert 'Пояснение ученику.' in notice.message


def test_accept_decision_preview_preserves_learner_comment_and_keeps_source(lab_case, admin_client, test_user):
    case, exercise = lab_case
    path = f'{INDEX}/{case.id}'
    version = _field(_page(admin_client.get(path)), 'version')
    original = exercise.content.copy()
    preview = _page(admin_client.post(path + '/preview', data={
        'version': version, 'action': 'accept', 'answer': 'Pretty shoes',
        'rejection_explanation': 'Спасибо за замечание.',
    }))
    assert 'Спасибо за замечание.' in preview.get_text()
    confirmed = admin_client.post(path + '/decide', data={
        'preview_token': _field(preview, 'preview_token'), 'rejection_explanation': 'Подмена',
    })
    assert confirmed.status_code == 303
    assert case.status == 'applied' and case.review['learner_comment'] == 'Спасибо за замечание.'
    assert exercise.content == original
    notice = Notification.query.filter_by(user_id=test_user.id, type='answer_review').one()
    assert 'Спасибо за замечание.' in notice.message and 'Подмена' not in notice.message


def test_required_audit_failure_rolls_back_dispute_add(admin_client, lab_case, test_user, monkeypatch):
    case, exercise = lab_case
    path = f'{INDEX}/{case.id}'
    before = exercise.content.copy()
    status = case.status
    preview = _page(admin_client.post(path + '/preview', data={
        'action': 'add', 'answer': 'Pretty shoes', 'version': _field(_page(admin_client.get(path)), 'version'),
    }))
    with monkeypatch.context() as patch:
        def fail(**kwargs):
            raise RuntimeError('Synthetic audit insert failure')
        patch.setattr('app.admin.audit.AdminAuditLog', fail)
        response = admin_client.post(path + '/decide', data={'preview_token': _field(preview, 'preview_token')})
    assert response.status_code == 409
    assert case.status == status and exercise.content == before
    assert not Notification.query.filter_by(user_id=test_user.id, type='answer_review').count()
    assert AnswerDisputeReport.query.filter_by(dispute_id=case.id).one().thanked_at is None


def test_comment_pagination_is_independent_of_reporter_identity(admin_client, admin_user, client, db_session, lab_case):
    case, _ = lab_case
    for index in range(55):
        user = User(username=f'comment_{uuid4().hex[:12]}', email=uuid4().hex + '@example.invalid',
                    password_hash=admin_user.password_hash, salt=admin_user.salt, active=True)
        db_session.add(user)
        db_session.flush()
        comment = f'Comment row {index:02d}' if index < 51 else None
        db_session.add(AnswerDisputeReport(dispute_id=case.id, user_id=user.id, comment=comment))
    moderator = User(username='mod_' + uuid4().hex[:8], email=uuid4().hex + '@example.invalid',
                     password_hash=admin_user.password_hash, salt=admin_user.salt, is_moderator=True, active=True, onboarding_completed=True)
    db_session.add(moderator)
    db_session.commit()
    path = f'{INDEX}/{case.id}'
    for browser in (admin_client.application.test_client(), client):
        is_admin = browser is not client
        if is_admin:
            _login(browser, admin_user)
        else:
            _login(browser, moderator)
        first = _page(browser.get(path))
        comments_nav = first.select_one('nav[aria-label="Страницы комментариев"]')
        assert comments_nav and 'Страница 1 из 2' in comments_nav.get_text(' ', strip=True)
        assert 'Comment row 50' not in first.get_text()
        second = _page(browser.get(path, query_string={'comments_page': 2, 'reporters_page': 1}))
        assert 'Comment row 50' in second.get_text() and 'Comment row 49' not in second.get_text()
        assert bool(second.select_one('.disputes-reporters')) is is_admin
        if not is_admin:
            assert not second.select_one('a[href^="/admin/users/"]')
    g.pop('_login_user', None)
