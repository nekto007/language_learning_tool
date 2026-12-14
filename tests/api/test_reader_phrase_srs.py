"""Private reader phrases share the ordinary web plan, queue and grade ledger."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from flask import g

from app.achievements.models import UserStatistics
from app.books.models import Book, Chapter
from app.daily_plan.items.srs import build_srs_item
from app.srs.counting import count_due_cards, count_pending_new, count_resting_words, plan_srs_workload
from app.study.models import CardGradeEvent, NativeReaderVocabulary, ReaderPhrase, StudySession
from app.study.web_card_round import open_round
from app.utils.db import db
from tests.api.test_native_reader import enabled, learner  # noqa: F401
from tests.api.test_web_reader_selection import cookie_client, selection


def test_reader_phrase_srs_surfaces_grade_history_and_native_handoff(app, db_session, enabled, monkeypatch) -> None:
    user, bearer = learner(app)
    browser, csrf = cookie_client(app, user)
    book = Book(title='Synthetic phrase QA', author='Fixture', chapters_cnt=1, rights_status='public_domain', is_published=True)
    db.session.add(book)
    db.session.flush()
    chapter = Chapter(book_id=book.id, chap_num=1, title='Fixture', words=7,
                      text_raw='We set the table before dinner plans.')
    db.session.add(chapter)
    db.session.commit()

    endpoint = f'/words/reading-vocabulary/selection/{book.id}/1'
    payload = selection(chapter, 0, 'dinner plans') | {'translation': 'планы на ужин'}
    saved = browser.post(endpoint, json=payload, headers=csrf)
    assert saved.status_code == 200 and saved.json['undo_receipt']
    receipt = saved.json['undo_receipt']
    replay = browser.post(endpoint, json=payload, headers=csrf)
    assert replay.status_code == 200 and replay.json['already_added']
    phrase = ReaderPhrase.query.filter_by(user_id=user.id).one()
    assert phrase.directions.count() == 2 and count_pending_new(user.id, db) == 2
    assert {d.state for d in phrase.directions} == {'new'}
    assert db.session.get(NativeReaderVocabulary, user.id).payload['words']

    item = build_srs_item(user.id, db)
    assert item is not None and item.data['new_show'] == 2
    from app.daily_plan import service as plan_service

    unified = {'mode': 'unified', 'required': [item.to_dict()], 'optional': [], 'day_secured': False}
    monkeypatch.setattr(plan_service, 'get_daily_plan_unified', lambda *args, **kwargs: unified)

    for path in ('/dashboard', '/study/', '/study/cards?source=linear_plan&from=linear_plan&slot=srs',
                 '/api/daily-plan/next-step', '/study/insights', '/study/stats'):
        response = browser.get(path)
        assert response.status_code == 200, (path, response.get_json())
    next_step = browser.get('/api/daily-plan/next-step').json
    assert next_step['has_next'] and next_step['step_type'] == 'srs'
    assert 'Фразы из книг' in browser.get('/study/stats').get_data(as_text=True)
    assert browser.get('/study/api/srs-overview').json['reader_phrases'] == {
        'total': 1, 'due_cards': 0, 'new_cards': 2,
    }
    assert browser.get('/study/api/srs-stats').json['reader_phrases']['new_cards'] == 2

    from app.telegram.queries import get_daily_summary, get_quickest_action

    assert get_quickest_action(user.id)['type'] == 'words'
    assert get_daily_summary(user.id)['words_reviewed'] == 0

    native = app.test_client()
    g.pop('_login_user', None)
    old = native.post('/api/native/srs/session', json={'request_id': str(uuid4())}, headers=bearer)
    assert old.status_code == 200 and old.json['continue_on_web'] and old.json['xp_earned'] == 0, old.json
    assert old.json['complete'] and old.json['card'] is None and old.json['remaining'] == 0
    assert 'Продолжите повторение на сайте' in old.json['notice']
    assert not CardGradeEvent.query.filter_by(user_id=user.id).count()
    again = native.post('/api/native/srs/session', json={'request_id': str(uuid4())}, headers=bearer)
    assert again.json == old.json
    assert StudySession.query.filter_by(user_id=user.id, session_type='srs_web_handoff').count() == 1
    fresh = native.post('/api/native/srs/session', json={
        'request_id': str(uuid4()), 'capabilities': ['reader_phrases_v1'],
    }, headers=bearer)
    assert fresh.status_code == 200 and fresh.json['card']['phrase_id'] == phrase.id, fresh.json
    assert fresh.json['card']['word_id'] is None
    assert native.post('/api/native/srs/session', json={'request_id': str(uuid4())}, headers=bearer).json == old.json

    g.pop('_login_user', None)
    with app.test_request_context('/study/cards'):
        session, _ = open_round(user.id, 'cards', scope={'source': 'auto'})
        session_id = session.id
        db.session.commit()
    queue = browser.get(f'/study/api/get-study-items?source=auto&web_card_session={session_id}')
    items = [item for item in queue.json['items'] if item.get('phrase_id') == phrase.id]
    assert len(items) == 2 and all('before dinner plans' in item['examples'] for item in items)
    first = next(item for item in items if item['direction'] == 'eng-rus')
    assert first['word'] == 'dinner plans' and first['translation'] == 'планы на ужин'
    grade = {
        'session_id': session_id, 'grade_id': uuid4().hex, 'phrase_id': phrase.id,
        'word_id': None, 'direction': first['direction'], 'quality': 3,
    }
    graded = browser.post('/study/api/update-study-item', json=grade, headers=csrf)
    assert graded.status_code == 200 and graded.json['next_review'], graded.json
    assert browser.post('/study/api/update-study-item', json=grade, headers=csrf).json == graded.json
    event = CardGradeEvent.query.filter_by(user_id=user.id, reader_phrase_id=phrase.id).one()
    assert event.word_id is None and event.state_before == 'new'
    stat = UserStatistics.query.filter_by(user_id=user.id).one()
    assert stat.total_cards_reviewed == 1
    from app.study.services.stats_service import StatsService

    assert StatsService.get_user_stats(user.id)['today_words_studied'] == 1
    assert {row['source'] for row in StatsService.get_srs_accuracy_by_source(user.id)} == {'reader_phrase'}

    forward = phrase.directions.filter_by(direction='eng-rus').one()
    old_due = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=32)
    forward.next_review, forward.state = old_due, 'review'
    db.session.commit()
    assert count_due_cards(user.id, db) == 1
    assert plan_srs_workload(user.id, db)[2] == 1
    assert get_quickest_action(user.id)['count'] >= 1
    assert get_daily_summary(user.id)['srs_words_reviewed'] >= 1
    forward.buried_until = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=7)
    db.session.commit()
    assert count_resting_words(user.id, db) == 1 and count_due_cards(user.id, db) == 0

    admin, _ = learner(app)
    admin.is_admin = True
    db.session.commit()
    admin_browser, _ = cookie_client(app, admin)
    detail = admin_browser.get(f'/admin/users/{user.id}')
    assert detail.status_code == 200 and 'Фразы из книг' in detail.get_data(as_text=True)

    g.pop('_login_user', None)
    undone = browser.post('/words/reading-vocabulary/selection/undo', json={'receipt': receipt}, headers=csrf)
    assert undone.status_code == 200
    db.session.refresh(phrase)
    assert phrase.srs_excluded and phrase.directions.count() == 2
    assert CardGradeEvent.query.filter_by(reader_phrase_id=phrase.id).count() == 1

    readded = browser.post(endpoint, json=payload, headers=csrf)
    assert readded.status_code == 200 and readded.json['undo_receipt']
    db.session.refresh(phrase)
    assert not phrase.srs_excluded and phrase.directions.count() == 2
    assert phrase.directions.filter_by(direction='eng-rus').one().next_review == old_due


def test_mixed_owner_scope_keeps_word_phrase_exclusion_and_rest_separate(
    app, db_session, enabled,
) -> None:
    from app.srs.visibility import personal_card_scope, personal_card_servable
    from app.study.models import UserCardDirection, UserWord
    from app.words.models import CollectionWords

    user, _ = learner(app)
    other, _ = learner(app)
    word = CollectionWords(english_word='at dawn', russian_word='на рассвете', level='A1')
    db.session.add(word)
    db.session.flush()
    owned_word = UserWord.get_or_create(user.id, word.id)
    foreign_word = UserWord.get_or_create(other.id, word.id)
    owned_card = UserCardDirection.get_or_create(owned_word.id, 'eng-rus')
    UserCardDirection.get_or_create(foreign_word.id, 'eng-rus')
    now = datetime.now(UTC).replace(tzinfo=None)

    phrase_cards = {}
    for kind, owner, excluded, resting in (
        ('free', user, False, False),
        ('resting', user, False, True),
        ('excluded', user, True, False),
        ('foreign', other, False, False),
    ):
        phrase = ReaderPhrase(
            user_id=owner.id, identity=kind, english_word='at first light',
            russian_word='на рассвете', srs_excluded=excluded,
        )
        direction = UserCardDirection(None, 'eng-rus', reader_phrase=phrase)
        if resting:
            direction.buried_until = now + timedelta(days=1)
        db.session.add(direction)
        phrase_cards[kind] = direction
    db.session.flush()

    def ids(predicate) -> set[int]:
        return {card_id for card_id, in db.session.query(UserCardDirection.id).filter(predicate)}

    assert ids(personal_card_servable(user.id, now)) == {owned_card.id, phrase_cards['free'].id}
    assert ids(personal_card_scope(user.id, include_phrases=False)) == {owned_card.id}
    assert ids(personal_card_scope(user.id, include_excluded=True)) == {
        owned_card.id, phrase_cards['free'].id, phrase_cards['resting'].id, phrase_cards['excluded'].id,
    }


def test_dashboard_day_counts_are_shared_only_within_one_render(monkeypatch) -> None:
    from app.srs import counting

    now = datetime.now(UTC)
    counters = iter(range(1, 8))
    monkeypatch.setattr(counting, '_today_start_naive', lambda user_id, db, now_utc: now)
    monkeypatch.setattr(counting, 'count_personal_cards', lambda *args: next(counters))

    with counting.dashboard_srs_day_snapshot():
        assert counting.count_reviews_today(1) == 1
        assert counting.count_reviews_today(1) == 1
        assert counting.count_new_cards_today(1) == 2
        assert counting.count_reviews_today(2) == 3
    assert counting.count_reviews_today(1) == 4
    assert counting.count_reviews_today(1) == 5
    with counting.dashboard_srs_day_snapshot():
        assert counting.count_reviews_today(1) == 6


def test_new_browser_round_resets_phrase_attempts_but_word_scope_stays_word_only(
    app, db_session, enabled,
) -> None:
    """Without the reset a phrase with 3 lifetime attempts is buried on its first answer of a new round."""
    from app.srs.service import unified_srs_service
    from app.study.models import UserCardDirection, UserWord
    from app.words.models import CollectionWords

    user, _ = learner(app)
    other, _ = learner(app)
    word = CollectionWords(english_word='by heart', russian_word='наизусть', level='A1')
    db.session.add(word)
    db.session.flush()
    word_card = UserCardDirection.get_or_create(UserWord.get_or_create(user.id, word.id).id, 'eng-rus')
    phrases = {}
    for owner in (user, other):
        phrase = ReaderPhrase(user_id=owner.id, identity=f'p{owner.id}', english_word='they walk',
                              russian_word='они идут')
        phrases[owner.id] = UserCardDirection(None, 'eng-rus', reader_phrase=phrase)
        db.session.add(phrases[owner.id])
    db.session.flush()
    for card in (word_card, *phrases.values()):
        card.session_attempts = 3
    db.session.flush()

    # A word-scoped round leaves phrases alone.
    unified_srs_service.reset_session_attempts(user.id, word_ids=[word.id])
    assert (word_card.session_attempts, phrases[user.id].session_attempts) == (0, 3)

    word_card.session_attempts = 3
    unified_srs_service.reset_session_attempts(user.id)
    assert (word_card.session_attempts, phrases[user.id].session_attempts) == (0, 0)
    assert phrases[other.id].session_attempts == 3  # another learner's phrase is untouched


def test_reader_keeps_custom_translation_and_reviews_phrase_in_french_locale(app, db_session, enabled, monkeypatch):
    from app.curriculum.models import ExplanationLocale

    user, bearer = learner(app)
    db.session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    book = Book(title='Synthetic French phrase QA', author='Fixture', chapters_cnt=1,
                rights_status='public_domain', is_published=True)
    db.session.add(book)
    db.session.flush()
    user.explanation_locale = 'fr-FR'
    chapter = Chapter(book_id=book.id, chap_num=1, title='Fixture', words=7,
                      text_raw='We set the table before dinner plans.')
    db.session.add(chapter)
    db.session.commit()
    browser, csrf = cookie_client(app, user)

    saved = browser.post(f'/words/reading-vocabulary/selection/{book.id}/1', headers=csrf, json={
        **selection(chapter, 0, 'dinner plans'), 'translation': 'projets de dîner',
    })
    assert saved.status_code == 200 and saved.json['review_url']
    phrase = ReaderPhrase.query.filter_by(user_id=user.id).one()
    assert phrase.directions.count() == count_pending_new(user.id, db) == 2
    assert plan_srs_workload(user.id, db)[0] == 2
    response = browser.get('/study/api/get-study-items?source=linear_plan&from=linear_plan&slot=srs')
    by_direction = {item['direction']: item for item in response.json['items']}
    assert by_direction['eng-rus']['phrase_id'] == phrase.id
    assert by_direction['eng-rus']['translation'] == 'projets de dîner'
    assert by_direction['rus-eng']['word'] == 'projets de dîner'


    from app.api import native_srs

    monkeypatch.setattr(native_srs, '_guard', lambda: None)
    g.pop('_login_user', None)
    native = app.test_client().post('/api/native/srs/session', headers=bearer, json={
        'request_id': str(uuid4()), 'capabilities': ['reader_phrases_v1'],
    })
    assert native.status_code == 200 and native.json['card']['phrase_id'] == phrase.id
    assert native.json['card']['back'] == 'projets de dîner'
