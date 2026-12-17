"""Shared helpers for premium tests."""
from __future__ import annotations

import uuid

import pytest

from app.admin.site_settings import set_site_setting
from app.auth.models import User


def configure_premium(db_session, **values: str) -> None:
    """Write premium_* settings; keys are given without the prefix."""
    for key, value in values.items():
        set_site_setting(f'premium_{key}', value)
    db_session.commit()


@pytest.fixture
def premium_on(db_session):
    """Premium switched on with A0/A1 free and nothing else changed."""
    configure_premium(db_session, enabled='true', free_levels='A0,A1')
    return db_session


@pytest.fixture
def learner(db_session):
    token = uuid.uuid4().hex[:8]
    user = User(username=f'prem_{token}', email=f'prem_{token}@example.com', active=True,
                onboarding_completed=True)
    user.set_password('testpass123')
    db_session.add(user)
    db_session.commit()
    return user


def login(app, client, user) -> None:
    with client.session_transaction() as session:
        session['_user_id'] = user.get_id()
        session['_fresh'] = True
