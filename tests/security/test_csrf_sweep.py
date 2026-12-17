"""CSRF regression guard (finding of 2026-09-01).

Layers:

1. ``test_exempt_views_allowlist`` -- the static set of ``@csrf.exempt`` views
   must equal ``CSRF_EXEMPT_ALLOWLIST``. A new exemption fails here until it is
   listed together with its reason.
2. ``test_no_mutating_handler_runs_without_token`` -- dynamic sweep: with
   ``WTF_CSRF_ENABLED`` forced on, every POST/PUT/PATCH/DELETE rule is hit by a
   cookie-authenticated user without a token; every handler that still runs
   must be one the sweep may reach. Catches what the static check cannot see
   (blueprint-level exemptions, before_request short-circuits, and an
   allowlisted endpoint whose own manual check silently stopped working).
3. ``test_remember_cookie_alone_cannot_mutate`` -- the cross-site path: session
   cookie gone, only ``remember_token`` left (Flask-Login ships it without
   SameSite unless ``REMEMBER_COOKIE_SAMESITE`` is set). A formerly exempt
   endpoint must be blocked, and the cookie itself must be SameSite=Lax.
4. ``test_reading_session_end_validates_body_token`` -- the beacon endpoint is
   exempt at the framework level (sendBeacon cannot set headers) and validates
   ``csrf_token`` from the body itself.

Testing trap: the session-scoped ``app`` fixture keeps an app context pushed,
so the test client reuses it and ``flask.g`` -- including Flask-Login's
``g._login_user`` -- survives between requests. A client that deleted all its
cookies still looks logged in unless ``_clear_stale_g()`` runs first.
"""
import inspect
import json
import re

import pytest

MUTATING = ('POST', 'PUT', 'PATCH', 'DELETE')

