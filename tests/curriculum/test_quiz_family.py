"""Quiz family contracts at the normal learner entry points."""

from types import SimpleNamespace

import pytest
from flask_babel import force_locale

from app.curriculum.models import LessonAttempt, LessonProgress, Lessons


@pytest.fixture
def quiz_family_lesson(db_session, test_module, monkeypatch):
    monkeypatch.setattr('app.curriculum.security.check_lesson_access', lambda lesson_id: True)
    monkeypatch.setattr('app.curriculum.routes.main._course_entry_redirect', lambda lesson: None)

    def create(kind, rows):
        lesson = Lessons(
            module_id=test_module.id, number=1, order=1, type=kind, title='Quiz',
            content={'exercises': rows},
        )
        db_session.add(lesson)
        db_session.flush()
        return lesson

    return create


def practice(client, lesson, query='mode=course'):
    response = client.get(f'/curriculum/api/lesson/{lesson.id}/practice?{query}')
    assert response.status_code == 200, response.json
    return response.json['lesson']


def post_round(client, lesson, document, cursor, answer, **extra):
    return client.post(f'/curriculum/api/lesson/{lesson.id}/practice/round-check', json={
        'session_token': document['session_token'], 'question_id': cursor['question_id'],
        'step': cursor['step'], 'answer': answer, **extra,
    })


def test_listening_gate_resets_on_correction_and_only_feedback_has_transcript(
        quiz_family_lesson, authenticated_client, monkeypatch):
    from app.curriculum import quiz_audio

    now = [0]
    monkeypatch.setattr(quiz_audio, 'time_ns', lambda: now[0] * 1_000_000)
    monkeypatch.setattr(quiz_audio, 'quiz_recording',
                        lambda q: SimpleNamespace(duration=2000, revision='fixture'))
    lesson = quiz_family_lesson('listening_quiz', [{
        'type': 'listening_choice', 'question': 'What did you hear?',
        'audio': '[sound:A1M1L6_ex1.mp3]', 'options': ['Hi', 'Goodbye'],
        'correct': 'Hi', 'transcript': 'Hi, Anna!', 'translation': 'Привет, Анна!',
    }])
    client = authenticated_client
    doc = practice(client, lesson)
    assert doc['theory'] == []
    assert 'Hi, Anna!' not in str(doc)
    current = doc['web_round']

    def open_receipt(cursor):
        response = client.post(f'/curriculum/api/lesson/{lesson.id}/practice/listen', json={
            'session_token': doc['session_token'], 'question_id': cursor['question_id'], 'step': cursor['step'],
        })
        assert response.status_code == 200, response.json
        return response.json['receipt']

    assert post_round(client, lesson, doc, current, '1').json['error'] == 'quiz_audio_required'
    receipt = open_receipt(current)
    now[0] = 1500
    partial = {'receipt': receipt, 'ranges': [[0, 500]]}
    assert post_round(client, lesson, doc, current, '1', playback=partial).json['error'] == 'quiz_audio_required'
    playback = {'receipt': receipt, 'ranges': [[0, 2000]]}
    wrong = post_round(client, lesson, doc, current, '1', playback=playback)
    assert wrong.status_code == 200, wrong.json
    current = wrong.json['round']
    assert wrong.json['feedback']['transcript'] == 'Hi, Anna!'
    assert wrong.json['feedback']['transcript_translation'] == 'Привет, Анна!'
    assert current['phase'] == 'correction'
    assert post_round(client, lesson, doc, current, '0', playback=playback).json['error'] == 'quiz_audio_required'
    playback['receipt'] = open_receipt(current)
    now[0] = 3000
    done = post_round(client, lesson, doc, current, '0', playback=playback)
    assert done.status_code == 200, done.json
    result = done.json['round']['result']
    assert result['score'] == 80
    assert result['web_weighted']['first_score'] == 0
    assert result['xp_breakdown'] == {'course': 6, 'listening': 16}
    duplicate = post_round(client, lesson, doc, current, '0', playback=playback)
    assert duplicate.json['round']['result'] == result
    assert LessonAttempt.query.filter_by(lesson_id=lesson.id).count() == 1


