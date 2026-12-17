"""«Живой английский» (D46): companion-course word sets.

Covers the read side (course filter, per-entry usage notes, per-locale texts),
the plan-only access rule (no catalogue listing, 404 unless today's plan
offers the unit), quiz localisation, the A2 unlock gate and the
server-verified XP paid when a Living English quiz completes.
"""
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.achievements.models import StreakEvent
from app.study.models import (
    LIVING_ENGLISH_COURSE,
    StudySession,
    WordSet,
    WordSetQuizResult,
    WordSetTranslation,
    WordSetWord,
    WordSetWordTranslation,
)
from app.study.services import WordSetService
from app.study.services.word_set_service import RUSSIAN_CHAIN, learner_set_locales
from app.utils.db import db as real_db
from app.words.models import CollectionWords

# english, russian, usage, example, example translation, French translation
PHRASES = [
    ('a piece of cake', 'проще простого', 'нейтрально, о задаче или экзамене',
     'The test was a piece of cake.', 'Тест оказался проще простого.', 'simple comme bonjour'),
    ('not my cup of tea', 'не моё', 'вежливо о том, что не нравится',
     'Horror films are not my cup of tea.', 'Фильмы ужасов — не моё.', 'pas mon truc'),
    ('easier said than done', 'легко сказать', 'когда задача сложнее, чем кажется',
     'Get up at six? Easier said than done.', 'Вставать в шесть? Легко сказать.', 'plus facile à dire qu’à faire'),
    ('break the ice', 'растопить лёд', 'начать разговор',
     'A joke can break the ice.', 'Шутка помогает растопить лёд.', 'briser la glace'),
    ('hit the books', 'засесть за учёбу', 'о подготовке к экзамену',
     'I need to hit the books tonight.', 'Сегодня надо засесть за учёбу.', 'se mettre à réviser'),
    ('under the weather', 'неважно себя чувствовать', 'о лёгкой простуде',
     'I feel a bit under the weather.', 'Мне немного нездоровится.', 'ne pas être dans son assiette'),
    ('spill the beans', 'проболтаться', 'выдать секрет',
     'Who spilled the beans?', 'Кто проболтался?', 'vendre la mèche'),
    ('call it a day', 'закругляться', 'закончить работу на сегодня',
     "Let's call it a day.", 'Давай закругляться.', 'en rester là'),
    ('on the same page', 'понимать друг друга', 'об общем понимании',
     'Are we on the same page?', 'Мы понимаем друг друга?', 'sur la même longueur d’onde'),
    ('cut corners', 'халтурить', 'делать кое-как',
     "Don't cut corners.", 'Не халтурь.', 'bâcler le travail'),
]


