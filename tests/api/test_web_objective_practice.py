"""Cookie transport shares native scoring and retains browser CSRF protection."""
# ruff: noqa: F401,F811 -- imported pytest fixtures are discovered by name.

import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tests.api.test_quiz_corrections import course, native_app


def cookie_client(course):
    from app.utils.db import db
    from flask import g

    user, _, lesson, _, _ = course
    user.onboarding_completed = True
    db.session.commit()
    client = course[3]
    with client.session_transaction() as session:
        session["_user_id"] = user.get_id()
        session["_fresh"] = True
    g.pop("_login_user", None)
    return client, lesson


def test_web_page_uses_shared_document_and_csrf_protected_feedback(course):
    client, lesson = cookie_client(course)
    page = client.get(f"/learn/{lesson.id}/")
    assert page.status_code == 200, page.location
    assert b"guided-practice.js" in page.data
    # Translation IDs can contain this phrase, but the page and the public
    # document must not include the answer key or the actual text answer.
    answer_key = rb"""(?<![\w-])["']?correct_answer["']?\s*:"""
    assert re.search(answer_key, page.data) is None
    assert b"She goes to school." not in page.data
    csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', page.text).group(1)
    endpoint = f"/curriculum/api/lesson/{lesson.id}/practice"
    response = client.get(endpoint)
    assert response.status_code == 200, response.json
    assert response.headers["Cache-Control"] == "private, no-store"
    doc = response.json["lesson"]
    assert re.search(answer_key, response.data) is None
    assert b"She goes to school." not in response.data
    assert response.json["account_id"] == str(course[0].id)
    assert doc["quiz_phase"] == "first"
    assert [question["input"] for question in doc["questions"]] == ["text", "choice"]
    body = {"session_token": doc["session_token"], "question_id": "0", "answer": "wrong"}
    assert client.post(endpoint + "/check", json=body).status_code == 400
    checked = client.post(endpoint + "/check", json=body, headers={"X-CSRFToken": csrf})
    assert checked.status_code == 200 and not checked.json["feedback"]["correct"], checked.json
    result = client.post(
        endpoint + "/submit",
        json={"session_token": doc["session_token"], "answers": {"0": "wrong", "1": "1"}},
        headers={"X-CSRFToken": csrf},
    )
    assert result.status_code == 200 and result.json["correction_pending"], result.json
    assert result.json["feedback"][1]["answer"] == "are"
    correction = client.get(endpoint).json["lesson"]
    assert correction["quiz_phase"] == "correction"
    assert client.get(f"/api/native/lessons/{lesson.id}").status_code == 401


def test_bookmarked_type_route_leads_to_shared_practice_without_progress_write(course):
    from app.curriculum.models import LessonProgress

    client, lesson = cookie_client(course)
    r = client.get(f"/curriculum/lesson/{lesson.id}?from=linear_plan")
    assert r.status_code == 302 and f"/learn/{lesson.id}/?from=linear_plan" in r.location
    assert LessonProgress.query.filter_by(user_id=course[0].id, lesson_id=lesson.id).first() is None


def test_dictation_round_keeps_gap_history_and_reveals_transcript_only_on_completion(
    course: tuple[Any, ...],
) -> None:
    from flask import g

    from app.curriculum.models import LessonAttempt
    from app.utils.db import db

    client, lesson = cookie_client(course)
    lesson.type = 'dictation'
    transcript = 'Hello! My name is Anna. I am from Russia. Nice to meet you. This is my friend.'
    lesson.content = {
        'gap_text': 'Hello! My {0} is Anna. I {1} from Russia. Nice to {2} you. This is my {3}.',
        'transcript': transcript,
        'gaps': [{'answer': answer} for answer in ('name', 'am', 'meet', 'friend')],
    }
    db.session.commit()
    g.pop('csrf_token', None)
    page = client.get(f'/learn/{lesson.id}/')
    csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', page.text).group(1)
    headers = {'X-CSRFToken': csrf}
    endpoint = f'/curriculum/api/lesson/{lesson.id}/practice'
    query = '?mode=course&weighted=1'
    document = client.get(endpoint + query).json['lesson']
    assert transcript not in page.text and transcript not in str(document)
    cursor = document['web_round']
    assert cursor['dictation_answers'] == {}

    def check(answer: str, view: dict) -> dict:
        response = client.post(endpoint + '/round-check', headers=headers, json={
            'session_token': document['session_token'], 'question_id': view['question_id'],
            'step': view['step'], 'answer': answer,
        })
        assert response.status_code == 200, response.json
        return response.json['round']

    for answer in (' NAME ', 'am', 'meet', 'frend'):
        cursor = check(answer, cursor)
        assert cursor['result'] is None
    assert cursor['phase'] == 'correction' and cursor['first_correct'] == 3
    assert cursor['question_id'] == '3'
    resumed = client.get(endpoint + query + '&round=' + cursor['id']).json['lesson']['web_round']
    assert resumed['dictation_answers']['3'] == {'answer': 'frend', 'correct': False, 'expected': 'friend'}
    assert LessonAttempt.query.filter_by(lesson_id=lesson.id).count() == 0

    done = check('friend', resumed)['result']
    assert done['score'] == 95 and done['dictation_text'] == transcript
    assert [item['web_resolution']['rank'] for item in done['feedback']] == [1, 1, 1, 2]
    assert LessonAttempt.query.filter_by(lesson_id=lesson.id).count() == 1


