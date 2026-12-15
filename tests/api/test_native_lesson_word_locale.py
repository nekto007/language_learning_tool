"""Course cards use the lesson presentation and the learner's SRS eligibility."""
import json
import re
from copy import deepcopy
from uuid import uuid4

import pytest

from app.curriculum.models import CEFRLevel, ExplanationLocale, LessonLocalization, LessonProgress, Lessons, Module
from app.study.models import NativeSRSState, StudySession, UserCardDirection, UserWord
from app.utils.jwt_auth import create_tokens_for_user
from app.words.models import Collection, CollectionWordLink, CollectionWords, WordTranslation
from tests.conftest import unique_level_code


@pytest.fixture
def native_lesson(app, authenticated_client, db_session, test_user, monkeypatch):
    from app.api import native_cards

    monkeypatch.setattr(native_cards, '_guard_plan', lambda lesson_id: None)
    db_session.add(ExplanationLocale(code='ru', name='Русский', enabled=True))
    db_session.flush()
    db_session.add_all([
        ExplanationLocale(code='fr-FR', name='Français', enabled=True),
        ExplanationLocale(code='en', name='English', enabled=True, fallback_locale='ru'),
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


def _start(lesson, client, headers, *, localized: bool = False):
    query = '?card_locale=profile' if localized else ''
    return client.post(f'/api/native/lessons/{lesson.id}/cards/session{query}', headers=headers,
                       json={'request_id': str(uuid4())})


def _grade(lesson, client, headers, state):
    return client.post(f'/api/native/lessons/{lesson.id}/cards/grade', headers=headers,
                       json={'session_id': state['session_id'], 'step': state['step'], 'rating': 3})


def _publish_french_lesson(lesson: Lessons, db_session) -> None:
    from app.curriculum.content_fields import read_authored_lesson
    from app.curriculum.localizations import lesson_document, set_source_bindings, source_rows
    from scripts.add_curriculum_v2_keys import add_keys

    source = {'type': lesson.type, **deepcopy(lesson_document(lesson))}
    add_keys(source)
    authored = read_authored_lesson(source)
    lesson.content = authored.content
    set_source_bindings(lesson, authored)
    translations = {}
    for row in source_rows(lesson):
        localized = 'sens du cours' if row['source'] == 'авторское значение' else 'Les cartes'
        translations.setdefault(row['key'], {})[row['field']] = localized
    db_session.add(LessonLocalization(lesson_id=lesson.id, locale='fr-FR', status='published',
                                     source_revision=lesson.source_revision, translations=translations))


@pytest.mark.parametrize('surface', ['web', 'native'])
@pytest.mark.parametrize('source', ['authored', 'id_only', 'collection'])
@pytest.mark.parametrize('localized', [False, True], ids=['russian_fallback', 'french_lesson'])
@pytest.mark.parametrize('published', [False, True], ids=['no_word_translation', 'published_word_translation'])
def test_course_card_gloss_and_srs_eligibility_follow_different_rules(
    native_lesson, db_session, test_user, surface: str, source: str, localized: bool, published: bool,
) -> None:
    lesson, client, headers = native_lesson
    test_user.is_admin = True
    test_user.onboarding_completed = True
    test_user.explanation_locale = 'fr-FR' if localized else 'en'
    word = CollectionWords(english_word='account', russian_word='словарное значение')
    db_session.add(word)
    db_session.flush()
    if source == 'collection':
        collection = Collection(name=f'Course cards {uuid4().hex}')
        db_session.add(collection)
        db_session.flush()
        lesson.collection_id = collection.id
        db_session.add(CollectionWordLink(collection_id=collection.id, word_id=word.id))
    else:
        card = {'word_id': word.id}
        if source == 'authored':
            card.update(front='account', back='авторское значение')
        lesson.content = {'cards': [card]}
    if localized:
        _publish_french_lesson(lesson, db_session)
    if published:
        db_session.add(WordTranslation(word_id=word.id, locale=test_user.explanation_locale, status='published',
                                       translation='sens du dictionnaire' if localized else 'dictionary meaning'))
    db_session.commit()

    expected_locale = 'fr-FR' if localized and (source == 'authored' or published) else 'ru'
    if source == 'authored':
        gloss = 'sens du cours' if localized else 'авторское значение'
    else:
        gloss = 'sens du dictionnaire' if expected_locale == 'fr-FR' else 'словарное значение'
    expected_directions = {'eng-rus', 'rus-eng'} if published else {'eng-rus'}
    directions = set()

    if surface == 'web':
        page = client.get(f'/learn/{lesson.id}/')
        assert page.status_code == 200
        match = re.search(r'^\s*cards: (.*),$', page.text, re.MULTILINE)
        assert match is not None
        cards = json.loads(match[1])
        assert cards
        session = StudySession.query.filter_by(user_id=test_user.id, course_lesson_id=lesson.id).one()
        for card in cards:
            direction = card['direction']
            assert card['back' if direction == 'eng-rus' else 'front'] == gloss
            assert card['translation_locale'] == expected_locale
            assert card['word_id'] == (word.id if published else None)
            directions.add(direction)
            grade = client.post('/study/api/update-study-item', json={
                'session_id': session.id, 'round_card_key': card['round_card_key'], 'word_id': card['word_id'],
                'direction': direction, 'quality': 3, 'grade_id': uuid4().hex,
            })
            assert grade.status_code == 200, grade.json
        completed = client.post(f'/curriculum/lessons/{lesson.id}/complete-srs', json={'session_id': session.id})
        assert completed.status_code == 200 and completed.json['lesson_completed'], completed.json
    else:
        started = _start(lesson, client, headers, localized=True)
        assert started.status_code == 200, started.json
        state = started.json
        if localized:
            assert state['explanation_locale'] == 'fr-FR'
        else:
            assert state['explanation_fallback'] is True
        for _ in expected_directions:
            card = state['card']
            direction = card['direction']
            assert card['back' if direction == 'eng-rus' else 'front'] == gloss
            assert card.get('translation') == gloss
            assert card.get('translation_locale') == expected_locale
            assert card['practice_only'] is not published
            directions.add(direction)
            graded = _grade(lesson, client, headers, state)
            assert graded.status_code == 200, graded.json
            state = graded.json
        assert state['lesson_complete'], state

    assert directions == expected_directions
    progress = LessonProgress.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).one()
    assert progress.status == 'completed'
    enrollments = UserWord.query.filter_by(user_id=test_user.id).all()
    assert {row.word_id for row in enrollments} == ({word.id} if published else set())
    if published:
        assert UserCardDirection.query.filter_by(user_word_id=enrollments[0].id).count() == 2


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
    unavailable = _start(lesson, client, headers, localized=True)
    assert unavailable.status_code == 403 and unavailable.json['error'] == 'lesson_locked'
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
    _publish_french_lesson(lesson, db_session)
    db_session.add(WordTranslation(word_id=word.id, locale='fr-FR', translation='librairie', status='published'))
    db_session.commit()
    response = _start(lesson, client, headers, localized=True)
    assert response.status_code == 200, response.json
    assert response.json['card']['back'] == 'librairie'
    assert response.json['card']['translation_locale'] == 'fr-FR'


@pytest.mark.parametrize('surface', ['web', 'native'])
def test_russian_learner_practices_authored_gloss_until_dictionary_has_one(
    native_lesson, db_session, test_user, surface: str,
) -> None:
    lesson, client, headers = native_lesson
    test_user.explanation_locale = 'ru'
    test_user.is_admin = True
    test_user.onboarding_completed = True
    word = CollectionWords(english_word='syllable')
    db_session.add(word)
    db_session.flush()
    db_session.add(WordTranslation(word_id=word.id, locale='fr-FR', status='published', translation='syllabe'))
    lesson.content = {'cards': [{'word_id': word.id, 'front': 'syllable', 'back': 'слог'}]}
    db_session.commit()

    if surface == 'web':
        page = client.get(f'/learn/{lesson.id}/')
        assert page.status_code == 200
        cards = json.loads(re.search(r'^\s*cards: (.*),$', page.text, re.MULTILINE)[1])
        card, = cards
        assert card['back'] == 'слог' and card['word_id'] is None
        session = StudySession.query.filter_by(user_id=test_user.id, course_lesson_id=lesson.id).one()
        grade = client.post('/study/api/update-study-item', json={
            'session_id': session.id, 'round_card_key': card['round_card_key'], 'word_id': None,
            'direction': 'eng-rus', 'quality': 3, 'grade_id': uuid4().hex,
        })
        assert grade.status_code == 200, grade.json
        completed = client.post(f'/curriculum/lessons/{lesson.id}/complete-srs', json={'session_id': session.id})
        assert completed.status_code == 200 and completed.json['lesson_completed'], completed.json
    else:
        started = _start(lesson, client, headers)
        assert started.status_code == 200, started.json
        card = started.json['card']
        assert card['back'] == 'слог' and card['practice_only']
        graded = _grade(lesson, client, headers, started.json)
        assert graded.status_code == 200 and graded.json['lesson_complete'], graded.json

    progress = LessonProgress.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).one()
    assert progress.status == 'completed'
    assert not UserWord.query.filter_by(user_id=test_user.id, word_id=word.id).count()