def test_legacy_web_uses_common_quiz_and_restores_input_as_draft(
        quiz_family_lesson, authenticated_client, db_session, test_user):
    lesson = quiz_family_lesson('translation_quiz', [{
        'type': 'translation', 'question': 'Она дома.', 'correct': 'She is at home.',
        'target_construction': 'Форма is', 'acceptable_answers': ["She's at home."],
    }])
    progress = LessonProgress(user_id=test_user.id, lesson_id=lesson.id, status='in_progress', data={
        'answers': {'0': {'text': "She's at home.", 'correct': True}},
    })
    db_session.add(progress)
    db_session.flush()
    page = authenticated_client.get(f'/learn/{lesson.id}/?ui=legacy')
    assert page.status_code == 200
    assert 'data-quiz-family' in page.get_data(as_text=True)
    doc = practice(authenticated_client, lesson)
    assert doc['resume_answers'] == {'0': "She's at home."}
    assert doc['questions'][0]['translation_mode'] == 'targeted'
    assert doc['questions'][0]['target_construction'] == 'Форма is'
    assert doc['web_round']['step'] == 0
    result = post_round(authenticated_client, lesson, doc, doc['web_round'], "She's at home.").json
    assert result['round']['result']['score'] == 100
    assert result['round']['result']['xp_awarded'] == 12


def test_history_is_read_only_until_repeat(
        quiz_family_lesson, authenticated_client, db_session, test_user):
    lesson = quiz_family_lesson('translation_quiz', [{
        'type': 'translation', 'question': 'Она дома.', 'correct': 'She is at home.',
    }])
    progress = LessonProgress(user_id=test_user.id, lesson_id=lesson.id, status='completed', score=83)
    db_session.add(progress)
    db_session.flush()
    doc = practice(authenticated_client, lesson)
    assert doc['web_round']['result']['score'] == 83
    assert doc['web_round']['result']['xp_awarded'] == 0
    retry = practice(authenticated_client, lesson, 'mode=course&retry=true')
    assert retry['web_round']['phase'] == 'first'
    result = post_round(authenticated_client, lesson, retry, retry['web_round'], "She's at home.").json
    assert result['round']['result']['score'] == 100


def test_unchecked_draft_resumes_from_a_new_browser(
        quiz_family_lesson, authenticated_client, db_session, test_user):
    lesson = quiz_family_lesson('translation_quiz', [{
        'type': 'translation', 'question': 'Она дома.', 'correct': 'She is at home.',
    }])
    client = authenticated_client
    first = practice(client, lesson)
    cursor = first['web_round']
    body = {'session_token': first['session_token'], 'question_id': cursor['question_id'],
            'step': cursor['step'], 'answer': 'She is at'}
    response = client.post(f'/curriculum/api/lesson/{lesson.id}/practice/round-draft', json=body)
    assert response.status_code == 200
    assert LessonAttempt.query.filter_by(lesson_id=lesson.id).count() == 0
    assert LessonProgress.query.filter_by(lesson_id=lesson.id, user_id=test_user.id).count() == 0
    resumed = practice(client, lesson)
    assert resumed['web_round']['id'] == cursor['id']
    assert resumed['web_round']['draft_answer'] == 'She is at'
    from app.curriculum.web_practice_round import WebPracticeRound

    assert post_round(client, lesson, resumed, resumed['web_round'], 'She is at home.').status_code == 200
    row = WebPracticeRound.query.filter_by(id=cursor['id']).one()
    assert row.completed and 'draft_answer' not in row.state
    for _ in range(2):
        late = client.post(f'/curriculum/api/lesson/{lesson.id}/practice/round-draft', json=body)
        assert late.status_code == 200 and late.json == {'success': True, 'ignored': True}
        assert not _recorded_draft_failure(late)
    assert 'draft_answer' not in row.state
    assert LessonAttempt.query.filter_by(lesson_id=lesson.id).count() == 1


