"""The «Живой английский» plan item (D46).

Optional only, every other study day, opens at A2, offered in every
explanation language that translates enough of a set, never the minimum
filler, never part of ``day_secured`` or the perfect-day predicate.
"""
from __future__ import annotations

import pytest

from app.daily_plan.items.living_english import build_living_english_item
from app.daily_plan.items.word_set_quiz import build_word_set_quiz_item
from app.daily_plan.plan import (
    COMPLETED_TODAY_MAX,
    CONTINUATION_QUEUE_MIN,
    OPTIONAL_MAX,
    _OPTIONAL_PRIORITY,
    get_daily_plan,
)
from app.study.models import LIVING_ENGLISH_COURSE
from app.study.services.living_english import (
    LIVING_ENGLISH_EVERY_N_DAYS,
    LIVING_ENGLISH_MIN_TRANSLATED_ENTRIES,
)
from app.utils.db import db as real_db
from tests.daily_plan.test_word_set_quiz_slot import _make_user
from tests.study.test_living_english_sets import (
    PHRASES,
    add_result,
    make_general_set,
    make_living_set,
    set_locale,
    study_day,
)


@pytest.fixture
def unlocked(monkeypatch):
    import app.study.services.living_english as gate
    monkeypatch.setattr(gate, 'living_english_unlocked', lambda user_id, db: True)


@pytest.fixture
def locked(monkeypatch):
    import app.study.services.living_english as gate
    monkeypatch.setattr(gate, 'living_english_unlocked', lambda user_id, db: False)


class TestConstants:
    def test_every_other_day(self):
        assert LIVING_ENGLISH_EVERY_N_DAYS == 2

    def test_minimum_translated_entries(self):
        assert LIVING_ENGLISH_MIN_TRANSLATED_ENTRIES >= 8


class TestBuilder:
    def test_none_without_living_sets(self, db_session, unlocked):
        user = _make_user(db_session)
        make_general_set(db_session)
        assert build_living_english_item(user.id, real_db) is None

    def test_none_before_a2(self, db_session, locked):
        user = _make_user(db_session)
        make_living_set(db_session)
        assert build_living_english_item(user.id, real_db) is None

    def test_offers_the_first_unplayed_unit(self, db_session, unlocked):
        user = _make_user(db_session)
        first, _ = make_living_set(db_session, sort_order=1)
        make_living_set(db_session, sort_order=2)

        item = build_living_english_item(user.id, real_db)
        assert item is not None
        assert item.section == 'optional'
        assert item.kind == 'living_english'
        assert item.id == f'living_english:{first.slug}'
        assert item.url == f'/study/quiz/set/{first.slug}'
        assert item.completion_signal == 'living_english_done'
        assert item.completed is False
        assert item.eta_minutes == 4
        assert item.data['phrase_count'] == len(PHRASES)
        assert item.title == f'Живой английский: {first.name}'
        assert item.subtitle == '10 фраз · новая тема'

    def test_small_set_is_not_offered(self, db_session, unlocked):
        user = _make_user(db_session)
        make_living_set(db_session, phrases=PHRASES[:LIVING_ENGLISH_MIN_TRANSLATED_ENTRIES - 1])
        assert build_living_english_item(user.id, real_db) is None

    def test_unit_finished_today_stays_as_done(self, db_session, unlocked):
        user = _make_user(db_session)
        first, _ = make_living_set(db_session, sort_order=1)
        make_living_set(db_session, sort_order=2)

        add_result(real_db.session, user.id, first.id)
        item = build_living_english_item(user.id, real_db)
        assert item.completed is True
        assert item.id == f'living_english:{first.slug}'
        assert item.eta_minutes == 0
        assert item.subtitle.endswith('пройдено сегодня')

    def test_rest_day_after_a_finished_unit(self, db_session, unlocked):
        user = _make_user(db_session)
        first, _ = make_living_set(db_session, sort_order=1)
        make_living_set(db_session, sort_order=2)

        add_result(real_db.session, user.id, first.id, when=study_day(user.id, 1))
        assert build_living_english_item(user.id, real_db) is None

    def test_offered_again_the_day_after_the_rest_day(self, db_session, unlocked):
        user = _make_user(db_session)
        first, _ = make_living_set(db_session, sort_order=1)
        second, _ = make_living_set(db_session, sort_order=2)

        add_result(real_db.session, user.id, first.id, when=study_day(user.id, 2))
        item = build_living_english_item(user.id, real_db)
        assert item.completed is False
        assert item.id == f'living_english:{second.slug}'

    def test_finished_on_a_rest_day_still_shows_done(self, db_session, unlocked):
        """A unit finished today shows as done even when yesterday was a unit day."""
        user = _make_user(db_session)
        first, _ = make_living_set(db_session, sort_order=1)
        second, _ = make_living_set(db_session, sort_order=2)
        add_result(real_db.session, user.id, first.id, when=study_day(user.id, 1))
        add_result(real_db.session, user.id, second.id)
        item = build_living_english_item(user.id, real_db)
        assert item.completed is True and item.id == f'living_english:{second.slug}'

    def test_gone_once_every_unit_is_played(self, db_session, unlocked):
        user = _make_user(db_session)
        only, _ = make_living_set(db_session)
        add_result(real_db.session, user.id, only.id, when=study_day(user.id, 3))
        assert build_living_english_item(user.id, real_db) is None

    def test_items_do_not_close_each_other(self, db_session, unlocked):
        """One quiz closes one card: the two items read their own courses."""
        user = _make_user(db_session)
        make_living_set(db_session)
        general, _ = make_general_set(db_session)

        add_result(real_db.session, user.id, general.id)
        assert build_word_set_quiz_item(user.id, real_db).completed is True
        assert build_living_english_item(user.id, real_db).completed is False

    def test_ordinary_item_never_suggests_a_living_set(self, db_session, unlocked):
        user = _make_user(db_session)
        make_living_set(db_session)
        assert build_word_set_quiz_item(user.id, real_db) is None


