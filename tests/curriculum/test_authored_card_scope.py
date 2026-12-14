"""An authored 6/14 split must not expand to the 20-word vocabulary collection."""
from __future__ import annotations

import json
import uuid

import pytest
from flask_login import login_user

from app.achievements.models import StreakEvent, UserStatistics
from app.curriculum.models import CEFRLevel, LessonAttempt, LessonProgress, Lessons, Module
from app.curriculum.routes.card_lessons import _lesson_deck_size, _resolve_lesson_deck
from app.srs.constants import DIRECTION_ENG_RUS
from app.study.models import StudySession, UserCardDirection, UserWord
from app.words.models import Collection, CollectionWordLink, CollectionWords
from tests.conftest import unique_level_code


@pytest.fixture()
def split_deck(db_session):
    suffix = uuid.uuid4().hex[:10]
    level = CEFRLevel(code=unique_level_code(), name='Scope test', order=100)
    collection = Collection(name=f'Authored scope {suffix}')
    db_session.add_all([level, collection])
    db_session.flush()
    module = Module(level_id=level.id, number=1, title='Scope module')
    db_session.add(module)
    db_session.flush()
    words = [CollectionWords(english_word=f'word_{suffix}_{index}', russian_word=f'слово {index}')
             for index in range(20)]
    db_session.add_all(words)
    db_session.flush()
    db_session.add_all([CollectionWordLink(collection_id=collection.id, word_id=word.id) for word in words])
    vocabulary = Lessons(module_id=module.id, number=1, order=1, type='vocabulary',
                         title='Twenty words', collection_id=collection.id)
    cards = [{'id': index + 1, 'front': word.english_word, 'back': word.russian_word,
              'example': f'{word.english_word} example'} for index, word in enumerate(words)]
    first = Lessons(module_id=module.id, number=2, order=2, type='flashcards',
                    title='First six', content={'cards': cards[:6]})
    second = Lessons(module_id=module.id, number=10, order=10, type='flashcards',
                     title='Other fourteen', collection_id=collection.id, content={'cards': cards[6:]})
    db_session.add_all([vocabulary, first, second])
    db_session.commit()
    return first, second, words, collection


def test_authored_six_and_fourteen_never_expand_to_previous_or_own_collection(app, split_deck):
    first, second, words, _ = split_deck
    first_words, missing, _ = _resolve_lesson_deck(first)
    second_words, second_missing, _ = _resolve_lesson_deck(second)
    assert [word.id for word in first_words] == [word.id for word in words[:6]]
    assert [word.id for word in second_words] == [word.id for word in words[6:]]
    assert not missing and not second_missing
    assert _lesson_deck_size(first) == 6
    assert _lesson_deck_size(second) == 14


def test_english_matching_is_case_insensitive_but_numeric_ids_remain_explicit(app, db_session, split_deck):
    first, _, words, _ = split_deck
    first.content = {'cards': [
        {'front': words[0].english_word.upper(), 'back': 'Авторский перевод'},
        {'word_id': str(words[19].id)},
    ]}
    db_session.flush()
    selected, display, _ = _resolve_lesson_deck(first)
    assert [word.id for word in selected] == [words[0].id, words[19].id]
    assert display == []
    assert _lesson_deck_size(first) == 2


def test_missing_english_stays_display_only_and_is_counted_in_small_deck(app, db_session, split_deck):
    first, _, words, _ = split_deck
    missing = {'id': 'not-imported', 'front': f'missing_{uuid.uuid4().hex}', 'back': 'Ещё не импортировано',
               'audio': '[sound:authored_scope_missing.mp3]'}
    first.content = {'cards': [first.content['cards'][0], missing]}
    db_session.flush()
    selected, display, _ = _resolve_lesson_deck(first)
    assert [word.id for word in selected] == [words[0].id]
    assert len(display) == 1 and display[0]['front'] == missing['front']
    assert display[0]['word_id'] is None and display[0]['direction_id'] is None
    assert display[0]['audio_url'] == '/static/audio/authored_scope_missing.mp3'
    assert _lesson_deck_size(first) == 2


def test_unimported_authored_cards_do_not_fall_back_to_unrelated_words(app, db_session, split_deck):
    first, _, _, _ = split_deck
    first.content = json.dumps({'cards': [{'front': f'unimported_{uuid.uuid4().hex}', 'back': 'Пример'}]})
    db_session.flush()
    selected, display, _ = _resolve_lesson_deck(first)
    assert selected == []
    assert len(display) == 1
    assert _lesson_deck_size(first) == 1