def _recorded_draft_failure(response) -> list:
    from app.monitoring.models import LearnerFailureEvent

    return LearnerFailureEvent.query.filter_by(request_id=response.headers['X-Request-ID']).all()


def test_draft_for_another_cursor_is_ignored_only_after_real_completion(
    quiz_family_lesson, authenticated_client, db_session,
) -> None:
    from app.curriculum.web_practice_round import WebPracticeRound

    lesson = quiz_family_lesson('translation_quiz', [{
        'type': 'translation', 'question': 'Она дома.', 'correct': 'She is at home.',
    }])
    client = authenticated_client
    first, other = (practice(client, lesson) for _ in range(2))
    assert first['web_round']['id'] != other['web_round']['id']
    body = {'session_token': other['session_token'], 'question_id': '0', 'step': 0, 'answer': 'She is at'}
    draft_url = f'/curriculum/api/lesson/{lesson.id}/practice/round-draft'
    assert post_round(client, lesson, first, first['web_round'], 'She is at home.').status_code == 200
    late = client.post(draft_url, json=body)
    assert late.json == {'success': True, 'ignored': True}
    assert not _recorded_draft_failure(late)
    assert WebPracticeRound.query.filter_by(lesson_id=lesson.id).count() == 1

    # A new practice round over a lesson already completed is still editable.
    retry = practice(client, lesson, 'mode=course&retry=true')
    assert retry['web_round']['phase'] == 'first'
    saved = client.post(draft_url, json={**body, 'session_token': retry['session_token']})
    assert saved.json == {'success': True}

    # Changed content is a real conflict even for the old completed nonce.
    lesson.content = {'exercises': [{**lesson.content['exercises'][0], 'question': 'Она в школе.'}]}
    db_session.flush()
    late = client.post(draft_url, json={**body, 'session_token': first['session_token']})
    assert late.status_code == 409 and late.json['error'] == 'lesson_changed'


@pytest.mark.parametrize('conflict', ['revision', 'expired', 'foreign'])
def test_unfinished_draft_conflicts_are_still_reported(
    quiz_family_lesson, authenticated_client, db_session, monkeypatch, conflict: str,
) -> None:
    from itsdangerous import TimestampSigner

    from app.api.native_lessons import _signer
    from app.curriculum.web_practice_round import WebPracticeRound

    lesson = quiz_family_lesson('translation_quiz', [{
        'type': 'translation', 'question': 'Она дома.', 'correct': 'She is at home.',
    }])
    document = practice(authenticated_client, lesson)
    token = document['session_token']
    if conflict == 'revision':
        lesson.content = {'exercises': [{**lesson.content['exercises'][0], 'question': 'Она в школе.'}]}
        db_session.flush()
    elif conflict == 'expired':
        now = TimestampSigner('test').get_timestamp()
        monkeypatch.setattr(TimestampSigner, 'get_timestamp', lambda _: now + 21_601)
    else:
        claims = _signer().loads(token)
        token = _signer().dumps({**claims, 'user': claims['user'] + 1})
    result = authenticated_client.post(f'/curriculum/api/lesson/{lesson.id}/practice/round-draft', json={
        'session_token': token, 'question_id': '0', 'step': 0, 'answer': 'She is at',
    })
    status, code = (403, 'access_denied') if conflict == 'foreign' else (409, 'lesson_changed')
    assert result.status_code == status and result.json['error'] == code
    assert not WebPracticeRound.query.filter_by(lesson_id=lesson.id).count()
    assert any(event.error_code == code for event in _recorded_draft_failure(result))


