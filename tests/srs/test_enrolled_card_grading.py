"""Cards scheduled without a grade must not be refused by the new-card limit.

Vocabulary self-assessment (``enroll_vocabulary``) and «Уже знаю» put cards
straight into LEARNING/REVIEW with ``first_reviewed`` left empty. The SRS queue
serves them as due cards, outside the new-card budget; the grade endpoint used
to key «is new» on ``first_reviewed is None`` alone and answered 429
``daily_limit_exceeded`` — the card was never counted and the plan's SRS slot
could not close.
"""
import logging
import uuid
from datetime import datetime, timedelta, timezone, UTC
from types import SimpleNamespace

from app.auth.models import User
from app.srs.counting import count_new_cards_today, count_reviews_today, is_unseen_card
from app.study.models import StudySettings, UserCardDirection, UserWord
from app.utils.db import db
from app.utils.time_utils import day_to_naive_utc
from app.words.models import CollectionWords


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _setup(db_session, *, new_per_day: int = 0):
    user = User(username=f'enr_{uuid.uuid4().hex[:10]}', email=f'enr_{uuid.uuid4().hex[:10]}@example.com',
                active=True, onboarding_completed=True)
    user.set_password('secret123')
    db_session.add(user)
    db_session.commit()
    settings = StudySettings(user_id=user.id)
    settings.new_words_per_day = new_per_day
    settings.reviews_per_day = 20
    db_session.add(settings)
    db_session.commit()
    return user


def _card(db_session, user, *, state: str) -> CollectionWords:
    word = CollectionWords(english_word=f'enr_{uuid.uuid4().hex[:10]}',
                           russian_word=f'слово_{uuid.uuid4().hex[:6]}', level='A1')
    db_session.add(word)
    db_session.flush()
    user_word = UserWord(user_id=user.id, word_id=word.id)
    user_word.status = state
    db_session.add(user_word)
    db_session.flush()
    for way in ('eng-rus', 'rus-eng'):
        card = UserCardDirection(user_word_id=user_word.id, direction=way, source='lesson_vocab')
        card.state = state  # what enroll_vocabulary writes: scheduled, never graded
        card.next_review = _now() - timedelta(hours=1)
        db_session.add(card)
    db_session.commit()
    return word


def _login(client, user):
    with client.session_transaction() as sess:
        sess['_user_id'] = user.get_id()
        sess['_fresh'] = True


def test_is_unseen_card():
    assert is_unseen_card(None)
    assert is_unseen_card(SimpleNamespace(state='new', first_reviewed=None))
    assert is_unseen_card(SimpleNamespace(state=None, first_reviewed=None))
    assert not is_unseen_card(SimpleNamespace(state='learning', first_reviewed=None))
    assert not is_unseen_card(SimpleNamespace(state='review', first_reviewed=None))
    assert not is_unseen_card(SimpleNamespace(state='new', first_reviewed=_now()))


def test_enrolled_card_is_served_and_graded_with_zero_new_budget(client, db_session):
    user = _setup(db_session, new_per_day=0)
    word = _card(db_session, user, state='learning')
    _login(client, user)

    queue = client.get('/study/api/get-study-items?source=linear_plan&from=linear_plan&slot=srs').get_json()
    assert any(item['word_id'] == word.id for item in queue['items'])

    response = client.post('/study/api/update-study-item',
                           json={'word_id': word.id, 'direction': 'eng-rus', 'quality': 3})
    assert response.status_code == 200, response.get_json()
    assert response.get_json()['success'] is True


def test_first_grade_of_enrolled_card_counts_as_review_not_new(client, db_session):
    user = _setup(db_session, new_per_day=5)
    word = _card(db_session, user, state='review')
    _login(client, user)

    response = client.post('/study/api/update-study-item',
                           json={'word_id': word.id, 'direction': 'eng-rus', 'quality': 3})
    assert response.status_code == 200, response.get_json()

    card = (UserCardDirection.query.join(UserWord)
            .filter(UserWord.user_id == user.id, UserCardDirection.direction == 'eng-rus').one())
    assert card.first_reviewed == day_to_naive_utc(user.id, db, days_ahead=-1)
    assert count_new_cards_today(user.id, db) == 0
    assert count_reviews_today(user.id, db) == 1


def test_genuinely_new_card_is_still_limited_and_logged(client, db_session, caplog):
    user = _setup(db_session, new_per_day=0)
    word = _card(db_session, user, state='new')
    _login(client, user)

    with caplog.at_level(logging.WARNING, logger='app.study.api_routes'):
        response = client.post('/study/api/update-study-item',
                               json={'word_id': word.id, 'direction': 'eng-rus', 'quality': 3})

    assert response.status_code == 429
    assert response.get_json()['error'] == 'daily_limit_exceeded'
    record = next(r.getMessage() for r in caplog.records if 'srs_grade_rejected' in r.getMessage())
    assert 'reason=daily_limit_exceeded' in record
    assert f'user={user.id}' in record and f'word={word.id}' in record
    assert 'card_state=new' in record and 'new_limit=0' in record


def test_new_card_first_grade_still_spends_todays_budget(client, db_session):
    user = _setup(db_session, new_per_day=5)
    word = _card(db_session, user, state='new')
    _login(client, user)

    response = client.post('/study/api/update-study-item',
                           json={'word_id': word.id, 'direction': 'eng-rus', 'quality': 3})
    assert response.status_code == 200, response.get_json()
    assert count_new_cards_today(user.id, db) == 1