def test_explicit_empty_deck_is_empty_legacy_collection_fallback_still_works(app, db_session, split_deck):
    first, _, _, _ = split_deck
    first.content = {'cards': []}
    db_session.flush()
    assert _lesson_deck_size(first) == 0
    first.content = {}
    db_session.flush()
    assert _lesson_deck_size(first) == 20


@pytest.mark.parametrize('entry', ['render_card_lesson', 'card_lesson'])
def test_both_render_paths_keep_six_words_and_existing_srs_ids(
        app, db_session, split_deck, admin_user, monkeypatch, entry):
    from app.curriculum.routes import card_lessons
    first, _, words, _ = split_deck
    user_word = UserWord(user_id=admin_user.id, word_id=words[0].id)
    db_session.add(user_word)
    db_session.flush()
    direction = UserCardDirection(user_word_id=user_word.id, direction=DIRECTION_ENG_RUS,
                                  interval=17, repetitions=4, state='review')
    db_session.add(direction)
    db_session.commit()
    stable_id = direction.id
    captured = {}
    monkeypatch.setattr(card_lessons, 'render_template', lambda template, **context: captured.update(context) or 'ok')
    with app.test_request_context('/'):
        login_user(admin_user)
        if entry == 'render_card_lesson':
            result = card_lessons.render_card_lesson(first)
        else:
            result = card_lessons.card_lesson(lesson_id=first.id)
    assert result == 'ok'
    assert {card['word_id'] for card in captured['fc_cards']} == {word.id for word in words[:6]}
    first_pair = [card for card in captured['fc_cards'] if card['word_id'] == words[0].id]
    assert {card['direction']: card['state'] for card in first_pair} == {
        'eng-rus': 'review', 'rus-eng': 'new',
    }
    assert stable_id in {card['direction_id'] for card in first_pair}
    db_session.refresh(direction)
    assert direction.id == stable_id and direction.interval == 17 and direction.repetitions == 4
    assert {item.word_id for item in UserWord.query.filter_by(user_id=admin_user.id)} == {
        word.id for word in words[:6]}