def test_native_weighted_quiz_also_ignores_late_draft(
    quiz_family_lesson, client, test_user, monkeypatch,
) -> None:
    from flask_jwt_extended import create_access_token

    lesson = quiz_family_lesson('translation_quiz', [{
        'type': 'translation', 'question': 'Она дома.', 'correct': 'She is at home.',
    }])
    monkeypatch.setattr('app.api.native_lessons._guard_plan', lambda _: 'curriculum')
    monkeypatch.setattr('app.curriculum.web_practice_round._guard_plan', lambda _: 'curriculum')
    token = create_access_token(identity=str(test_user.id), additional_claims={'auth_version': test_user.auth_version()})
    auth = {'Authorization': f'Bearer {token}'}
    url = f'/api/native/lessons/{lesson.id}'
    opened = client.get(url + '?quiz_flow=weighted_web_v1', headers=auth)
    assert opened.status_code == 200, opened.json
    body = {'session_token': opened.json['lesson']['session_token'], 'question_id': '0', 'step': 0}
    assert client.post(url + '/round-draft', headers=auth, json={**body, 'answer': 'She'}).json == {'success': True}
    finished = client.post(url + '/round-check', headers=auth, json={**body, 'answer': 'She is at home.'})
    assert finished.status_code == 200 and finished.json['round']['result']['completed']
    late = client.post(url + '/round-draft', headers=auth, json={**body, 'answer': 'She is at'})
    assert late.status_code == 200 and late.json == {'success': True, 'ignored': True}
    assert not _recorded_draft_failure(late)


@pytest.mark.parametrize('content_edit', [
    'none', 'explanation', 'explanation_and_lesson_note', 'explanation_without_exact_web_raw',
    'explanation_and_alias', 'alias_and_lesson_note', 'alias_without_exact_web_raw',
])
def test_confirmed_translation_dispute_restores_first_score_and_original_xp(
        quiz_family_lesson, authenticated_client, db_session, test_user, content_edit):
    from app.achievements.models import StreakEvent
    from app.api.native_lessons import _digest
    from app.curriculum.answer_disputes import AnswerDispute, AnswerDisputeReport, current_dispute_row
    from app.curriculum.answer_review_editor import editor_decide, editor_preview, editor_version
    from app.curriculum.dispute_credit import credit_approved_reports
    from app.curriculum.web_practice_round import WebPracticeRound
    from tests.answer_review_fixtures import telegram_admin

    lesson = quiz_family_lesson('translation_quiz', [{
        'type': 'translation', 'question': 'Она дома.', 'correct': 'She is at home.',
        'hint': 'Проверьте предлог места.',
    }])
    client = authenticated_client
    doc = practice(client, lesson, 'mode=course&translation_help=1')
    help_open = client.post(f'/curriculum/api/lesson/{lesson.id}/practice/translation-help', json={
        'session_token': doc['session_token'], 'question_id': '0', 'step': 0,
    })
    assert help_open.status_code == 200, help_open.json
    wrong = post_round(client, lesson, doc, doc['web_round'], 'She is home.').json
    dispute = client.post(f'/curriculum/api/lesson/{lesson.id}/practice/dispute?weighted=1', json={
        'session_token': doc['session_token'], 'question_id': '0', 'answer': 'She is home.',
    })
    assert dispute.status_code == 200, dispute.json
    result = post_round(client, lesson, doc, wrong['round'], 'She is at home.').json['round']['result']
    assert result['score'] == 80 and result['xp_awarded'] == 6
    assert result['web_weighted']['translation_help'] == {
        'independent_first': 0, 'assisted_first': 0, 'corrected': 1,
    }
    case = AnswerDispute.query.filter_by(lesson_id=lesson.id).one()
    report = AnswerDisputeReport.query.filter_by(dispute_id=case.id).one()
    round_row = WebPracticeRound.query.filter_by(id=report.course_nonce).one()
    original_revision = _digest(lesson.content)
    case.status = 'notified'
    if content_edit != 'none':
        lesson.content = {**lesson.content, 'exercises': [
            {**lesson.content['exercises'][0], 'explanation': 'Уточнено только пояснение.'},
        ]}
        if 'alias' in content_edit:
            row = lesson.content['exercises'][0]
            lesson.content = {**lesson.content, 'exercises': [
                {**row, 'acceptable_answers': ['She is at her place.']},
            ]}
        if 'lesson_note' in content_edit:
            lesson.content = {**lesson.content, 'editor_note': 'Изменилось другое поле урока.'}
        if 'without_exact_web_raw' in content_edit:
            from app.curriculum.answer_disputes import course_answer_hash

            report.course_web_answer = 'She is HOME.'
            assert course_answer_hash(doc['questions'][0], report.course_web_answer) == case.normalized_answer_hash
        assert current_dispute_row(case, lesson) is None  # Worker, replacement and reimport remain strict.
    current_revision = _digest(lesson.content)
    db_session.flush()
    with telegram_admin() as editor:
        assert editor_preview(case, 'add', 'She is home.')['accepts_report']
        assert editor_decide(case.id, editor.user_id, editor_version(case), 'add', 'She is home.') == 'Правка сохранена.'
    assert case.review['previous_revision'] == current_revision
    if content_edit != 'none':
        assert lesson.content['exercises'][0]['explanation'] == 'Уточнено только пояснение.'
    rewards = StreakEvent.query.filter_by(user_id=test_user.id, event_type='xp_linear').all()
    if 'lesson_note' in content_edit or 'without_exact_web_raw' in content_edit:
        assert (case.review['translation_quiz_additive_base_revision'] == original_revision) == (
            'without_exact_web_raw' in content_edit)
        assert report.credited_at is None and round_row.state['result']['score'] == 80
        assert [reward.details['xp'] for reward in rewards] == [6]
        return
    if content_edit != 'none':
        assert case.review['translation_quiz_additive_base_revision'] == original_revision
    else:
        assert 'translation_quiz_additive_base_revision' not in case.review
    assert report.credited_at is not None
    assert credit_approved_reports(case) == set()
    finished = practice(client, lesson)['web_round']['result']
    assert finished['score'] == 100
    assert finished['web_weighted']['first_score'] == 100
    assert finished['web_weighted']['translation_help'] == {
        'independent_first': 0, 'assisted_first': 1, 'corrected': 0,
    }
    assert finished['xp_awarded'] == 12
    assert [reward.details['xp'] for reward in rewards] == [12]