# module.function -> why the framework-level CSRF check is skipped there.
CSRF_EXEMPT_ALLOWLIST = {
    'app.onboarding.placement_routes.native_dismiss': 'JWT-only placement; cookie auth rejected',
    'app.onboarding.placement_routes.native_start': 'JWT-only placement; cookie auth rejected',
    'app.onboarding.placement_routes.native_answer': 'JWT-only placement; cookie auth rejected',
    'app.onboarding.placement_routes.native_draft': 'JWT-only placement; cookie auth rejected',
    'app.onboarding.placement_routes.native_apply': 'JWT-only placement; cookie auth rejected',
    'app.onboarding.placement_routes.native_abandon': 'JWT-only placement; cookie auth rejected',
    'app.family.routes.invite': 'Bearer-only; invitation bound to a nominated existing child account',
    'app.family.routes.accept': 'Bearer-only plus explicit consent and a single-use account-bound code',
    'app.family.routes.remove': 'Bearer-only; only either linked account can revoke access',
    'app.family.routes.child_session': 'Bearer-only parent; live confirmed relationship required for limited child tokens',

    'app.api.mobile_account.deletion_start': 'Bearer-only identity verification; browser cookies rejected',
    'app.api.mobile_account.deletion_confirm': 'Bearer-only plus email/password proof; creates request, never deletes',
    'app.api.mobile_account.deletion_cancel': 'Bearer-only; only own pending request can be cancelled',
    'app.api.mobile_account.deletion_status': 'Opaque HMAC receipt required; read-only status, no cookie authentication',

    'app.api.native_translation.reader_lexicon': 'JWT-only; cookie authentication rejected',
    'app.api.native_push.update_push_settings': 'JWT-only; cookie authentication rejected',
    'app.api.native_push.register_push_device': 'JWT-only; cookie authentication rejected',
    'app.api.native_push.test_push': 'JWT-only; cookie authentication rejected',
    'app.api.native_push.revoke_push_device': 'Independent random installation secret required; no cookie-authorized mutation',
    'app.api.mobile_auth.register_start': 'Native auth proof endpoint; no browser session login or cookie-authorized mutation',
    'app.api.mobile_auth.register_verify': 'Native auth proof endpoint; no browser session login or cookie-authorized mutation',
    'app.api.mobile_auth.password_start': 'Native auth proof endpoint; no browser session login or cookie-authorized mutation',
    'app.api.mobile_auth.password_verify': 'Native auth proof endpoint; no browser session login or cookie-authorized mutation',
    'app.api.mobile_auth.resend_code': 'Native auth proof endpoint; no browser session login or cookie-authorized mutation',
    'app.api.mobile_social.social_start': 'Native auth proof endpoint; no browser session login or cookie-authorized mutation',
    'app.api.mobile_social.apple_complete': 'Native auth proof endpoint; no browser session login or cookie-authorized mutation',
    'app.api.mobile_social.social_exchange': 'Native auth proof endpoint; no browser session login or cookie-authorized mutation',
    'app.api.mobile_social.social_profile': 'Native auth proof endpoint; no browser session login or cookie-authorized mutation',
    'app.api.mobile_social.social_link': 'Native auth proof endpoint; no browser session login or cookie-authorized mutation',

    'app.api.native_reader.sync_reader_words': 'JWT-only; cookie authentication rejected',
    'app.api.native_controls.enroll_word': 'JWT-only; cookie authentication rejected',
    'app.api.native_controls.update_study_settings': 'JWT-only; cookie authentication rejected',
    'app.api.native_controls.respond_to_english_offer': 'JWT-only; cookie authentication rejected',
    'app.api.native_controls.pause_native': 'JWT-only; cookie authentication rejected',
    'app.api.native_controls.resume_native': 'JWT-only; cookie authentication rejected',

    'app.api.native_reading.select_book_native': 'JWT-only; cookie authentication rejected',
    'app.api.native_reading.save_reading_progress_native': 'JWT-only; cookie authentication rejected',
    'app.api.native_reading.start_reading_native': 'JWT-only; cookie authentication rejected',
    'app.api.native_reading.end_reading_native': 'JWT-only; cookie authentication rejected',
    'app.api.native_reading.check_book_access': 'Read-only JWT-only policy check; cookie authentication rejected',
    'app.api.native_lessons.review_native_translation': 'JWT-only; cookie authentication rejected',
    'app.api.native_cards.start_cards': 'JWT-only; cookie authentication rejected',
    'app.api.native_cards.grade_cards': 'JWT-only; cookie authentication rejected',
    'app.api.native_activities.start_activity': 'JWT-only; cookie authentication rejected',
    'app.api.native_activities.submit_activity': 'JWT-only; cookie authentication rejected',
    'app.api.native_activities.check_learning_answer': 'JWT-only read-only practice feedback; cookie authentication rejected',
    'app.api.native_lessons.check_native_learning_answer': 'JWT-only read-only practice feedback; cookie authentication rejected',
    'app.api.native_lessons.check_native_quiz_round': 'Bearer-only; validates the signed lesson round and current step before grading',
    'app.api.native_lessons.open_native_quiz_audio': 'Bearer-only; issues a playback receipt scoped to the signed current step',
    'app.api.native_lessons.save_native_quiz_draft': 'Bearer-only; validates ownership and the current step before writing the draft',
    'app.api.native_lessons.dispute_native_quiz_answer': 'Bearer-only; signed receipt must belong to that account and lesson',
    'app.api.native_activities.complete_grammar_theory': 'JWT-only explicit theory completion; cookie authentication rejected',
    'app.api.native_activities.living_english_add_to_study': 'JWT-only; set comes from the sealed run, cookie authentication rejected',

    'app.api.native_srs.start_srs': 'JWT-only; cookie authentication rejected',
    'app.api.native_srs.grade_srs': 'JWT-only; cookie authentication rejected',
    'app.api.native_lessons.submit_native_lesson': 'JWT-only: explicit verified Bearer header required, cookie auth rejected',
    'app.api.native_lessons.native_final_exam_edition': 'Bearer-only; start and resume require the owner’s signed exam token',
    'app.api.native_lessons.native_final_exam_submit': 'Bearer-only; signed exam session binds owner, lesson and submission',
    'app.api.native_lessons.native_final_exam_dispute': 'Bearer-only; dispute requires the owner’s original exam receipt',
    'app.api.native_lessons.native_final_exam_feedback': 'Bearer-only; feedback requires an exam receipt owned by the caller',
    'app.api.native_writing_reviews.create': 'Bearer-only; verified attempt ownership and explicit consent version required',
    'app.api.native_writing_reviews.read': 'Bearer-only; marks only the caller’s approved review notification',
    'app.health.health': 'unauthenticated liveness probe, GET only',
    'app.auth.routes.unsubscribe_one_click': (
        'RFC 8058 one-click POST from the mail provider: the per-user token in the URL is the '
        'credential and the only effect is an email opt-out'
    ),
    'app.telegram.routes.webhook': 'external caller (Telegram), gated by the webhook secret header',
    'app.api.auth.api_login': 'issues the JWT; no session exists yet to protect',
    'app.api.auth.refresh': 'refresh token travels in Authorization, no cookie auth involved',
    'app.books.api.reading_session_end': (
        'sendBeacon cannot set headers: validates csrf_token from the body itself '
        '(app.books.api._require_csrf_token)'
    ),
}

