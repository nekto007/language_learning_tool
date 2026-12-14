"""Native lesson queues follow the word locale even for the same fallback lesson."""
from uuid import uuid4

import pytest

from app.curriculum.models import CEFRLevel, ExplanationLocale, LessonProgress, Lessons, Module
from app.study.models import NativeSRSState, UserWord
from app.utils.jwt_auth import create_tokens_for_user
from app.words.models import CollectionWords, WordTranslation
from tests.conftest import unique_level_code


@pytest.fixture
def native_lesson(app, authenticated_client, db_session, test_user, monkeypatch):
    from app.api import native_cards

    monkeypatch.setattr(native_cards, '_guard_plan', lambda lesson_id: None)
    db_session.add(ExplanationLocale(code='ru', name='Русский', enabled=True))
    db_session.flush()
    db_session.add_all([
        ExplanationLocale(code=code, name=code, enabled=True, fallback_locale='ru')
        for code in ('fr-FR', 'en')
    ])
    level = CEFRLevel(code=unique_level_code(), name='Card tests', order=10)
    db_session.add(level)
    db_session.flush()
    test_user.explanation_locale = 'fr-FR'
    module = Module(level_id=level.id, number=1, title='Cards')
    db_session.add(module)
    db_session.flush()
    lesson = Lessons(module_id=module.id, number=1, type='card', title='Карточки', content={})
    db_session.add(lesson)
    db_session.flush()
    token = create_tokens_for_user(test_user)['access_token']
    return lesson, authenticated_client, {'Authorization': f'Bearer {token}'}


def _start(lesson, client, headers):
    return client.post(f'/api/native/lessons/{lesson.id}/cards/session', headers=headers,
                       json={'request_id': str(uuid4())})


def _grade(lesson, client, headers, state):
    return client.post(f'/api/native/lessons/{lesson.id}/cards/grade', headers=headers,
                       json={'session_id': state['session_id'], 'step': state['step'], 'rating': 3})


@pytest.mark.parametrize('id_only', [False, True], ids=['authored', 'id_only'])
def test_native_russian_fallback_authored_cards_are_completable_practice(native_lesson, db_session, test_user, id_only):
    lesson, client, headers = native_lesson
    word = CollectionWords(english_word='spell', russian_word='назвать по буквам')
    db_session.add(word)
    db_session.flush()
    card = {'word_id': word.id}
    if not id_only:
        card.update(front='spell', back='назвать по буквам')
    lesson.content = {'cards': [card]}
    db_session.commit()
    started = _start(lesson, client, headers)
    assert started.status_code == 200, started.json
    assert started.json['explanation_fallback'] is True
    assert started.json['card']['back'] == 'назвать по буквам'
    assert started.json['card']['practice_only'] is True
    completed = _grade(lesson, client, headers, started.json)
    assert completed.status_code == 200 and completed.json['lesson_complete']
    assert LessonProgress.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).one().status == 'completed'
    assert UserWord.query.filter_by(user_id=test_user.id).count() == 0


def test_native_id_only_card_can_use_localized_gloss_without_russian(native_lesson, db_session):
    lesson, client, headers = native_lesson
    word = CollectionWords(english_word='bookshop')
    db_session.add(word)
    db_session.flush()
    lesson.content = {'cards': [{'word_id': word.id}]}
    db_session.add(WordTranslation(word_id=word.id, locale='fr-FR', translation='librairie', status='published'))
    db_session.commit()
    response = _start(lesson, client, headers)
    assert response.status_code == 200, response.json
    assert response.json['card']['back'] == 'librairie'
    assert response.json['card']['translation_locale'] == 'fr-FR'


def test_native_lesson_rebuilds_after_locale_switch_with_same_presentation(native_lesson, db_session, test_user):
    lesson, client, headers = native_lesson
    word = CollectionWords(english_word='bookshop', russian_word='книжный магазин')
    db_session.add(word)
    db_session.flush()
    lesson.content = {'cards': [{'word_id': word.id}]}
    db_session.add_all([
        WordTranslation(word_id=word.id, locale='fr-FR', translation='librairie', status='published'),
        WordTranslation(word_id=word.id, locale='en', translation='a shop selling books', status='published'),
    ])
    db_session.commit()
    first = _start(lesson, client, headers)
    assert first.status_code == 200 and first.json['explanation_fallback']
    revision = NativeSRSState.query.filter_by(user_id=test_user.id).one().state['revision']

    test_user.explanation_locale = 'en'
    db_session.commit()
    stale = _grade(lesson, client, headers, first.json)
    assert stale.status_code == 409 and stale.json['error'] == 'srs_changed'
    assert not LessonProgress.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).count()

    latest = _start(lesson, client, headers)
    assert latest.status_code == 200 and latest.json['explanation_fallback']
    assert latest.json['session_id'] != first.json['session_id']
    assert latest.json['card']['back'] == 'a shop selling books'
    state = NativeSRSState.query.filter_by(user_id=test_user.id).one().state
    assert state['revision'] == revision and state['word_locale'] == 'en'


def test_practice_coverage_survives_publishing_another_cards_translation(native_lesson, db_session, test_user) -> None:
    lesson, client, headers = native_lesson
    terms = ['alpha', 'bravo', 'charlie', 'delta', 'echo', 'foxtrot']
    word = CollectionWords(english_word=terms[0])
    db_session.add(word)
    db_session.flush()
    lesson.content = {'cards': [{'front': term, 'back': f'Авторский перевод {term}'} for term in terms]}
    db_session.commit()

    round_state = _start(lesson, client, headers).json
    for term in terms[:5]:
        assert round_state['card']['front'] == term
        assert round_state['card']['practice_only']
        graded = _grade(lesson, client, headers, round_state)
        assert graded.status_code == 200, graded.json
        round_state = graded.json
    assert round_state['complete'] and round_state['remaining_lesson_words'] == 1

    db_session.add(WordTranslation(word_id=word.id, locale='fr-FR', translation='lettre alpha', status='published'))
    db_session.commit()
    next_round = _start(lesson, client, headers)
    assert next_round.status_code == 200, next_round.json
    state = NativeSRSState.query.filter_by(user_id=test_user.id).one().state
    assert [card['front'] for card in state['queue'] if card['practice_only']] == ['foxtrot']
