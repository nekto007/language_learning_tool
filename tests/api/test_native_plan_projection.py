"""Native clients see an opt-in plan kind only when they declare support for it.

iOS build 31 has no ``living_english`` kind: the card was a dead end and the
challenge behind it stayed locked for the day. Old builds never send
``?supports=``, so they never get the item; the web plan is unchanged.
"""
from __future__ import annotations

import pytest
from flask_jwt_extended import create_access_token

from app.api.native_plan import OPT_IN_KINDS, project_native_plan

PLAN = {
    'mode': 'unified',
    'required': [{'id': 'curriculum:lesson:1', 'kind': 'curriculum', 'completed': False,
                  'title': 'L', 'eta_minutes': 5}],
    'optional': [
        {'id': 'living_english:le-chat', 'kind': 'living_english', 'completed': False,
         'title': 'Живой английский', 'eta_minutes': 4},
        {'id': 'challenge:1', 'kind': 'challenge', 'completed': False,
         'title': 'Челлендж', 'eta_minutes': 5},
    ],
    'setup': [],
    '_plan_meta': {'effective_mode': 'unified', 'user_id': 0},
}


def _kinds(plan):
    return [item['kind'] for item in plan['required'] + plan['optional']]


def _bearer(app, user):
    with app.app_context():
        token = create_access_token(
            identity=str(user.id), additional_claims={'auth_version': user.auth_version()},
        )
    return {'Authorization': f'Bearer {token}'}


class TestProjection:
    def test_living_english_is_opt_in(self):
        assert 'living_english' in OPT_IN_KINDS

    def test_bearer_without_capability_drops_the_item(self, app):
        with app.test_request_context(headers={'Authorization': 'Bearer x'}):
            assert _kinds(project_native_plan(PLAN)) == ['curriculum', 'challenge']

    def test_bearer_with_capability_keeps_it(self, app):
        with app.test_request_context('/?supports=living_english', headers={'Authorization': 'Bearer x'}):
            assert _kinds(project_native_plan(PLAN)) == ['curriculum', 'living_english', 'challenge']

    def test_capability_list_is_comma_separated(self, app):
        with app.test_request_context('/?supports=foo, living_english', headers={'Authorization': 'Bearer x'}):
            assert 'living_english' in _kinds(project_native_plan(PLAN))

    def test_web_request_is_unchanged(self, app):
        with app.test_request_context('/'):
            assert project_native_plan(PLAN) is PLAN


@pytest.fixture
def stub_plan(monkeypatch):
    import copy

    import app.daily_plan.service as service

    def fake(user_id, tz=None):
        plan = copy.deepcopy(PLAN)
        plan['_plan_meta']['user_id'] = user_id
        return plan

    monkeypatch.setattr(service, 'get_daily_plan_unified', fake)


class TestEndpoints:
    @pytest.mark.parametrize('path', ['/api/daily-status', '/api/daily-plan'])
    def test_old_native_client_never_sees_the_item(self, app, client, test_user, stub_plan, path):
        response = client.get(path, headers=_bearer(app, test_user))
        assert response.status_code == 200, response.get_json()
        body = response.get_json()
        plan = body['plan'] if path == '/api/daily-status' else body
        assert 'living_english' not in [item['kind'] for item in plan['optional']]
        assert [item['kind'] for item in plan['optional']] == ['challenge']

    @pytest.mark.parametrize('path', ['/api/daily-status', '/api/daily-plan'])
    def test_capable_native_client_sees_it(self, app, client, test_user, stub_plan, path):
        response = client.get(f'{path}?supports=living_english', headers=_bearer(app, test_user))
        assert response.status_code == 200, response.get_json()
        body = response.get_json()
        plan = body['plan'] if path == '/api/daily-status' else body
        assert [item['kind'] for item in plan['optional']] == ['living_english', 'challenge']

    def test_web_plan_keeps_it(self, authenticated_client, stub_plan):
        body = authenticated_client.get('/api/daily-status').get_json()
        assert [item['kind'] for item in body['plan']['optional']] == ['living_english', 'challenge']


class TestActivityGuard:
    def test_hidden_item_does_not_lock_the_item_behind_it(self, app, test_user, stub_plan, monkeypatch):
        """``_guard`` picks the first open optional item from the projected plan."""
        import app.api.native_activities as activities
        import app.telegram.queries as queries
        import app.achievements.streak_service as streak_service

        monkeypatch.setattr(queries, 'get_daily_summary', lambda *a, **k: {})
        monkeypatch.setattr(
            streak_service, 'compute_plan_steps',
            lambda plan, summary: ({'curriculum:lesson:1': True}, 1, 1, 1),
        )
        with app.test_request_context(headers={'Authorization': 'Bearer x'}):
            from flask import g
            g._login_user = test_user
            try:
                item = activities._guard('challenge', 'challenge:1')
            finally:
                g.pop('_login_user', None)
        assert item['id'] == 'challenge:1'