# Handlers the dynamic sweep may reach without a token: the allowlist minus
# reading_session_end, whose own check must fire.
SWEEP_MAY_REACH = {
    'app.onboarding.placement_routes.native_dismiss',
    'app.onboarding.placement_routes.native_start',
    'app.onboarding.placement_routes.native_answer',
    'app.onboarding.placement_routes.native_draft',
    'app.onboarding.placement_routes.native_apply',
    'app.onboarding.placement_routes.native_abandon',
    'app.family.routes.invite',
    'app.family.routes.accept',
    'app.family.routes.remove',
    'app.family.routes.child_session',

    'app.api.mobile_account.deletion_start',
    'app.api.mobile_account.deletion_confirm',
    'app.api.mobile_account.deletion_cancel',
    'app.api.mobile_account.deletion_status',

    'app.api.native_translation.reader_lexicon',
    'app.api.native_push.update_push_settings',
    'app.api.native_push.register_push_device',
    'app.api.native_push.test_push',
    'app.api.native_push.revoke_push_device',
    'app.api.mobile_auth.register_start',
    'app.api.mobile_auth.register_verify',
    'app.api.mobile_auth.password_start',
    'app.api.mobile_auth.password_verify',
    'app.api.mobile_auth.resend_code',
    'app.api.mobile_social.social_start',
    'app.api.mobile_social.apple_complete',
    'app.api.mobile_social.social_exchange',
    'app.api.mobile_social.social_profile',
    'app.api.mobile_social.social_link',

    'app.api.native_reader.sync_reader_words',
    'app.api.native_controls.enroll_word',
    'app.api.native_controls.update_study_settings',
    'app.api.native_controls.respond_to_english_offer',
    'app.api.native_controls.pause_native',
    'app.api.native_controls.resume_native',

    'app.api.native_reading.select_book_native',
    'app.api.native_reading.save_reading_progress_native',
    'app.api.native_reading.start_reading_native',
    'app.api.native_reading.end_reading_native',
    'app.api.native_reading.check_book_access',  # Bearer decorator returns 401 before the read-only handler.
    'app.api.native_lessons.review_native_translation',
    'app.api.native_cards.start_cards',
    'app.api.native_cards.grade_cards',
    'app.api.native_activities.start_activity',
    'app.api.native_activities.submit_activity',
    'app.api.native_activities.check_learning_answer',
    'app.api.native_lessons.check_native_learning_answer',
    'app.api.native_lessons.check_native_quiz_round',
    'app.api.native_lessons.open_native_quiz_audio',
    'app.api.native_lessons.save_native_quiz_draft',
    'app.api.native_lessons.dispute_native_quiz_answer',
    'app.api.native_activities.complete_grammar_theory',
    'app.api.native_activities.living_english_add_to_study',

    'app.api.native_srs.start_srs',
    'app.api.native_srs.grade_srs',
    'app.api.native_lessons.submit_native_lesson',
    'app.api.native_lessons.native_final_exam_edition',
    'app.api.native_lessons.native_final_exam_submit',
    'app.api.native_lessons.native_final_exam_dispute',
    'app.api.native_lessons.native_final_exam_feedback',
    'app.api.native_writing_reviews.create',
    'app.api.native_writing_reviews.read',
    'app.telegram.routes.webhook',
    'app.auth.routes.unsubscribe_one_click',
    'app.api.auth.api_login',
    'app.api.auth.refresh',
}