@pytest.mark.parametrize('mutation', [
    {'acceptable_answers': ['I purchased a bike.']},
    {'acceptable_answers': ['I purchased a bike.', 'I bought a bicycle.']},
    {'acceptable_answers': [], 'alternatives': ['I bought a bicycle.', 'I purchased a bike.']},
    {'acceptable_answers': ['I bought a bicycle.', 'I purchased a bike.', 1]},
    {'correct': 'I sold a bike.'},
    {'instruction': 'Use the past perfect.'},
    {'explanation': None},
])
def test_translation_quiz_manual_add_rejects_non_additive_changes(quiz_family_lesson, db_session, mutation):
    from app.api.native_lessons import project_questions
    from app.curriculum.answer_disputes import AnswerDispute, record_rejected_answer
    from app.curriculum.answer_review_editor import StaleDisputeSourceError, editor_preview

    original = {
        'type': 'translation', 'question': 'Я купил велосипед.', 'correct': 'I bought a bike.',
        'acceptable_answers': ['I bought a bicycle.', 'I purchased a bike.'],
    }
    lesson = quiz_family_lesson('translation_quiz', [original])
    answer = 'I purchased a bicycle.'
    record_rejected_answer(db_session, lesson, project_questions(lesson)[0], answer)
    case = AnswerDispute.query.filter_by(lesson_id=lesson.id).one()
    lesson.content = {**lesson.content, 'exercises': [{**original, **mutation}]}
    with pytest.raises(StaleDisputeSourceError):
        editor_preview(case, 'add', answer)