def make_living_set(
    db_session, *, sort_order=0, published=True, name='Идиомы: еда', notes=True,
    fr: int = 0, fr_name: str | None = 'Expressions', phrases=PHRASES,
):
    """A Living English set; ``fr`` entries get a French translation."""
    suffix = uuid.uuid4().hex[:8]
    word_set = WordSet(
        slug=f'le-{suffix}', name=name, icon='🍰', accent='amber',
        is_published=published, course=LIVING_ENGLISH_COURSE, sort_order=sort_order,
    )
    db_session.add(word_set)
    db_session.flush()
    if fr and fr_name:
        db_session.add(WordSetTranslation(set_id=word_set.id, locale='fr-FR', name=fr_name))
    words = []
    for index, (eng, rus, usage, example, example_tr, french) in enumerate(phrases):
        word = CollectionWords(
            english_word=f'{eng} {suffix}', russian_word=rus, level='A2', item_type='idiom',
        )
        db_session.add(word)
        db_session.flush()
        entry = WordSetWord(
            set_id=word_set.id, word_id=word.id, order_index=index,
            usage_note=usage if notes else None,
            example=example if notes else None,
            example_translation=example_tr if notes else None,
            register='neutral' if notes else None,
        )
        db_session.add(entry)
        db_session.flush()
        if index < fr:
            db_session.add(WordSetWordTranslation(
                word_set_word_id=entry.id, locale='fr-FR', translation=french,
                usage_note=f'note fr {index}', example_translation=f'exemple {index}',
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


def study_day(user_id, days_ago):
    """A moment inside the study day ``days_ago`` days before today (naive UTC)."""
    from app.utils.time_utils import day_to_naive_utc

    return day_to_naive_utc(user_id, real_db.session, days_ahead=-days_ago) + timedelta(hours=1)


def set_locale(db_session, user, locale):
    """Switch the learner's explanation language (the locale row must exist).

    Regional rows are created without ``base_locale`` on purpose: the set
    chain then has to fall back to the built-in regional bases.
    """
    from app.curriculum.models import ExplanationLocale

    for code in ('ru', locale):
        if db_session.get(ExplanationLocale, code) is None:
            db_session.add(ExplanationLocale(code=code, name=code, enabled=True))
            db_session.flush()
    user.explanation_locale = locale
    db_session.commit()


@pytest.fixture
def unlocked(monkeypatch):
    import app.study.services.living_english as gate
    monkeypatch.setattr(gate, 'living_english_unlocked', lambda user_id, db: True)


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

    def test_course_window_reads_previous_study_days_only(self, db_session, test_user):
        living, _ = make_living_set(db_session)
        window = lambda days: WordSetService.course_completed_in_previous_days(  # noqa: E731
            test_user.id, course=LIVING_ENGLISH_COURSE, days=days,
        )
        add_result(db_session, test_user.id, living.id)  # today: outside the window
        assert window(1) is False
        add_result(db_session, test_user.id, living.id, when=study_day(test_user.id, 2))
        assert window(1) is False and window(2) is True
        assert window(0) is False


class TestLocales:
    def test_russian_learner_reads_the_base(self, db_session, test_user):
        set_locale(db_session, test_user, 'ru')
        assert learner_set_locales(test_user.id) == RUSSIAN_CHAIN

    @pytest.mark.parametrize(('locale', 'chain'), [
        ('en', ('en',)),
        ('fr-FR', ('fr-FR',)),
        ('es-419', ('es-419', 'es-ES')),
        ('pt-PT', ('pt-PT', 'pt-BR')),
    ])
    def test_regional_locales_fall_back_to_their_base(self, db_session, test_user, locale, chain):
        set_locale(db_session, test_user, locale)
        assert learner_set_locales(test_user.id) == chain

    def test_untranslated_entries_are_skipped(self, db_session):
        living, words = make_living_set(db_session, fr=3)
        served = WordSetService.get_words(living.id, ('fr-FR',))
        assert [w.id for w in served] == [w.id for w in words[:3]]
        assert [w.russian_word for w in served] == [p[5] for p in PHRASES[:3]]

    def test_regional_locale_merges_field_by_field(self, db_session):
        living, words = make_living_set(db_session)
        entry = WordSetWord.query.filter_by(set_id=living.id, word_id=words[0].id).one()
        real_db.session.add(WordSetWordTranslation(
            word_set_word_id=entry.id, locale='es-ES', translation='pan comido',
            usage_note='nota es', example_translation='ejemplo es',
        ))
        real_db.session.add(WordSetWordTranslation(
            word_set_word_id=entry.id, locale='es-419', usage_note='nota 419',
        ))
        real_db.session.commit()

        chain = ('es-419', 'es-ES')
        assert [w.russian_word for w in WordSetService.get_words(living.id, chain)] == ['pan comido']
        note = WordSetService.get_entry_notes(living.id, chain)[words[0].id]
        assert note['usage_note'] == 'nota 419'
        assert note['example_translation'] == 'ejemplo es'
        assert note['example'] == PHRASES[0][3]
        # No Russian leaks into another locale's notes.
        assert WordSetService.get_entry_notes(living.id, chain)[words[1].id]['usage_note'] is None

    def test_counts_and_names_follow_the_chain(self, db_session, test_user):
        living, _ = make_living_set(db_session, fr=5, fr_name='Idiomes')
        entry = next(
            e for e in WordSetService.list_published(test_user.id, course=LIVING_ENGLISH_COURSE, locales=('fr-FR',))
            if e['set'].id == living.id
        )
        assert entry['word_count'] == 5
        assert entry['set'].name == 'Idiomes'
        assert living.name == 'Идиомы: еда'  # the base row is untouched

    def test_next_unplayed_needs_enough_translations_and_a_name(self, db_session, test_user):
        make_living_set(db_session, sort_order=1, fr=7)
        make_living_set(db_session, sort_order=2, fr=10, fr_name=None)
        third, _ = make_living_set(db_session, sort_order=3, fr=8)
        entry = WordSetService.next_unplayed(
            test_user.id, course=LIVING_ENGLISH_COURSE, locales=('fr-FR',), min_words=8,
        )
        assert entry['set'].id == third.id


class TestCataloguePage:
    def test_living_sets_are_not_listed(self, authenticated_client, db_session, unlocked):
        living, _ = make_living_set(db_session)
        general, _ = make_general_set(db_session)
        html = authenticated_client.get('/study/sets').get_data(as_text=True)
        assert f'/study/sets/{general.slug}' in html
        assert living.slug not in html
        assert 'Живой английский' not in html

    def test_course_filter_is_gone(self, authenticated_client, db_session, unlocked):
        living, _ = make_living_set(db_session)
        html = authenticated_client.get('/study/sets?course=living_english').get_data(as_text=True)
        assert living.slug not in html
        assert 'wset-filter' not in html


class TestPlanOnlyAccess:
    """A Living English set opens only as today's plan unit (or after finishing it today)."""

    def _paths(self, slug):
        return [
            f'/study/sets/{slug}',
            f'/study/quiz/set/{slug}',
            f'/study/api/get-quiz-questions?source=word_set&set={slug}',
        ]

    def test_not_offered_set_is_404(self, authenticated_client, db_session, unlocked):
        make_living_set(db_session, sort_order=1)
        second, _ = make_living_set(db_session, sort_order=2)
        for path in self._paths(second.slug):
            assert authenticated_client.get(path).status_code == 404, path
        assert authenticated_client.post(f'/study/sets/{second.slug}/add').status_code == 404

    def test_locked_learner_gets_404(self, authenticated_client, db_session, monkeypatch):
        import app.study.services.living_english as gate
        monkeypatch.setattr(gate, 'living_english_unlocked', lambda user_id, db: False)
        living, _ = make_living_set(db_session)
        assert authenticated_client.get(f'/study/sets/{living.slug}').status_code == 404

    def test_offered_set_opens(self, authenticated_client, db_session, unlocked):
        offered, _ = make_living_set(db_session, sort_order=1)
        for path in self._paths(offered.slug):
            assert authenticated_client.get(path).status_code == 200, path

    def test_rest_day_closes_every_set(self, authenticated_client, db_session, test_user, unlocked):
        first, _ = make_living_set(db_session, sort_order=1)
        second, _ = make_living_set(db_session, sort_order=2)
        add_result(db_session, test_user.id, first.id, when=study_day(test_user.id, 1))
        for slug in (first.slug, second.slug):
            assert authenticated_client.get(f'/study/sets/{slug}').status_code == 404

    def test_finished_today_stays_open(self, authenticated_client, db_session, test_user, unlocked):
        first, _ = make_living_set(db_session, sort_order=1)
        second, _ = make_living_set(db_session, sort_order=2)
        add_result(db_session, test_user.id, first.id)
        for path in self._paths(first.slug):
            assert authenticated_client.get(path).status_code == 200, path
        assert authenticated_client.get(f'/study/sets/{second.slug}').status_code == 404

    def test_admin_keeps_access(self, admin_client, admin_user, db_session, monkeypatch):
        admin_user.onboarding_completed = True
        db_session.commit()
        from app.modules.service import ModuleService

        monkeypatch.setattr(ModuleService, 'is_module_enabled_for_user', lambda *a, **k: True)
        make_living_set(db_session, sort_order=1)
        second, _ = make_living_set(db_session, sort_order=2, published=False)
        for path in self._paths(second.slug):
            assert admin_client.get(path).status_code == 200, path

    def test_general_sets_are_unaffected(self, authenticated_client, db_session):
        general, _ = make_general_set(db_session)
        for path in self._paths(general.slug):
            assert authenticated_client.get(path).status_code == 200, path

    def test_detail_page_shows_usage_and_example(self, authenticated_client, db_session, unlocked):
        living, _ = make_living_set(db_session)
        html = authenticated_client.get(f'/study/sets/{living.slug}').get_data(as_text=True)
        assert PHRASES[0][2] in html
        assert PHRASES[0][3] in html
        assert PHRASES[0][4] in html
        assert 'нейтрально' in html

    def test_result_screen_offers_add_to_study(self, authenticated_client, db_session, unlocked):
        living, _ = make_living_set(db_session)
        html = authenticated_client.get(f'/study/quiz/set/{living.slug}').get_data(as_text=True)
        assert f'/study/sets/{living.slug}/add' in html
        assert 'Добавить фразы в изучение' in html

    def test_ordinary_result_screen_has_no_add_form(self, authenticated_client, db_session):
        general, _ = make_general_set(db_session)
        html = authenticated_client.get(f'/study/quiz/set/{general.slug}').get_data(as_text=True)
        assert 'id="add-to-study-form"' not in html

    def test_add_after_finishing_works(self, authenticated_client, db_session, test_user, unlocked):
        living, words = make_living_set(db_session)
        add_result(db_session, test_user.id, living.id)
        response = authenticated_client.post(
            f'/study/sets/{living.slug}/add', headers={'X-Requested-With': 'XMLHttpRequest'},
        )
        assert response.status_code == 200
        assert response.get_json()['added_count'] == len(words)


class TestNativeGate:
    def test_native_set_quiz_applies_the_gate(self, app, db_session, test_user, monkeypatch):
        import app.study.services.living_english as gate
        from app.api.native_activities import _prepare
        from app.api.native_lessons import NativeLessonError
        from app.modules.service import ModuleService

        monkeypatch.setattr(ModuleService, 'is_module_enabled_for_user', lambda *a, **k: True)
        monkeypatch.setattr(gate, 'living_english_unlocked', lambda user_id, db: True)
        make_living_set(db_session, sort_order=1)
        second, _ = make_living_set(db_session, sort_order=2)

        with app.test_request_context():
            from flask import g
            g._login_user = test_user
            try:
                with pytest.raises(NativeLessonError) as raised:
                    _prepare('word_set_quiz', f'word_set_quiz:{second.slug}')
            finally:
                g.pop('_login_user', None)
        assert raised.value.status == 404


class TestQuizUsageNotes:
    def test_questions_carry_the_usage_note(self, authenticated_client, db_session, unlocked):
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


class TestQuizLocale:
    def test_french_learner_quiz_is_french_throughout(
        self, authenticated_client, db_session, test_user, unlocked, monkeypatch,
    ):
        set_locale(db_session, test_user, 'fr-FR')
        living, _ = make_living_set(db_session, fr=9)
        french = {p[5] for p in PHRASES[:9]}

        import app.study.services.quiz_service as quiz_service
        monkeypatch.setattr(quiz_service.random, 'choice', lambda seq: 'multiple_choice')

        payload = authenticated_client.get(
            f'/study/api/get-quiz-questions?source=word_set&set={living.slug}&count=40'
        ).get_json()
        assert payload['status'] == 'success'
        questions = payload['questions']
        assert len(questions) == 18  # 9 translated entries, two directions; the 10th is skipped
        for question in questions:
            if question['direction'] == 'eng_to_rus':
                assert question['answer'] in french
                assert question['question_label'] == 'Traduisez en français :'
                assert set(question['options']) <= french
            else:
                assert question['text'] in french
            assert question['hint'].startswith('Commence par')
            assert question['usage']['usage_note'].startswith('note fr')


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
    def test_verified_run_pays_once_per_day(self, authenticated_client, db_session, test_user, unlocked):
        first, first_words = make_living_set(db_session, sort_order=1)

        session = _play(authenticated_client, test_user.id, first, first_words[0])
        body = _complete(authenticated_client, session, first.slug).get_json()
        assert body['living_english_xp'] > 0
        events = _living_xp_events(test_user.id)
        assert len(events) == 1
        assert events[0].details['set_id'] == first.id

        # «Ещё раз» on the same day: recorded, but no second payout.
        session = _play(authenticated_client, test_user.id, first, first_words[1])
        body = _complete(authenticated_client, session, first.slug).get_json()
        assert body['living_english_xp'] == 0
        assert len(_living_xp_events(test_user.id)) == 1

    def test_ordinary_set_pays_no_living_english_xp(self, authenticated_client, db_session, test_user):
        general, words = make_general_set(db_session)
        session = _play(authenticated_client, test_user.id, general, words[0])
        body = _complete(authenticated_client, session, general.slug).get_json()
        assert body['living_english_xp'] == 0
        assert _living_xp_events(test_user.id) == []

    def test_bare_post_pays_nothing(self, authenticated_client, db_session, test_user, unlocked):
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

    def test_slug_of_another_set_pays_nothing(self, authenticated_client, db_session, test_user, unlocked):
        """The set comes from the pinned session, never from the posted slug."""
        general, words = make_general_set(db_session)
        living, _ = make_living_set(db_session)
        session = _play(authenticated_client, test_user.id, general, words[0])
        body = _complete(authenticated_client, session, living.slug).get_json()
        assert body['living_english_xp'] == 0
        assert _living_xp_events(test_user.id) == []


class TestUnlockGate:
    """Opens at the start of A2, on the learner's own route."""

    @pytest.fixture
    def levels(self, db_session):
        from app.curriculum.models import CEFRLevel

        found = {}
        for code, order in (('A1', 1), ('A2', 2)):
            level = CEFRLevel.query.filter_by(code=code).first()
            if level is None:
                level = CEFRLevel(code=code, name=code, description='', order=order)
                db_session.add(level)
                db_session.commit()
            found[code] = level
        return found

    def _spine(self, monkeypatch, lesson_level=None, number=1, blocking=None):
        import app.daily_plan.linear.progression as progression
        lesson = None
        if lesson_level is not None:
            lesson = SimpleNamespace(module=SimpleNamespace(
                number=number, level=SimpleNamespace(order=lesson_level.order),
            ))
        monkeypatch.setattr(progression, 'find_next_lesson_state', lambda user_id, db: (lesson, blocking))

    def _complete_lesson_in(self, db_session, user, level, number=1):
        from app.curriculum.models import LessonProgress, Lessons, Module

        module = Module(level_id=level.id, number=number, title=f'{level.code}.{number}', description='', raw_content={})
        db_session.add(module)
        db_session.flush()
        lesson = Lessons(module_id=module.id, number=1, title='L1', type='vocabulary', content={})
        db_session.add(lesson)
        db_session.flush()
        db_session.add(LessonProgress(
            user_id=user.id, lesson_id=lesson.id, status='completed', score=100.0,
            completed_at=datetime.now(UTC).replace(tzinfo=None),
        ))
        db_session.commit()
        return module

    def test_locked_on_a1(self, db_session, test_user, levels, monkeypatch):
        from app.study.services.living_english import living_english_unlocked

        self._spine(monkeypatch, levels['A1'], 12)
        assert living_english_unlocked(test_user.id, real_db) is False

    def test_open_at_the_first_a2_module(self, db_session, test_user, levels, monkeypatch):
        from app.study.services.living_english import living_english_unlocked

        self._spine(monkeypatch, levels['A2'], 1)
        assert living_english_unlocked(test_user.id, real_db) is True

    def test_open_on_a_higher_level(self, db_session, test_user, levels, monkeypatch):
        from app.study.services.living_english import living_english_unlocked

        self._spine(monkeypatch, SimpleNamespace(order=levels['A2'].order + 1), 1)
        assert living_english_unlocked(test_user.id, real_db) is True

    def test_waiting_at_an_a2_gate_counts(self, db_session, test_user, levels, monkeypatch):
        from app.curriculum.models import Module
        from app.study.services.living_english import living_english_unlocked

        module = Module(level_id=levels['A2'].id, number=1, title='A2.01', description='', raw_content={})
        db_session.add(module)
        db_session.commit()
        self._spine(monkeypatch, blocking=module.id)
        assert living_english_unlocked(test_user.id, real_db) is True

    def test_blocked_inside_a1_stays_locked(self, db_session, test_user, levels, monkeypatch):
        from app.curriculum.models import Module
        from app.study.services.living_english import living_english_unlocked

        module = self._complete_lesson_in(db_session, test_user, levels['A1'], 3)
        blocked = Module(level_id=levels['A1'].id, number=4, title='A1.04', description='', raw_content={})
        db_session.add(blocked)
        db_session.commit()
        assert module is not None
        self._spine(monkeypatch, blocking=blocked.id)
        assert living_english_unlocked(test_user.id, real_db) is False

    def test_route_ended_before_a2_counts_as_reached(self, db_session, test_user, levels, monkeypatch):
        """Nothing left to take and A2 is not published for the route yet."""
        from app.study.services.living_english import living_english_unlocked

        self._spine(monkeypatch)
        assert living_english_unlocked(test_user.id, real_db) is False
        self._complete_lesson_in(db_session, test_user, levels['A1'], 12)
        assert living_english_unlocked(test_user.id, real_db) is True

    def test_placement_at_a2_counts(self, db_session, test_user, levels, monkeypatch):
        from app.study.services.living_english import living_english_unlocked

        self._spine(monkeypatch)
        test_user.onboarding_level = 'A2'
        db_session.commit()
        assert living_english_unlocked(test_user.id, real_db) is True