NO_SUCH_SESSION_ID = 10 ** 9


def _csrf_blocked(resp) -> bool:
    if resp.status_code != 400:
        return False
    data = resp.get_json(silent=True)
    return bool(isinstance(data, dict) and data.get('csrf_expired'))


def _exempt_key(app, endpoint: str) -> str:
    view = app.view_functions[endpoint]
    return f'{view.__module__}.{view.__name__}'


def _clear_stale_g() -> None:
    from flask import g, has_app_context
    if has_app_context():
        g.pop('_login_user', None)


def _fresh_token(client) -> str:
    resp = client.get('/csrf-token')
    assert resp.status_code == 200, resp.status_code
    return resp.get_json()['csrf_token']


@pytest.fixture
def csrf_on(app):
    old = app.config['WTF_CSRF_ENABLED']
    app.config['WTF_CSRF_ENABLED'] = True
    yield
    app.config['WTF_CSRF_ENABLED'] = old


def test_exempt_views_allowlist(app):
    from app import csrf
    assert not csrf._exempt_blueprints, 'blueprint-level CSRF exemptions are not allowed'
    extra = set(csrf._exempt_views) - set(CSRF_EXEMPT_ALLOWLIST)
    missing = set(CSRF_EXEMPT_ALLOWLIST) - set(csrf._exempt_views)
    assert not extra, f'new @csrf.exempt without an allowlist entry and reason: {sorted(extra)}'
    assert not missing, f'allowlisted view is no longer exempt, drop it here too: {sorted(missing)}'


def test_no_mutating_handler_runs_without_token(app, authenticated_client, csrf_on):
    reached = {}
    checked = 0
    for rule in sorted(app.url_map.iter_rules(), key=lambda r: r.rule):
        methods = sorted(m for m in (rule.methods or ()) if m in MUTATING)
        if not methods or rule.rule.startswith('/static'):
            continue
        # A placeholder of "1" produces a router 404 for an any() converter.
        path = re.sub(r'<any\(([^,)]+)[^)]*\):[^>]+>', r'\1', rule.rule)
        # Language-prefixed copies of public pages only match a real language prefix.
        path = re.sub(r'<url_lang:[^>]+>', 'en', path)
        path = re.sub(r'<(?:[^:>]+:)?[^>]+>', '1', path)
        for method in methods:
            checked += 1
            try:
                resp = authenticated_client.open(
                    path, method=method, headers={'Accept': 'application/json'},
                )
                status, blocked = resp.status_code, _csrf_blocked(resp)
            except Exception as exc:  # the handler ran and blew up: not blocked
                status, blocked = f'raised {type(exc).__name__}', False
            if not blocked:
                reached[(method, rule.rule)] = (_exempt_key(app, rule.endpoint), status)
    assert checked > 100, f'sweep saw only {checked} mutating rules, url_map looks wrong'
    offenders = {k: v for k, v in reached.items() if v[0] not in SWEEP_MAY_REACH}
    assert not offenders, (
        'handlers ran without a CSRF token for a cookie-authenticated user:\n'
        + '\n'.join(
            f'  {m} {rule} -> {key} ({status})'
            for (m, rule), (key, status) in sorted(offenders.items())
        )
    )


