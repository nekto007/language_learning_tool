"""Shared helpers for premium tests."""
from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from app.admin.site_settings import set_site_setting
from app.auth.models import User
from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.utils.db import db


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


@pytest.fixture
def spine(db_session):
    """A1 (free when premium is on) then A2 (paid), two text lessons each."""
    levels = {}
    for code, order in (('A1', 0), ('A2', 1)):
        levels[code] = CEFRLevel.query.filter_by(code=code).first() or CEFRLevel(code=code, name=code, order=order)
    modules = []
    for code in ('A1', 'A2'):
        module = Module(level=levels[code], number=1, title=f'{code} module')
        for number in (1, 2):
            module.lessons.append(Lessons(number=number, order=number, title=f'{code} lesson {number}',
                                          type='text', content={'text': 'Sample lesson'}))
        modules.append(module)
    db_session.add_all(modules)
    db_session.flush()
    return modules


def complete(user, lesson):
    db.session.add(LessonProgress(user_id=user.id, lesson_id=lesson.id, status='completed', score=100,
                                  completed_at=datetime.now(UTC)))
    db.session.flush()