def test_native_lesson_rebuilds_after_locale_switch_with_same_presentation(native_lesson, db_session, test_user):
    lesson, client, headers = native_lesson
    word = CollectionWords(english_word='bookshop', russian_word='книжный магазин')
    db_session.add(word)
    db_session.flush()
    lesson.content = {'cards': [{'word_id': word.id}]}
    _publish_french_lesson(lesson, db_session)
    db_session.add_all([
        WordTranslation(word_id=word.id, locale='fr-FR', translation='librairie', status='published'),
        WordTranslation(word_id=word.id, locale='en', translation='a shop selling books', status='published'),
    ])
    db_session.commit()
    first = _start(lesson, client, headers)
    assert first.status_code == 200 and first.json['explanation_fallback']
    assert first.json['explanation_locale'] == 'ru'
    revision = NativeSRSState.query.filter_by(user_id=test_user.id).one().state['revision']

    test_user.explanation_locale = 'en'
    db_session.commit()
    stale = _grade(lesson, client, headers, first.json)
    assert stale.status_code == 409 and stale.json['error'] == 'srs_changed'
    assert not LessonProgress.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).count()

    latest = _start(lesson, client, headers)
    assert latest.status_code == 200 and latest.json['explanation_fallback']
    assert latest.json['session_id'] != first.json['session_id']
    assert latest.json['card']['back'] == first.json['card']['back'] == 'книжный магазин'
    assert latest.json['card']['translation_locale'] == 'ru'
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