def test_listening_prompt_keeps_the_question_and_defers_the_spoken_phrase(
        quiz_family_lesson, authenticated_client):
    from app.api.native_content import check_course_answer

    lesson = quiz_family_lesson('listening_quiz', [
        {'type': 'listening_choice', 'question': 'I am a teacher.',
         'instruction': 'Прослушайте предложение и выберите перевод.',
         'options': ['Я учитель', 'Я студент'], 'correct': 'Я учитель'},
        {'type': 'listening_choice', 'question': 'What is her job?',
         'transcript': 'I am a teacher.', 'audio_translation': 'Я учитель.',
         'options': ['A teacher', 'A doctor'], 'correct': 'A teacher'},
    ])
    document = practice(authenticated_client, lesson)
    first, second = document['questions']
    assert first['prompt'] == 'Прослушайте и выберите перевод.'
    assert second['prompt'] == 'What is her job?'
    assert 'I am a teacher' not in str(document)
    feedback = check_course_answer(lesson, first, '0')
    assert feedback['transcript'] == 'I am a teacher.'


def test_cyrillic_translation_is_an_error_and_cannot_open_a_dispute(
        quiz_family_lesson, authenticated_client):
    from app.curriculum.answer_disputes import AnswerDispute

    lesson = quiz_family_lesson('translation_quiz', [{
        'type': 'translation', 'question': 'Меня зовут Анна.', 'correct': 'My name is Anna.',
    }])
    client = authenticated_client
    doc = practice(client, lesson)
    checked = post_round(client, lesson, doc, doc['web_round'], 'Но')
    assert checked.status_code == 200
    assert checked.json['feedback']['correct'] is False
    assert checked.json['feedback']['translation_needs_english'] is True
    assert checked.json['round']['phase'] == 'correction'
    response = client.post(f'/curriculum/api/lesson/{lesson.id}/practice/dispute?weighted=1', json={
        'session_token': doc['session_token'], 'question_id': '0', 'answer': 'Но',
    })
    assert response.status_code == 422
    assert response.json['error'] == 'translation_needs_english'
    assert AnswerDispute.query.filter_by(lesson_id=lesson.id).count() == 0


def test_translation_feedback_uses_matching_alias_and_keeps_replay_stable(
        quiz_family_lesson, authenticated_client) -> None:
    lesson = quiz_family_lesson('translation_quiz', [
        {'type': 'translation', 'question': 'Привет! Как тебя зовут?',
         'correct': "Hello! What's your name?", 'alternatives': ['Hi! What is your name?']},
        {'type': 'translation', 'question': 'Добрый день! Как дела?',
         'correct': 'Good afternoon! How are you?'},
    ])
    doc = practice(authenticated_client, lesson)
    assert 'Hi! What is your name?' not in str(doc)
    first = post_round(authenticated_client, lesson, doc, doc['web_round'], 'Hi What is your name').json
    assert first['feedback']['correct'] is True
    assert first['feedback']['web_translation_feedback'] == {'punctuation': 'Hi! What is your name?'}
    second = post_round(authenticated_client, lesson, doc, first['round'], 'Hello').json
    assert second['feedback']['correct'] is False
    assert second['feedback']['web_translation_feedback'] == {'issue': 'missing_how_are_you'}
    assert second['feedback']['expected'] == 'Good afternoon! How are you?'
    repeated = post_round(authenticated_client, lesson, doc, first['round'], 'Hello').json
    assert repeated['feedback'] == second['feedback']
    correction = post_round(authenticated_client, lesson, doc, second['round'], "Hey! How's it going?").json
    assert correction['feedback']['correct'] is False
    assert correction['feedback']['web_translation_feedback'] == {}


