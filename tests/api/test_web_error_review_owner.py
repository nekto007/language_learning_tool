"""The web error-review page must accept the documents its own server sends.

``guided-practice.js`` binds every opened document to the page's account
(``examDocumentOwner``: ``String(value.account_id) !== root.dataset.account``
raises ``access_denied`` — «Аккаунт изменился. Открой план заново.»). The
web error-review transport returned the shared native activity document,
which carries no ``account_id``, so the bonus error review locked itself on
every open for every learner.
"""

import re
from uuid import uuid4

from flask import g

from app.daily_plan.linear.errors import log_course_review
from app.utils.db import db
from tests.api.test_quiz_corrections import course, native_app  # noqa: F401
from tests.api.test_web_objective_practice import cookie_client


def _open_page(course):
    user, _, lesson, _, _ = course
    row = {'type': 'fill_blank', 'question': 'I ___ here.', 'answer': 'am'}
    lesson.content = {'exercises': [row]}
    log_course_review(lesson, user.id, [row], [{'correct': False}], db)
    db.session.commit()
    client, _ = cookie_client(course)
    # The URL the daily plan's optional error_review item links to.
    page = client.get('/learn/error-review/?from=linear_plan&slot=error_review')
    assert page.status_code == 200
    assert b'data-error-review="true"' in page.data
    g.pop('csrf_token', None)
    g.pop('_login_user', None)
    marker = re.search(r'<meta name="llt-account-id" content="([^"]+)"', page.text).group(1)
    page_account = re.search(r'<main id="guided-practice"[^>]*data-account="([^"]+)"', page.text).group(1)
    csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', page.text).group(1)
    request_id = re.search(r'data-request-id="([^"]+)"', page.text).group(1)
    assert marker == page_account == str(user.id)
    # Exactly what account-bound-requests.js + guided-practice.js send.
    headers = {'X-CSRFToken': csrf, 'X-LLT-Account-ID': marker, 'Origin': 'http://localhost',
               'Sec-Fetch-Site': 'same-origin'}
    return client, headers, page_account, request_id


def test_web_error_review_documents_are_bound_to_the_page_account(course):
    client, headers, page_account, request_id = _open_page(course)

    started = client.post('/learn/error-review/start', headers=headers,
                          json={'item_id': 'error_review:global', 'request_id': request_id})
    assert started.status_code == 200, started.json
    assert 'X-LLT-Account-Changed' not in started.headers
    assert started.headers['Cache-Control'] == 'private, no-store'
    # The page script's owner check on the opened document.
    assert str(started.json.get('account_id')) == page_account
    token = started.json['lesson']['session_token']

    checked = client.post('/learn/error-review/check', headers=headers,
                          json={'session_token': token, 'question_id': '0', 'answer': 'am'})
    assert checked.status_code == 200, checked.json
    assert checked.json['feedback']['correct'] is True
    submitted = client.post('/learn/error-review/submit', headers=headers,
                            json={'session_token': token, 'answers': {'0': 'am'}})
    assert submitted.status_code == 200, submitted.json
    assert str(submitted.json.get('account_id')) == page_account


def test_web_error_review_errors_stay_unstamped_and_private(course):
    client, headers, _, _ = _open_page(course)
    response = client.post('/learn/error-review/start', headers=headers,
                           json={'item_id': 'error_review:global', 'request_id': 'short'})
    assert response.status_code == 400
    assert response.json == {'success': False, 'error': 'invalid_input'}


def test_native_error_review_document_shape_is_unchanged(course):
    _, headers, _, client, _ = course
    user = course[0]
    lesson = course[2]
    row = {'type': 'fill_blank', 'question': 'I ___ here.', 'answer': 'am'}
    lesson.content = {'exercises': [row]}
    log_course_review(lesson, user.id, [row], [{'correct': False}], db)
    db.session.commit()
    g.pop('_login_user', None)
    response = client.post('/api/native/activities/error_review/start', headers=headers,
                           json={'item_id': 'error_review:global', 'request_id': str(uuid4())})
    assert response.status_code == 200, response.json
    assert 'account_id' not in response.json