def test_card_lesson_requires_each_direction_and_scores_the_first_rating(
    client, db_session, split_deck, admin_user,
) -> None:
    first, _, words, _ = split_deck
    user_id = admin_user.id
    lesson_id = first.id
    first.type = 'card'
    admin_user.onboarding_completed = True
    predecessor = Lessons.query.filter_by(module_id=first.module_id, number=1).one()
    db_session.add(LessonProgress(user_id=user_id, lesson_id=predecessor.id, status='completed'))
    excluded = UserWord(user_id=user_id, word_id=words[0].id)
    excluded.srs_excluded = True
    db_session.add(excluded)
    db_session.commit()

    assert client.get(f'/learn/{lesson_id}/').status_code == 200
    session = StudySession.query.filter_by(user_id=user_id, course_lesson_id=lesson_id).one()
    session_id = session.id
    required = list(session.card_round['required'].items())
    assert len(required) == 12
    excluded_keys = [key for key, (word_id, _, _) in required if word_id == excluded.word_id]
    assert len(excluded_keys) == 2
    grade_url = '/study/api/update-study-item'
    finish_url = f'/curriculum/lessons/{lesson_id}/complete-srs'
    assert client.post(finish_url, json={'cards_studied': 12, 'accuracy': 100}).status_code == 409
    assert client.post(f'/curriculum/api/lesson/{lesson_id}/card/review', json={
        'word_id': words[1].id, 'direction': 'eng-rus', 'quality': 3,
    }).status_code == 409
    assert client.post('/curriculum/api/rate-card', json={
        'lesson_id': lesson_id, 'word_id': words[1].id, 'direction': 'eng-rus', 'rating': 3,
    }).status_code == 409
    assert client.post('/study/api/exclude-word', json={
        'word_id': excluded.word_id, 'session_id': session_id,
    }).status_code == 409

    def grade(key: str, word_id: int, direction: str, rating: int, grade_id: str) -> dict:
        return {'session_id': session_id, 'round_card_key': key, 'word_id': word_id,
                'direction': direction, 'quality': rating, 'grade_id': grade_id}

    key, (word_id, direction, _) = required[0]
    initial = grade(key, word_id, direction, 2, uuid.uuid4().hex)
    acknowledged = client.post(grade_url, json=initial)
    assert acknowledged.status_code == 200, acknowledged.get_json()
    assert client.post(grade_url, json=initial).get_json() == acknowledged.get_json()
    assert client.post(grade_url, json={**initial, 'quality': 3}).status_code == 409
    repeated = client.post(grade_url, json=grade(key, word_id, direction, 3, uuid.uuid4().hex))
    assert repeated.status_code == 200, repeated.get_json()
    partial = client.post(finish_url, json={'session_id': session_id, 'cards_studied': 99, 'accuracy': 100})
    assert partial.status_code == 200
    assert partial.get_json()['lesson_completed'] is False
    assert partial.get_json()['xp_earned'] == 0
    assert partial.get_json()['stats']['ratings']['directions'] == 1
    assert LessonAttempt.query.filter_by(user_id=user_id, lesson_id=lesson_id).count() == 0
    xp_before = UserStatistics.query.filter_by(user_id=user_id).one_or_none()
    before = int(xp_before.total_xp) if xp_before else 0

    for key, (word_id, direction, _) in required[1:]:
        result = client.post(grade_url, json=grade(key, word_id, direction, 3, uuid.uuid4().hex))
        assert result.status_code == 200, result.get_json()
    response = client.post(finish_url, json={'session_id': session_id})
    assert response.status_code == 200
    receipt = response.get_json()
    assert receipt['lesson_completed'] is True
    assert receipt['accuracy'] == 91
    assert receipt['schedule_updated'] is True
    assert receipt['both_directions'] is True
    assert receipt['stats']['ratings'] == {
        'words': 6, 'directions': 12, 'presentations': 13,
        'unknown': 0, 'hesitant': 1, 'known': 12, 'first_known': 11,
    }
    assert client.post(finish_url, json={'session_id': session_id}).get_json() == receipt
    assert client.post(grade_url, json=initial).get_json() == acknowledged.get_json()
    progress = LessonProgress.query.filter_by(user_id=user_id, lesson_id=lesson_id).one()
    assert progress.status == 'completed' and progress.last_score == 91
    attempt = LessonAttempt.query.filter_by(user_id=user_id, lesson_id=lesson_id).one()
    assert attempt.correct_answers == 11 and attempt.total_questions == 12
    assert UserStatistics.query.filter_by(user_id=user_id).one().total_xp - before == receipt['xp_earned']
    assert receipt['xp_earned'] > 0
    events = StreakEvent.query.filter(
        StreakEvent.user_id == user_id, StreakEvent.event_type.in_(('xp_linear', 'xp_perfect_day')),
    ).all()
    split = receipt['xp_breakdown']
    assert sum(event.details['xp'] for event in events) == sum(split.values())
    assert split['lesson'] == next(event.details['xp'] for event in events
                                   if event.details.get('lesson_id') == lesson_id)
    db_session.refresh(excluded)
    assert excluded.srs_excluded
    assert all(item.repetitions == 0 for item in UserCardDirection.query.filter_by(user_word_id=excluded.id))


def test_single_authored_card_finishes_below_legacy_threshold(
    client, db_session, split_deck, admin_user,
) -> None:
    from app.daily_plan.linear.xp import maybe_award_srs_global_xp
    from app.utils.db import db

    first, _, _, _ = split_deck
    first.type = 'card'
    first.content = {'cards': [{'front': f'new phrase {uuid.uuid4().hex}', 'back': 'учебная фраза'}]}
    admin_user.onboarding_completed = True
    user_id = admin_user.id
    predecessor = Lessons.query.filter_by(module_id=first.module_id, number=1).one()
    db_session.add(LessonProgress(user_id=user_id, lesson_id=predecessor.id, status='completed'))
    previous_xp = maybe_award_srs_global_xp(user_id, db_session=db)
    assert previous_xp is not None
    db_session.commit()

    assert client.get(f'/learn/{first.id}/').status_code == 200
    session = StudySession.query.filter_by(user_id=user_id, course_lesson_id=first.id).one()
    assert list(session.card_round['required']) == ['authored:0']
    grade = client.post('/study/api/update-study-item', json={
        'session_id': session.id, 'grade_id': uuid.uuid4().hex, 'quality': 3,
        'round_card_key': 'authored:0', 'word_id': None, 'direction': 'eng-rus',
    })
    assert grade.status_code == 200
    result = client.post(f'/curriculum/lessons/{first.id}/complete-srs', json={'session_id': session.id})
    receipt = result.get_json()
    assert result.status_code == 200 and receipt['lesson_completed'] is True
    assert receipt['accuracy'] == 100
    assert receipt['schedule_updated'] is False
    assert receipt['both_directions'] is False
    assert receipt['stats']['ratings']['presentations'] == 1
    assert receipt['xp_breakdown']['slot'] == 0
    assert UserWord.query.filter_by(user_id=user_id).count() == 0