@pytest.mark.parametrize('interface_locale', ['ru', 'fr'])
def test_translation_help_survives_reload_without_changing_score_or_xp(
        quiz_family_lesson, authenticated_client, interface_locale: str) -> None:
    rows = [
        {'type': 'translation', 'question': f'Фраза {i}.', 'correct': f'This is phrase {i}.',
         'hint': 'В английском нужен глагол.'}
        for i in range(12)
    ]
    lesson = quiz_family_lesson('translation_quiz', rows)
    client = authenticated_client
    query = 'mode=course&translation_help=1'
    with force_locale(interface_locale):
        doc = practice(client, lesson, query)
    cursor = doc['web_round']
    url = f'/curriculum/api/lesson/{lesson.id}/practice/translation-help'
    assert all(q['web_translation_help_label'] for q in doc['questions'])
    assert 'В английском нужен глагол' not in str(doc)
    for index, row in enumerate(rows):
        if 6 <= index < 9:
            body = {'session_token': doc['session_token'], 'question_id': cursor['question_id'], 'step': cursor['step']}
            for _ in range(2):
                response = client.post(url, json=body)
                assert response.status_code == 200, response.json
            with force_locale(interface_locale):
                doc = practice(client, lesson, query + '&round=' + cursor['id'])
            assert 'В английском нужен глагол' not in str(doc)
            cursor = doc['web_round']
        answer = row['correct'] if index < 9 else 'Another answer.'
        response = post_round(client, lesson, doc, cursor, answer)
        assert response.status_code == 200, response.json
        if index == 0:
            stale = client.post(url, json={'session_token': doc['session_token'],
                                           'question_id': cursor['question_id'], 'step': cursor['step']})
            assert stale.status_code == 409
        cursor = response.json['round']
    for row in rows[9:]:
        assert client.post(url, json={'session_token': doc['session_token'],
                                      'question_id': cursor['question_id'], 'step': cursor['step']}).status_code == 200
        cursor = post_round(client, lesson, doc, cursor, row['correct']).json['round']
    result = cursor['result']
    assert result['score'] == 95
    assert result['web_weighted']['first_score'] == 75
    assert result['web_weighted']['translation_help'] == {
        'independent_first': 6, 'assisted_first': 3, 'corrected': 3,
    }
    assert result['xp_awarded'] == 10
    restored = practice(client, lesson, query + '&round=' + cursor['id'])['web_round']['result']
    assert restored == result


def test_mixed_locale_translation_document_defers_both_help_fields(
    quiz_family_lesson, authenticated_client, db_session,
) -> None:
    lesson = quiz_family_lesson('translation', [])
    lesson.content = {'mode': 'guided', 'items': [{
        'russian': 'Мы подойдём к маяку.', 'english': 'We will approach the lighthouse.',
        'hint_words': ['approach', 'lighthouse'],
        'hint': 'Сохрани будущее время.',
    }]}
    db_session.flush()
    with force_locale('fr'):
        doc = practice(authenticated_client, lesson, 'mode=course&weighted=1&translation_help=1')
    assert 'Сохрани будущее время.' not in str(doc)
    assert 'lighthouse' not in str(doc)
    assert doc['questions'][0]['web_translation_help_label']
    cursor = doc['web_round']
    response = authenticated_client.post(f'/curriculum/api/lesson/{lesson.id}/practice/translation-help', json={
        'session_token': doc['session_token'], 'question_id': cursor['question_id'], 'step': cursor['step'],
    })
    assert response.status_code == 200, response.json
    assert 'Сохрани будущее время.' in str(response.json)
    assert 'lighthouse' in str(response.json)


@pytest.mark.parametrize('authored_scope', ['learning_steps', 'guided_key'])
def test_web_translation_does_not_offer_dispute_for_unsupported_authoring(
    quiz_family_lesson, authenticated_client, db_session, authored_scope: str,
) -> None:
    lesson = quiz_family_lesson('translation', [])
    item = {'russian': 'Я дома.', 'english': 'I am at home.'}
    lesson.content = {
        'mode': 'guided', 'items': [{**item, 'guided_key': 'home'}] if authored_scope == 'guided_key' else [item],
        **({'learning_steps': [{'title': 'Дом'}]} if authored_scope == 'learning_steps' else {}),
    }
    db_session.flush()
    doc = practice(authenticated_client, lesson, 'mode=course&weighted=1&translation_help=1')
    assert doc['questions']
    assert all(not question.get('web_translation_dispute') for question in doc['questions'])