class TestLocales:
    def test_french_learner_gets_a_translated_unit(self, db_session, unlocked):
        user = _make_user(db_session)
        set_locale(db_session, user, 'fr-FR')
        make_living_set(db_session, sort_order=1, fr=7)  # too thin in French
        second, _ = make_living_set(db_session, sort_order=2, fr=8, fr_name='Expressions')

        item = build_living_english_item(user.id, real_db)
        assert item.id == f'living_english:{second.slug}'
        assert item.title == 'Anglais vivant: Expressions'
        assert item.subtitle == '8 expressions · nouveau thème'
        assert item.data['phrase_count'] == 8

    def test_untranslated_locale_gets_nothing(self, db_session, unlocked):
        user = _make_user(db_session)
        set_locale(db_session, user, 'pt-BR')
        make_living_set(db_session, fr=10)
        assert build_living_english_item(user.id, real_db) is None

    def test_regional_locale_reads_its_base(self, db_session, unlocked):
        from app.study.models import WordSetTranslation, WordSetWord, WordSetWordTranslation

        user = _make_user(db_session)
        set_locale(db_session, user, 'es-419')
        living, _ = make_living_set(db_session)
        real_db.session.add(WordSetTranslation(set_id=living.id, locale='es-ES', name='Modismos'))
        for index, entry in enumerate(WordSetWord.query.filter_by(set_id=living.id)):
            real_db.session.add(WordSetWordTranslation(
                word_set_word_id=entry.id, locale='es-ES', translation=f'frase {index}',
            ))
        real_db.session.commit()

        item = build_living_english_item(user.id, real_db)
        assert item.title == 'Inglés vivo: Modismos'
        assert item.data['phrase_count'] == 10

    def test_non_russian_plan_carries_the_item(self, db_session, unlocked):
        user = _make_user(db_session)
        set_locale(db_session, user, 'fr-FR')
        living, _ = make_living_set(db_session, fr=10)

        plan = get_daily_plan(user.id, real_db)
        optional = [item for item in plan.get('optional', []) if item['kind'] == 'living_english']
        assert [item['id'] for item in optional] == [f'living_english:{living.slug}']