def test_typed_bookmark_preserves_query_and_reaches_the_canonical_page(course: tuple[Any, ...]) -> None:
    client, lesson = cookie_client(course)
    query = '?retry=true&tag=a&tag=b'
    old_path = f'/curriculum/lesson/{lesson.id}/grammar'
    response = client.get(old_path + query, follow_redirects=True)
    assert response.status_code == 200 and b'guided-practice.js' in response.data
    redirect_response, = response.history
    assert redirect_response.location == f'/learn/{lesson.id}/' + query


def test_opening_plan_lesson_with_an_old_saved_address_does_not_loop(
    course: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, lesson = cookie_client(course)
    query = '?from=linear_plan&slot=curriculum'
    monkeypatch.setattr('app.daily_plan.plan.get_daily_plan', lambda *_: {
        'required': [{
            'id': f'curriculum:{lesson.id}', 'kind': 'curriculum',
            'url': f'/curriculum/lesson/{lesson.id}/grammar' + query,
            'data': {'lesson_id': lesson.id},
        }],
    })
    response = client.get(f'/learn/{lesson.id}/' + query)
    assert response.status_code == 200 and b'guided-practice.js' in response.data


def test_started_browser_draft_stays_in_compatible_editor(course):
    from app.curriculum.models import LessonProgress
    from app.curriculum.routes.guided_practice import uses_legacy_practice
    from app.utils.db import db
    from flask_login import login_user

    user, _, lesson, client, _ = course
    saved = {"answers": {"0": "old browser input"}}
    progress = LessonProgress(user_id=user.id, lesson_id=lesson.id, status="in_progress", data=saved)
    db.session.add(progress)
    db.session.commit()
    with client.application.test_request_context(f"/learn/{lesson.id}/"):
        login_user(user)
        assert uses_legacy_practice(lesson)
        progress.data = {**saved, "_native_submission": {"nonce": "same-engine"}}
        assert not uses_legacy_practice(lesson)
    assert progress.data["answers"] == saved["answers"]


@pytest.mark.parametrize('plan_entry', [False, True], ids=['course', 'plan'])
def test_legacy_sentence_completion_opens_its_saved_result(
    course: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch, plan_entry: bool,
) -> None:
    from app.achievements.models import StreakEvent, UserStatistics
    from app.curriculum.models import LessonAttempt, LessonProgress, Lessons
    from app.curriculum.web_practice_round import WebPracticeRound
    from app.utils.db import db

    client, lesson = cookie_client(course)
    user = course[0]
    lesson.type = 'sentence_completion'
    lesson.content = {'items': [{'prompt': 'The door is', 'answer': 'open'}]}
    following = Lessons(module_id=lesson.module_id, number=2, title='The next available lesson',
                        type='sentence_completion', content=lesson.content)
    db.session.add(following)
    completed_at = datetime.now(UTC) - timedelta(days=180)
    progress = LessonProgress(user_id=user.id, lesson_id=lesson.id, status='completed', data={},
                              score=100, best_score=100, last_score=100, completed_at=completed_at)
    db.session.add(progress)
    db.session.flush()
    db.session.add(LessonAttempt(user_id=user.id, lesson_id=lesson.id, lesson_progress_id=progress.id,
                                 attempt_number=1, score=100, passed=True, completed_at=completed_at))
    db.session.commit()
    last_activity = progress.last_activity
    next_url = '/study/cards?source=linear_plan&from=linear_plan&slot=srs'
    required = [
        {'id': 'curriculum:test', 'kind': 'curriculum', 'completed': True, 'data': {'lesson_id': lesson.id}},
        {'id': 'srs:global', 'kind': 'srs', 'url': next_url, 'title': 'The next plan activity'},
    ]
    monkeypatch.setattr('app.daily_plan.plan.get_daily_plan', lambda *_: {'mode': 'unified', 'required': required})
    path = f'/learn/{lesson.id}/'
    if plan_entry:
        path += '?from=linear_plan&slot=curriculum'
    for _ in range(2):
        result = client.get(path)
        assert result.status_code == 200
        assert result.cache_control.private and result.cache_control.no_store
        assert 'aria-label="Итоговый результат: 100%"' in result.text
        assert 'id="confirmed-lesson-result"' in result.text
        assert 'Пройти урок ещё раз' in result.text and 'retry=true' in result.text
        assert ('data-plan-cta="next-slot"' if plan_entry else 'data-standalone-cta="back-to-lessons"') in result.text
        assert ('The next plan activity' if plan_entry else 'The next available lesson') in result.text
        assert 'guided-practice.js' not in result.text and 'data-practice-loading' not in result.text
    if plan_entry:
        next_slot = required.pop()
        saved = client.get(path)
        assert saved.status_code == 200
        assert 'id="confirmed-lesson-result"' in saved.text
        assert 'data-plan-cta="next-slot"' not in saved.text
        assert 'class="lesson-result__primary"' in saved.text
        assert 'data-plan-cta="dashboard">К плану дня</a>' in saved.text
        required.append(next_slot)
    retry = client.get(path + ('&' if plan_entry else '?') + 'retry=true')
    assert retry.status_code == 200 and 'guided-practice.js' in retry.text
    assert 'aria-label="Итоговый результат: 100%"' not in retry.text
    db.session.refresh(progress)
    assert progress.status == 'completed' and progress.last_activity == last_activity and progress.data == {}
    assert LessonAttempt.query.filter_by(user_id=user.id, lesson_id=lesson.id).count() == 1
    assert WebPracticeRound.query.filter_by(user_id=user.id, lesson_id=lesson.id).count() == 0
    assert not UserStatistics.query.filter_by(user_id=user.id).first()
    assert StreakEvent.query.filter_by(user_id=user.id).count() == 0