def test_objective_web_translation_dispute_credits_the_confirmed_attempt(
    quiz_family_lesson, authenticated_client, db_session, second_user,
) -> None:
    from app.achievements.models import StreakEvent
    from app.curriculum.answer_disputes import DISPUTABLE_LESSON_TYPES, AnswerDispute, AnswerDisputeReport
    from app.curriculum.answer_review_editor import editor_decide, editor_preview, editor_version
    from app.curriculum.translation_disputes import grade_item

    client = authenticated_client
    lesson = quiz_family_lesson('translation', [])
    first = {'russian': 'Привет! Как тебя зовут?', 'english': 'Hi! What is your name?'}
    second = {'russian': 'Доброе утро, учитель!', 'english': 'Good morning, teacher!'}
    lesson.content = {'mode': 'guided', 'items': [first, second]}
    db_session.flush()
    query = 'mode=course&weighted=1&translation_help=1'
    doc = practice(client, lesson, query)
    assert 'translation' not in DISPUTABLE_LESSON_TYPES
    assert doc['questions'][0]['web_translation_dispute'] is True
    assert grade_item({**first, 'alternatives': ['“Hi! What is your name?”']}, first['english'])['correct']
    url = f'/curriculum/api/lesson/{lesson.id}/practice/dispute?weighted=1'
    candidate = 'Hello! What is your name?'
    request_body = {'session_token': doc['session_token'], 'question_id': '0', 'answer': candidate}
    assert client.post(url, json=request_body).status_code in (400, 409)
    rejected = post_round(client, lesson, doc, doc['web_round'], candidate).json
    assert rejected['feedback']['correct'] is False
    assert client.post(url, json={**request_body, 'answer': 'Another answer.'}).status_code == 400
    assert client.post(url, json=request_body).json == {'success': True}
    assert client.post(url, json=request_body).json == {'success': True}
    case = AnswerDispute.query.filter_by(lesson_id=lesson.id).one()
    report = AnswerDisputeReport.query.filter_by(dispute_id=case.id).one()
    assert case.status == 'pending'
    assert report.course_web_answer == candidate

    checked = post_round(client, lesson, doc, rejected['round'], second['english']).json
    finished = post_round(client, lesson, doc, checked['round'], first['english']).json['round']['result']
    assert finished['score'] == 90
    assert finished['xp_awarded'] == 9
    ledger = StreakEvent.query.filter_by(user_id=report.user_id, event_type='xp_linear').filter(
        StreakEvent.details['source'].astext == 'linear_curriculum_quiz',
    )
    award = ledger.one()
    assert award.details['xp'] == 9
    assert award.details['submission_nonce'] == report.course_nonce
    assert LessonAttempt.query.filter_by(lesson_id=lesson.id, submission_nonce=report.course_nonce).count() == 1

    assert editor_preview(case, 'add', candidate)['accepts_report']
    with pytest.raises(ValueError, match='только отправленный'):
        editor_preview(case, 'replace', candidate)
    with pytest.raises(ValueError, match='только отправленный'):
        editor_preview(case, 'add', 'A different translation.')
    with pytest.raises(ValueError, match='Нет права'):
        editor_decide(case.id, second_user.id, editor_version(case), 'add', candidate)
    second_user.is_admin = True
    db_session.flush()
    editor_decide(case.id, second_user.id, editor_version(case), 'add', candidate)
    assert client.post(url, json=request_body).status_code == 409
    updated = practice(client, lesson, query)
    assert client.post(url, json={**request_body, 'session_token': updated['session_token']}).status_code == 400
    result = updated['web_round']['result']
    assert result['score'] == 100
    assert result['xp_awarded'] == 12
    assert result['web_weighted']['translation_help'] == {
        'independent_first': 2, 'assisted_first': 0, 'corrected': 0,
    }
    assert ledger.one().details['xp'] == 12
    assert LessonAttempt.query.filter_by(lesson_id=lesson.id).one().score == 100
    assert lesson.content['items'][0]['alternatives'] == [candidate]