def test_exempt_bearer_views_reject_cookie_only_and_invalid_token(
    app, authenticated_client, csrf_on, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.utils import jwt_auth

    refresh = 'app.api.auth.refresh'
    expected = {key for key, reason in CSRF_EXEMPT_ALLOWLIST.items()
                if reason.startswith(('Bearer-only', 'JWT-only'))} | {refresh}
    adapter = app.url_map.bind('localhost')
    checked = set()

    def unexpected_execution() -> None:
        raise AssertionError('The request reached a Bearer-protected operation')

    # Keep routing and authorization real. Guard the innermost application
    # functions so even a failed regression cannot perform their operations.
    monkeypatch.setattr(jwt_auth, 'refresh_access_token', unexpected_execution)
    for rule in app.url_map.iter_rules():
        key = _exempt_key(app, rule.endpoint)
        if key not in expected:
            continue
        if key != refresh:
            view = inspect.unwrap(app.view_functions[rule.endpoint])
            monkeypatch.setattr(view, '__code__', unexpected_execution.__code__)
        path = re.sub(r'<(?:[^:>]+:)?[^>]+>', '1', rule.rule)
        for method in set(rule.methods or ()) & set(MUTATING):
            selected, _ = adapter.match(path, method=method, return_rule=True)
            assert selected is rule, f'{method} {rule.rule} selects {selected.endpoint}'
            for authorization in ({}, {'Authorization': 'Bearer invalid'}):
                _clear_stale_g()
                response = authenticated_client.open(
                    path, method=method, headers={'Accept': 'application/json', **authorization},
                )
                assert response.status_code == 401, (method, rule.rule, response.status_code)
                assert response.get_json()['success'] is False
            checked.add(key)

    assert checked == expected


def test_remember_cookie_alone_cannot_mutate(app, authenticated_client, csrf_on):
    client = authenticated_client
    with client.session_transaction() as sess:
        sess['_remember'] = 'set'  # Flask-Login issues remember_token on the next response
    assert client.get('/csrf-token').status_code == 200
    remember = client.get_cookie('remember_token')
    assert remember is not None, 'remember_token was not issued'
    assert remember.same_site == 'Lax', (
        'REMEMBER_COOKIE_SAMESITE must match SESSION_COOKIE_SAMESITE, otherwise a '
        'cross-site form POST from Firefox/Safari carries the login'
    )

    client.delete_cookie('session')
    _clear_stale_g()
    resp = client.post('/api/plan/resume', headers={'Accept': 'application/json'})
    assert _csrf_blocked(resp), resp.get_data(as_text=True)

    _clear_stale_g()
    resp = client.post(
        '/api/streak/repair', data={'x': '1'}, headers={'Accept': 'application/json'},
    )
    assert _csrf_blocked(resp), resp.get_data(as_text=True)


def test_reading_session_end_validates_body_token(authenticated_client, csrf_on):
    client = authenticated_client
    token = _fresh_token(client)
    url = '/api/books/reading-session/end'
    beacon = {'session_id': NO_SUCH_SESSION_ID, 'current_offset_pct': 0.5}
    plain = {'content_type': 'text/plain', 'headers': {'Accept': 'application/json'}}

    # text/plain is what sendBeacon sends; without a token it must be refused.
    resp = client.post(url, data=json.dumps(beacon), **plain)
    assert _csrf_blocked(resp), resp.get_data(as_text=True)

    # A bogus body token is refused too.
    resp = client.post(url, data=json.dumps({**beacon, 'csrf_token': 'nope'}), **plain)
    assert _csrf_blocked(resp), resp.get_data(as_text=True)

    # Token in the body (the beacon path) passes the gate: handler reached,
    # answers "no such session".
    resp = client.post(url, data=json.dumps({**beacon, 'csrf_token': token}), **plain)
    assert not _csrf_blocked(resp) and resp.status_code == 404, resp.get_data(as_text=True)

    # ...and so does the header (the fetch path).
    resp = client.post(url, json=beacon, headers={'X-CSRFToken': token})
    assert not _csrf_blocked(resp) and resp.status_code == 404, resp.get_data(as_text=True)