@pytest.mark.parametrize('presentation', ['localized', 'russian_fallback', 'russian_fallback_id_only'])
@pytest.mark.parametrize('entry', ['learn', 'legacy_handler'])
def test_localized_authored_cards_complete_without_dictionary_coverage(
    app, client, admin_user, db_session, entry, presentation,
):
    from app.admin.services.curriculum_v2_import import import_v2_draft
    from app.curriculum.localizations import source_rows
    from app.curriculum.models import ExplanationLocale, LessonLocalization
    from scripts.add_curriculum_v2_keys import add_keys

    word = CollectionWords(english_word='spell', russian_word='назвать по буквам')
    db_session.add_all([word, ExplanationLocale(code='ru', name='Русский', enabled=True)])
    db_session.flush()
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True, fallback_locale='ru'))
    db_session.flush()
    admin_user.explanation_locale = 'fr-FR'
    admin_user.onboarding_completed = True
    cards = [{'word_id': word.id}] if presentation == 'russian_fallback_id_only' else [
        {'word_id': word.id, 'front': 'spell', 'back': 'назвать по буквам'},
        {'front': 'spell it again', 'back': 'повторить по буквам'},
    ]
    authored = {
        'number': 1, 'type': 'card', 'title': 'Буквы', 'description': 'Назовите по буквам',
        'content': {'cards': cards},
    }
    add_keys(authored)
    module = import_v2_draft({'module': {
        'level': 'A0', 'number': 1, 'title': 'Буквы', 'curriculum_version': 2, 'lessons': [authored],
    }}, admin_id=admin_user.id)['module']
    module.publication_status = 'published'
    lesson = module.lessons[0]
    localized = {}
    for row in source_rows(lesson):
        localized.setdefault(row['key'], {})[row['field']] = {
            'назвать по буквам': 'épeler', 'повторить по буквам': 'épeler de nouveau',
        }.get(row['source'], 'Les lettres')
    if presentation == 'localized':
        db_session.add(LessonLocalization(
            lesson_id=lesson.id, locale='fr-FR', status='published',
            source_revision=lesson.source_revision, translations=localized,
        ))
    db_session.commit()

    if entry == 'learn':
        page = client.get(f'/learn/{lesson.id}/')
        assert page.status_code == 200
        page_text = page.text
    else:
        from app.curriculum.routes.card_lessons import card_lesson

        # The public legacy URL redirects. Exercise the handler as well.
        with app.test_request_context(f'/curriculum/lesson/{lesson.id}/card'):
            login_user(admin_user)
            page_text = card_lesson(lesson_id=lesson.id)
    if presentation == 'localized':
        assert 'peler de nouveau' in page_text
        assert '"translation_locale": "fr-FR"' in page_text
    else:
        russian = 'назвать по буквам' if presentation == 'russian_fallback_id_only' else 'повторить по буквам'
        escaped = json.dumps(russian)[1:-1]
        assert escaped in page_text
        assert '"translation_locale": "ru"' in page_text
    session = StudySession.query.filter_by(user_id=admin_user.id, course_lesson_id=lesson.id).one()
    required = session.card_round['required']
    assert len(required) == len(cards) and all(word_id is None for word_id, _, _ in required.values())
    for key, (_, direction, _) in required.items():
        graded = client.post('/study/api/update-study-item', json={
            'session_id': session.id, 'round_card_key': key, 'word_id': None,
            'direction': direction, 'quality': 3, 'grade_id': uuid.uuid4().hex,
        })
        assert graded.status_code == 200, graded.json
    completed = client.post(f'/curriculum/lessons/{lesson.id}/complete-srs', json={'session_id': session.id})
    assert completed.status_code == 200
    assert LessonProgress.query.filter_by(user_id=admin_user.id, lesson_id=lesson.id).one().status == 'completed'
    assert not UserWord.query.filter_by(user_id=admin_user.id).count()