class TestOptionalBudget:
    def test_no_overflow_by_construction(self):
        """phrase review + one card per source + completed cards + queue floor."""
        assert 1 + len(_OPTIONAL_PRIORITY) + COMPLETED_TODAY_MAX + CONTINUATION_QUEUE_MIN == OPTIONAL_MAX

    def test_priority_places_it_after_word_set_quiz_before_challenge(self):
        order = list(_OPTIONAL_PRIORITY)
        assert order.index('word_set_quiz') < order.index('living_english') < order.index('challenge')


class TestPlanIntegration:
    def test_lands_in_optional_never_in_required(self, db_session, unlocked):
        user = _make_user(db_session)
        living, _ = make_living_set(db_session)

        plan = get_daily_plan(user.id, real_db)

        assert 'living_english' not in {item['kind'] for item in plan.get('required', [])}
        optional = [item for item in plan.get('optional', []) if item['kind'] == 'living_english']
        assert [item['id'] for item in optional] == [f'living_english:{living.slug}']

    def test_rest_day_plan_has_no_item(self, db_session, unlocked):
        user = _make_user(db_session)
        first, _ = make_living_set(db_session, sort_order=1)
        make_living_set(db_session, sort_order=2)
        add_result(real_db.session, user.id, first.id, when=study_day(user.id, 1))

        plan = get_daily_plan(user.id, real_db)
        assert 'living_english' not in {item['kind'] for item in plan.get('optional', [])}

    def test_minimum_filler_never_picks_a_living_set(self, db_session, unlocked):
        from app.daily_plan.plan_builder import _minimum_filler_item_dict

        user = _make_user(db_session)
        living, _ = make_living_set(db_session)
        filler = _minimum_filler_item_dict(user.id, real_db)
        assert filler is None or living.slug not in (filler.get('url') or '')
        assert filler is None or filler['kind'] != 'living_english'

    def test_incomplete_item_does_not_hold_the_day_open(self):
        from app.daily_plan.service import compute_day_secured_from_activity

        plan = {
            '_plan_meta': {'effective_mode': 'unified', 'user_id': 1},
            'required': [{'id': 'curriculum:lesson:1', 'kind': 'curriculum', 'completed': True}],
            'optional': [{'id': 'living_english:x', 'kind': 'living_english', 'completed': False}],
        }
        assert compute_day_secured_from_activity(plan, {'curriculum:lesson:1': True}) is True


class TestSnapshotBranches:
    def test_completion_branch(self, db_session):
        from app.daily_plan.snapshot import _is_item_completed

        user = _make_user(db_session)
        living, _ = make_living_set(db_session)
        item = {'id': f'living_english:{living.slug}', 'kind': 'living_english',
                'data': {'set_slug': living.slug}}
        assert _is_item_completed(user.id, item, real_db) is False
        add_result(real_db.session, user.id, living.id)
        assert _is_item_completed(user.id, item, real_db) is True

    def test_unreachable_branch(self, db_session):
        from app.daily_plan.snapshot import _item_unreachable

        user = _make_user(db_session)
        living, _ = make_living_set(db_session)
        item = {'id': f'living_english:{living.slug}', 'kind': 'living_english', 'data': {}}
        assert _item_unreachable(user.id, item, real_db) is False

        living.is_published = False
        real_db.session.commit()
        assert _item_unreachable(user.id, item, real_db) is True


class TestXP:
    def test_award_is_idempotent_per_day(self, db_session):
        from app.achievements.xp_service import LINEAR_XP
        from app.daily_plan.linear.xp import maybe_award_living_english_xp

        user = _make_user(db_session)
        assert LINEAR_XP['linear_living_english'] == 10

        first = maybe_award_living_english_xp(user.id, set_id=7, db_session=real_db)
        assert first is not None and first.xp_awarded >= 10
        assert maybe_award_living_english_xp(user.id, set_id=8, db_session=real_db) is None

    def test_course_constant(self):
        assert LIVING_ENGLISH_COURSE == 'living_english'
