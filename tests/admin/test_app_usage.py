from datetime import UTC, datetime, timedelta
from uuid import uuid4

from bs4 import BeautifulSoup
import pytest

from app.admin.services.overview_service import overview_app_usage
from app.admin.services.user_management_service import UserManagementService
from app.api.app_usage import NativeAppUsage
from app.auth.models import User
from app.reminders.segments import select_recipients, validate_filters


def test_segments_admin_list_and_overview_distinguish_platforms_from_people(db_session, admin_client):
    now = datetime.now(UTC)
    date = now.replace(tzinfo=None)
    prefix = f'usage_{uuid4().hex[:8]}'
    learners = []
    for label in ('both', 'lapsed', 'unknown'):
        user = User(username=f'{prefix}_{label}', email=f'{label}.{prefix}@example.invalid',
                    active=True, onboarding_completed=True, onboarding_level='C1',
                    notify_email_reminders=True, email_opted_out=False, created_at=date - timedelta(days=40))
        user.set_password('disposable-test-password')
        db_session.add(user)
        learners.append(user)
    db_session.flush()
    both, lapsed, unknown = learners
    before = overview_app_usage(now)
    for user, platform, days in ((both, 'native_ios', 0), (both, 'native_android', 6), (lapsed, 'native_ios', 8)):
        db_session.add(NativeAppUsage(user_id=user.id, platform=platform, first_seen_at=date - timedelta(days=12),
                                     last_seen_at=date - timedelta(days=days), app_version='42'))
    db_session.flush()
    assert overview_app_usage(now) == {key: count + (2 if key == 'total' else 1)
                                       for key, count in before.items()}

    expected = {'yes': {both.id, lapsed.id}, 'no': {unknown.id}, '': {both.id, lapsed.id, unknown.id}}
    for key, user_ids in expected.items():
        criteria = validate_filters({'app_usage': key, 'level': 'C1'})
        _, recipients = select_recipients(criteria, 'email', now)
        assert ({user.id for user, channels in recipients} & {user.id for user in learners}) == user_ids
        query = UserManagementService.filter_users(User.query, search=prefix, app_usage=key)
        assert {user.id for user in query} == user_ids
    with pytest.raises(ValueError):
        validate_filters({'app_usage': 'installed'})

    response = admin_client.get('/admin/?tab=overview')
    assert response.status_code == 200
    soup = BeautifulSoup(response.data, 'html.parser')
    for key, n in overview_app_usage().items():
        assert soup.select_one(f'[data-app-usage="{key}"]').get_text() == str(n)

    response = admin_client.get(f'/admin/users/{both.id}')
    assert response.status_code == 200
    for value in ('Приложение', 'iOS', 'Android', 'версия 42', 'впервые', 'последний раз'):
        assert value in response.get_data(as_text=True)
    response = admin_client.get(f'/admin/users/{unknown.id}')
    assert 'Приложение: не замечено' in response.get_data(as_text=True)
    response = admin_client.get(f'/admin/users?search={prefix}&app_usage=no')
    assert unknown.username in response.get_data(as_text=True)
    assert both.username not in response.get_data(as_text=True)
    assert 'app_usage=no' in response.get_data(as_text=True)