def test_strict_course_cards_keep_language_and_do_not_reduce_required_roster(
    native_lesson, db_session, test_user,
) -> None:
    from app.api.native_srs import STRICT_VOCAB_CAPABILITY

    lesson, client, headers = native_lesson
    test_user.is_admin = True
    test_user.onboarding_completed = True
    test_user.strict_course_locale = True
    first = CollectionWords(english_word='account', russian_word='учётная запись',
                            sentences='[{"en":"My account is active.","ru":"Моя учётная запись активна."}]')
    other = CollectionWords(english_word='loan', russian_word='заём')
    db_session.add_all([first, other])
    db_session.flush()
    lesson.content = {'cards': [{'word_id': first.id}, {'word_id': other.id}]}
    _publish_french_lesson(lesson, db_session)
    db_session.add(WordTranslation(word_id=first.id, locale='fr-FR', status='published', translation='compte'))
    db_session.commit()
    path = f'/api/native/lessons/{lesson.id}/cards/session?card_locale=profile'
    assert _start(lesson, client, headers, localized=True).json['error'] == 'native_vocab_upgrade_required'
    body = {'request_id': str(uuid4()), 'capabilities': [STRICT_VOCAB_CAPABILITY]}
    missing = client.post(path, headers=headers, json=body)
    assert missing.status_code == 404 and missing.json['error'] == 'lesson_locale_unavailable'
    assert StudySession.query.filter_by(user_id=test_user.id).count() == 0
    assert UserWord.query.filter_by(user_id=test_user.id).count() == 0
    db_session.add(WordTranslation(word_id=other.id, locale='fr-FR', status='published', translation='prêt'))
    db_session.commit()
    started = client.post(path, headers=headers, json=body)
    assert started.status_code == 200 and started.json['native_vocab_mode'] == 'strict_v1', started.json
    card = started.json['card']
    assert (card['front'], card['back']) == ('account', 'compte')
    assert card['examples'] == 'My account is active.'
    assert card['example_pairs'] == [{'english': 'My account is active.', 'translation': None,
                                      'translation_locale': None}]
    test_user.explanation_locale = 'ru'
    db_session.commit()
    resumed = client.post(path, headers=headers, json=body)
    assert resumed.status_code == 200 and resumed.json['card'] == card
    assert _grade(lesson, client, headers, resumed.json).status_code == 200
