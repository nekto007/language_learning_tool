"""«Живой английский», phase 0 (D46): companion-course word sets.

Covers the read side (course filter, per-entry usage notes, the catalogue
section and its A2.05 gate), quiz feedback notes, and the server-verified XP
paid when a Living English quiz completes.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone, UTC
from types import SimpleNamespace

import pytest

from app.achievements.models import StreakEvent
from app.study.models import (
    LIVING_ENGLISH_COURSE,
    StudySession,
    WordSet,
    WordSetQuizResult,
    WordSetWord,
)
from app.study.services import WordSetService
from app.utils.db import db as real_db
from app.words.models import CollectionWords

PHRASES = [
    ('a piece of cake', 'проще простого', 'нейтрально, о задаче или экзамене',
     'The test was a piece of cake.', 'Тест оказался проще простого.'),
    ('not my cup of tea', 'не моё', 'вежливо о том, что не нравится',
     'Horror films are not my cup of tea.', 'Фильмы ужасов — не моё.'),
    ('easier said than done', 'легко сказать', 'когда задача сложнее, чем кажется',
     'Get up at six? Easier said than done.', 'Вставать в шесть? Легко сказать.'),
    ('break the ice', 'растопить лёд', 'начать разговор',
     'A joke can break the ice.', 'Шутка помогает растопить лёд.'),
]


def make_living_set(db_session, *, sort_order=0, published=True, name='Идиомы: еда', notes=True):
    suffix = uuid.uuid4().hex[:8]
    word_set = WordSet(
        slug=f'le-{suffix}', name=name, icon='🍰', accent='amber',
        is_published=published, course=LIVING_ENGLISH_COURSE, sort_order=sort_order,
    )
    db_session.add(word_set)
    db_session.flush()
    words = []
    for index, (eng, rus, usage, example, example_tr) in enumerate(PHRASES):
        word = CollectionWords(
            english_word=f'{eng} {suffix}', russian_word=rus, level='A2', item_type='idiom',
        )
        db_session.add(word)
        db_session.flush()
        db_session.add(WordSetWord(
            set_id=word_set.id, word_id=word.id, order_index=index,
            usage_note=usage if notes else None,
            example=example if notes else None,
            example_translation=example_tr if notes else None,
            register='neutral' if notes else None,
        ))
        words.append(word)
    db_session.commit()
    return word_set, words


def make_general_set(db_session):
    suffix = uuid.uuid4().hex[:8]
    word_set = WordSet(slug=f'gen-{suffix}', name='Цвета', accent='indigo', is_published=True)
    db_session.add(word_set)
    db_session.flush()
    words = []
    for index, (eng, rus) in enumerate([('red', 'красный'), ('blue', 'синий'), ('green', 'зелёный')]):
        word = CollectionWords(english_word=f'{eng}_{suffix}', russian_word=rus, level='A1')
        db_session.add(word)
        db_session.flush()
        db_session.add(WordSetWord(set_id=word_set.id, word_id=word.id, order_index=index))
        words.append(word)
    db_session.commit()
    return word_set, words


def add_result(db_session, user_id, set_id, *, score=80.0, when=None):
    db_session.add(WordSetQuizResult(
        user_id=user_id, set_id=set_id, total_questions=8, correct_answers=6,
        score_percentage=score, time_taken=30,
        completed_at=when or datetime.now(UTC).replace(tzinfo=None),
    ))
    db_session.commit()


class TestServiceCourseScoping:
    def test_list_published_filters_by_course(self, db_session, test_user):
        living, _ = make_living_set(db_session)
        general, _ = make_general_set(db_session)

        every = {e['set'].id for e in WordSetService.list_published(test_user.id)}
        only_general = {e['set'].id for e in WordSetService.list_published(test_user.id, course=None)}
        only_living = {
            e['set'].id
            for e in WordSetService.list_published(test_user.id, course=LIVING_ENGLISH_COURSE)
        }
        assert {living.id, general.id} <= every
        assert general.id in only_general and living.id not in only_general
        assert living.id in only_living and general.id not in only_living

    def test_ordinary_suggestion_never_offers_a_living_english_set(self, db_session, test_user):
        make_living_set(db_session)
        assert WordSetService.suggest_for_user(test_user.id) is None

    def test_completion_is_scoped_by_course(self, db_session, test_user):
        living, _ = make_living_set(db_session)
        general, _ = make_general_set(db_session)

        add_result(db_session, test_user.id, living.id)
        assert WordSetService.completed_on(test_user.id, course=LIVING_ENGLISH_COURSE) is True
        assert WordSetService.completed_on(test_user.id) is False

        add_result(db_session, test_user.id, general.id)
        assert WordSetService.completed_on(test_user.id) is True

    def test_next_unplayed_walks_catalogue_order(self, db_session, test_user):
        first, _ = make_living_set(db_session, sort_order=1, name='A')
        second, _ = make_living_set(db_session, sort_order=2, name='B')

        assert WordSetService.next_unplayed(test_user.id, course=LIVING_ENGLISH_COURSE)['set'].id == first.id
        add_result(db_session, test_user.id, first.id)
        assert WordSetService.next_unplayed(test_user.id, course=LIVING_ENGLISH_COURSE)['set'].id == second.id
        add_result(db_session, test_user.id, second.id)
        assert WordSetService.next_unplayed(test_user.id, course=LIVING_ENGLISH_COURSE) is None

    def test_entry_notes(self, db_session):
        living, words = make_living_set(db_session)
        notes = WordSetService.get_entry_notes(living.id)
        assert notes[words[0].id]['usage_note'] == PHRASES[0][2]
        assert notes[words[0].id]['example_translation'] == PHRASES[0][4]

    def test_entry_notes_empty_for_ordinary_set(self, db_session):
        general, _ = make_general_set(db_session)
        assert WordSetService.get_entry_notes(general.id) == {}

    def test_phrases_survive_get_words(self, db_session):
        """Multi-word dictionary rows are ordinary rows for the set machinery."""
        living, words = make_living_set(db_session)
        assert [w.id for w in WordSetService.get_words(living.id)] == [w.id for w in words]


class TestCataloguePage:
    def _unlock(self, monkeypatch, value):
        import app.study.services.living_english as gate
        monkeypatch.setattr(gate, 'living_english_unlocked', lambda user_id, db: value)

    def test_locked_learner_sees_when_it_opens_not_the_cards(
        self, authenticated_client, db_session, monkeypatch,
    ):
        living, _ = make_living_set(db_session)
        self._unlock(monkeypatch, False)
        html = authenticated_client.get('/study/sets').get_data(as_text=True)
        assert 'Живой английский' in html
        assert 'Откроется с модуля A2.05' in html
        assert f'/study/sets/{living.slug}' not in html

    def test_unlocked_learner_sees_the_section(self, authenticated_client, db_session, monkeypatch):
        living, _ = make_living_set(db_session)
        general, _ = make_general_set(db_session)
        self._unlock(monkeypatch, True)
        html = authenticated_client.get('/study/sets').get_data(as_text=True)
        assert f'/study/sets/{living.slug}' in html
        assert f'/study/sets/{general.slug}' in html

    def test_course_filter_narrows_the_page(self, authenticated_client, db_session, monkeypatch):
        living, _ = make_living_set(db_session)
        general, _ = make_general_set(db_session)
        self._unlock(monkeypatch, True)

        html = authenticated_client.get('/study/sets?course=living_english').get_data(as_text=True)
        assert f'/study/sets/{living.slug}' in html
        assert f'/study/sets/{general.slug}' not in html

        html = authenticated_client.get('/study/sets?course=general').get_data(as_text=True)
        assert f'/study/sets/{living.slug}' not in html
        assert f'/study/sets/{general.slug}' in html

    def test_no_section_without_living_sets(self, authenticated_client, db_session):
        make_general_set(db_session)
        html = authenticated_client.get('/study/sets').get_data(as_text=True)
        assert 'Откроется с модуля A2.05' not in html

    def test_detail_page_shows_usage_and_example(self, authenticated_client, db_session):
        living, _ = make_living_set(db_session)
        html = authenticated_client.get(f'/study/sets/{living.slug}').get_data(as_text=True)
        assert PHRASES[0][2] in html
        assert PHRASES[0][3] in html
        assert PHRASES[0][4] in html
        assert 'нейтрально' in html


class TestQuizUsageNotes:
    def test_questions_carry_the_usage_note(self, authenticated_client, db_session):
        living, _words = make_living_set(db_session)
        payload = authenticated_client.get(
            f'/study/api/get-quiz-questions?source=word_set&set={living.slug}'
        ).get_json()
        assert payload['questions']
        for question in payload['questions']:
            assert question['usage']['usage_note']
            assert question['usage']['example']

    def test_ordinary_set_questions_have_no_usage_key(self, authenticated_client, db_session):
        general, _ = make_general_set(db_session)
        payload = authenticated_client.get(
            f'/study/api/get-quiz-questions?source=word_set&set={general.slug}'
        ).get_json()
        assert payload['questions']
        assert all('usage' not in q for q in payload['questions'])


def _play(client, user_id, word_set, word):
    client.get(f'/study/quiz/set/{word_set.slug}')
    session = (
        StudySession.query
        .filter_by(user_id=user_id, session_type='quiz_word_set')
        .order_by(StudySession.id.desc())
        .first()
    )
    response = client.post('/study/api/submit-quiz-answer', json={
        'session_id': session.id, 'word_id': word.id,
        'direction': 'eng_to_rus', 'is_correct': True,
    })
    assert response.status_code == 200
    return session


def _complete(client, session, slug):
    return client.post('/study/api/complete-quiz', json={
        'session_id': session.id, 'set_slug': slug, 'source': 'word_set',
        'total_questions': 8, 'correct_answers': 7, 'time_taken': 40,
    })


def _living_xp_events(user_id):
    return StreakEvent.query.filter(
        StreakEvent.user_id == user_id,
        StreakEvent.event_type == 'xp_linear',
        StreakEvent.details['source'].astext == 'linear_living_english',
    ).all()


class TestLivingEnglishXP:
    def test_verified_run_pays_once_per_day(self, authenticated_client, db_session, test_user):
        first, first_words = make_living_set(db_session, sort_order=1)
        second, second_words = make_living_set(db_session, sort_order=2)

        session = _play(authenticated_client, test_user.id, first, first_words[0])
        body = _complete(authenticated_client, session, first.slug).get_json()
        assert body['living_english_xp'] > 0
        events = _living_xp_events(test_user.id)
        assert len(events) == 1
        assert events[0].details['set_id'] == first.id

        # A second unit the same day: recorded, but no second payout.
        session = _play(authenticated_client, test_user.id, second, second_words[0])
        body = _complete(authenticated_client, session, second.slug).get_json()
        assert body['living_english_xp'] == 0
        assert len(_living_xp_events(test_user.id)) == 1

    def test_ordinary_set_pays_no_living_english_xp(self, authenticated_client, db_session, test_user):
        general, words = make_general_set(db_session)
        session = _play(authenticated_client, test_user.id, general, words[0])
        body = _complete(authenticated_client, session, general.slug).get_json()
        assert body['living_english_xp'] == 0
        assert _living_xp_events(test_user.id) == []

    def test_bare_post_pays_nothing(self, authenticated_client, db_session, test_user):
        """Opening the quiz and posting the completion is not a played run."""
        living, _ = make_living_set(db_session)
        authenticated_client.get(f'/study/quiz/set/{living.slug}')
        session = (
            StudySession.query
            .filter_by(user_id=test_user.id, session_type='quiz_word_set')
            .order_by(StudySession.id.desc())
            .first()
        )
        body = _complete(authenticated_client, session, living.slug).get_json()
        assert body['living_english_xp'] == 0
        assert _living_xp_events(test_user.id) == []

    def test_slug_of_another_set_pays_nothing(self, authenticated_client, db_session, test_user):
        """The set comes from the pinned session, never from the posted slug."""
        general, words = make_general_set(db_session)
        living, _ = make_living_set(db_session)
        session = _play(authenticated_client, test_user.id, general, words[0])
        body = _complete(authenticated_client, session, living.slug).get_json()
        assert body['living_english_xp'] == 0
        assert _living_xp_events(test_user.id) == []


class TestUnlockGate:
    """Opens at module A2.05 of the main course, on the learner's own spine."""

    @pytest.fixture
    def a2(self, db_session):
        from app.curriculum.models import CEFRLevel

        level = CEFRLevel.query.filter_by(code='A2').first()
        if level is None:
            level = CEFRLevel(code='A2', name='A2', description='', order=2)
            db_session.add(level)
            db_session.commit()
        return level

    def _next_lesson(self, monkeypatch, level_order, number):
        import app.daily_plan.linear.progression as progression
        lesson = None
        if number is not None:
            lesson = SimpleNamespace(module=SimpleNamespace(
                number=number, level=SimpleNamespace(order=level_order),
            ))
        monkeypatch.setattr(progression, 'find_next_lesson_state', lambda user_id, db: (lesson, None))

    def test_locked_before_a2_05(self, db_session, test_user, a2, monkeypatch):
        from app.study.services.living_english import living_english_unlocked

        self._next_lesson(monkeypatch, a2.order, 4)
        assert living_english_unlocked(test_user.id, real_db) is False

    def test_open_at_a2_05(self, db_session, test_user, a2, monkeypatch):
        from app.study.services.living_english import living_english_unlocked

        self._next_lesson(monkeypatch, a2.order, 5)
        assert living_english_unlocked(test_user.id, real_db) is True

    def test_open_on_a_higher_level(self, db_session, test_user, a2, monkeypatch):
        from app.study.services.living_english import living_english_unlocked

        self._next_lesson(monkeypatch, a2.order + 1, 1)
        assert living_english_unlocked(test_user.id, real_db) is True

    def test_spine_ended_after_a2_04_counts_as_reached(self, db_session, test_user, a2, monkeypatch):
        """No next lesson (A2.05 not published yet): the finished A2.04 decides."""
        from app.curriculum.models import LessonProgress, Lessons, Module
        from app.study.services.living_english import living_english_unlocked

        self._next_lesson(monkeypatch, None, None)
        assert living_english_unlocked(test_user.id, real_db) is False

        module = Module(level_id=a2.id, number=4, title='A2.04', description='', raw_content={})
        db_session.add(module)
        db_session.flush()
        lesson = Lessons(module_id=module.id, number=1, title='L1', type='vocabulary', content={})
        db_session.add(lesson)
        db_session.flush()
        db_session.add(LessonProgress(
            user_id=test_user.id, lesson_id=lesson.id, status='completed', score=100.0,
            completed_at=datetime.now(UTC).replace(tzinfo=None),
        ))
        db_session.commit()
        assert living_english_unlocked(test_user.id, real_db) is True
