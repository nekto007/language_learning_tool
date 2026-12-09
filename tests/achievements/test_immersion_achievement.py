"""Tests for immersion_daily achievement (Task 61).

Covers:
- immersion_daily granted when all 4 skills practiced in one day
- only 3 skills → not granted
- second call on same day → idempotent
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

from app.achievements.seed import seed_achievements
from app.achievements.services import check_immersion_achievement
from app.auth.models import User
from app.books.reading_session import UserReadingSession
from app.curriculum.models import (
    ListeningAttempt,
    PronunciationAttempt,
    UserWritingAttempt,
)
from app.study.models import Achievement, UserAchievement
from app.utils.time_utils import study_day_bounds_utc, study_day_date_for_tz
from tests.study_day_clock import study_day_clock as study_day_clock


BADGE_CODE = 'immersion_daily'


def _study_day_start(day_offset: int = 0) -> datetime:
    start, _ = study_day_bounds_utc('UTC', offset_days=-day_offset)
    return start


@pytest.fixture
def imm_user(db_session):
    suffix = uuid.uuid4().hex[:8]
    user = User(
        username=f'imm_{suffix}',
        email=f'imm_{suffix}@test.com',
        active=True,
    )
    user.set_password('test123')
    db_session.add(user)
    db_session.flush()
    return user


@pytest.fixture
def imm_badge(db_session):
    seed_achievements()
    db_session.flush()
    badge = Achievement.query.filter_by(code=BADGE_CODE).first()
    assert badge is not None, f"Badge '{BADGE_CODE}' not seeded"
    return badge


@pytest.fixture
def test_lesson_for_imm(db_session):
    from app.curriculum.models import Lessons, Module
    from app.curriculum.models import CEFRLevel

    level = CEFRLevel.query.first()
    if level is None:
        level = CEFRLevel(code='A1', name='Beginner', description='Beginner', order=1)
        db_session.add(level)
        db_session.flush()

    module = Module(
        level_id=level.id,
        number=99,
        title='Imm Test Module',
        description='',
        raw_content={'module': {'id': 99, 'title': 'T', 'lessons': []}},
        min_score_required=70,
        allow_skip_test=False,
        input_mode='mixed',
    )
    db_session.add(module)
    db_session.flush()

    lesson = Lessons(
        module_id=module.id,
        number=1,
        title='Imm Lesson',
        type='quiz',
        order=0,
        content={'questions': []},
    )
    db_session.add(lesson)
    db_session.flush()
    return lesson


@pytest.fixture
def test_chapter_for_imm(db_session):
    from app.books.models import Book, Chapter

    book = Book(title='Imm Book', author='A', level='A1', chapters_cnt=1)
    db_session.add(book)
    db_session.flush()

    chapter = Chapter(
        book_id=book.id,
        chap_num=1,
        title='Imm Chapter',
        words=50,
        text_raw='Test.',
    )
    db_session.add(chapter)
    db_session.flush()
    return chapter


def _add_listening(db_session, user_id, lesson_id, created_at=None):
    row = ListeningAttempt(
        user_id=user_id,
        lesson_id=lesson_id,
        score=80.0,
        replay_count=0,
        created_at=created_at or _study_day_start().replace(tzinfo=None),
    )
    db_session.add(row)
    db_session.flush()
    return row


def _add_writing(db_session, user_id, lesson_id, created_at=None):
    row = UserWritingAttempt(
        user_id=user_id,
        lesson_id=lesson_id,
        response_text='Test response text for the writing exercise.',
        word_count=8,
        checklist_completed=True,
        created_at=created_at or _study_day_start().replace(tzinfo=None),
    )
    db_session.add(row)
    db_session.flush()
    return row


def _add_speaking(db_session, user_id, created_at=None):
    row = PronunciationAttempt(
        user_id=user_id,
        word='hello',
        recognized_text='hello',
        matched=True,
        created_at=created_at or _study_day_start().replace(tzinfo=None),
    )
    db_session.add(row)
    db_session.flush()
    return row


def _add_reading(db_session, user_id, chapter_id, started_at=None):
    started_at = started_at or _study_day_start()
    row = UserReadingSession(
        user_id=user_id,
        chapter_id=chapter_id,
        started_at=started_at,
        ended_at=started_at + timedelta(minutes=5),
        offset_delta=0.1,
    )
    db_session.add(row)
    db_session.flush()
    return row


class TestImmersionAllFour:
    def test_all_four_grants_badge(
        self, db_session, imm_user, imm_badge, test_lesson_for_imm, test_chapter_for_imm
    ):
        _add_listening(db_session, imm_user.id, test_lesson_for_imm.id)
        _add_writing(db_session, imm_user.id, test_lesson_for_imm.id)
        _add_speaking(db_session, imm_user.id)
        _add_reading(db_session, imm_user.id, test_chapter_for_imm.id)

        awarded = check_immersion_achievement(imm_user.id, study_day_date_for_tz('UTC'), db_session)
        codes = {a.code for a in awarded}
        assert BADGE_CODE in codes

    def test_idempotent_second_call(
        self, db_session, imm_user, imm_badge, test_lesson_for_imm, test_chapter_for_imm
    ):
        _add_listening(db_session, imm_user.id, test_lesson_for_imm.id)
        _add_writing(db_session, imm_user.id, test_lesson_for_imm.id)
        _add_speaking(db_session, imm_user.id)
        _add_reading(db_session, imm_user.id, test_chapter_for_imm.id)

        check_immersion_achievement(imm_user.id, study_day_date_for_tz('UTC'), db_session)
        awarded2 = check_immersion_achievement(imm_user.id, study_day_date_for_tz('UTC'), db_session)
        assert awarded2 == []

    def test_badge_row_created_in_db(
        self, db_session, imm_user, imm_badge, test_lesson_for_imm, test_chapter_for_imm
    ):
        _add_listening(db_session, imm_user.id, test_lesson_for_imm.id)
        _add_writing(db_session, imm_user.id, test_lesson_for_imm.id)
        _add_speaking(db_session, imm_user.id)
        _add_reading(db_session, imm_user.id, test_chapter_for_imm.id)

        check_immersion_achievement(imm_user.id, study_day_date_for_tz('UTC'), db_session)
        ua = UserAchievement.query.filter_by(
            user_id=imm_user.id, achievement_id=imm_badge.id
        ).first()
        assert ua is not None


class TestImmersionOnlyThree:
    def test_no_listening_no_badge(
        self, db_session, imm_user, imm_badge, test_lesson_for_imm, test_chapter_for_imm
    ):
        _add_writing(db_session, imm_user.id, test_lesson_for_imm.id)
        _add_speaking(db_session, imm_user.id)
        _add_reading(db_session, imm_user.id, test_chapter_for_imm.id)

        awarded = check_immersion_achievement(imm_user.id, study_day_date_for_tz('UTC'), db_session)
        assert awarded == []

    def test_no_writing_no_badge(
        self, db_session, imm_user, imm_badge, test_lesson_for_imm, test_chapter_for_imm
    ):
        _add_listening(db_session, imm_user.id, test_lesson_for_imm.id)
        _add_speaking(db_session, imm_user.id)
        _add_reading(db_session, imm_user.id, test_chapter_for_imm.id)

        awarded = check_immersion_achievement(imm_user.id, study_day_date_for_tz('UTC'), db_session)
        assert awarded == []

    def test_no_speaking_no_badge(
        self, db_session, imm_user, imm_badge, test_lesson_for_imm, test_chapter_for_imm
    ):
        _add_listening(db_session, imm_user.id, test_lesson_for_imm.id)
        _add_writing(db_session, imm_user.id, test_lesson_for_imm.id)
        _add_reading(db_session, imm_user.id, test_chapter_for_imm.id)

        awarded = check_immersion_achievement(imm_user.id, study_day_date_for_tz('UTC'), db_session)
        assert awarded == []

    def test_no_reading_no_badge(
        self, db_session, imm_user, imm_badge, test_lesson_for_imm, test_chapter_for_imm
    ):
        _add_listening(db_session, imm_user.id, test_lesson_for_imm.id)
        _add_writing(db_session, imm_user.id, test_lesson_for_imm.id)
        _add_speaking(db_session, imm_user.id)

        awarded = check_immersion_achievement(imm_user.id, study_day_date_for_tz('UTC'), db_session)
        assert awarded == []

    def test_no_activity_no_badge(self, db_session, imm_user, imm_badge):
        awarded = check_immersion_achievement(imm_user.id, study_day_date_for_tz('UTC'), db_session)
        assert awarded == []


class TestImmersionDateBoundary:
    def test_yesterday_activity_does_not_count_for_today(
        self, db_session, imm_user, imm_badge, test_lesson_for_imm, test_chapter_for_imm
    ):
        yesterday = _study_day_start(1).replace(tzinfo=None)
        yesterday_tz = yesterday.replace(tzinfo=timezone.utc)

        _add_listening(db_session, imm_user.id, test_lesson_for_imm.id, created_at=yesterday)
        _add_writing(db_session, imm_user.id, test_lesson_for_imm.id, created_at=yesterday)
        _add_speaking(db_session, imm_user.id, created_at=yesterday)
        _add_reading(db_session, imm_user.id, test_chapter_for_imm.id, started_at=yesterday_tz)

        awarded = check_immersion_achievement(imm_user.id, study_day_date_for_tz('UTC'), db_session)
        assert awarded == []


def _add_all_four(db_session, user_id, lesson_id, chapter_id, day_offset: int = 0):
    """Helper: add all 4 skill rows for a given day offset from today (0=today, 1=yesterday…)."""
    ts_tz = _study_day_start(day_offset)
    ts_naive = ts_tz.replace(tzinfo=None)
    _add_listening(db_session, user_id, lesson_id, created_at=ts_naive)
    _add_writing(db_session, user_id, lesson_id, created_at=ts_naive)
    _add_speaking(db_session, user_id, created_at=ts_naive)
    _add_reading(db_session, user_id, chapter_id, started_at=ts_tz)


class TestGetImmersionStreak:
    """get_immersion_streak counts consecutive days where all 4 skills were practiced."""

    def test_no_activity_returns_zero(
        self, db_session, imm_user, test_lesson_for_imm, test_chapter_for_imm
    ):
        from app.achievements.streak_service import get_immersion_streak
        result = get_immersion_streak(imm_user.id, db_session=db_session, tz='UTC')
        assert result == 0

    @pytest.mark.usefixtures('study_day_clock')
    def test_three_consecutive_days_returns_3(
        self, db_session, imm_user, test_lesson_for_imm, test_chapter_for_imm
    ):
        from app.achievements.streak_service import get_immersion_streak
        for offset in range(3):  # today, yesterday, day before
            _add_all_four(db_session, imm_user.id, test_lesson_for_imm.id, test_chapter_for_imm.id, offset)
        result = get_immersion_streak(imm_user.id, db_session=db_session, tz='UTC')
        assert result == 3

    @pytest.mark.usefixtures('study_day_clock')
    def test_gap_resets_streak(
        self, db_session, imm_user, test_lesson_for_imm, test_chapter_for_imm
    ):
        from app.achievements.streak_service import get_immersion_streak
        # today and 3 days ago only — gap on yesterday/day-before
        for offset in (0, 3):
            _add_all_four(db_session, imm_user.id, test_lesson_for_imm.id, test_chapter_for_imm.id, offset)
        result = get_immersion_streak(imm_user.id, db_session=db_session, tz='UTC')
        assert result == 1

    @pytest.mark.usefixtures('study_day_clock')
    def test_missing_one_skill_on_day_breaks_streak(
        self, db_session, imm_user, test_lesson_for_imm, test_chapter_for_imm
    ):
        from app.achievements.streak_service import get_immersion_streak
        # Today: all 4; yesterday: only 3 (no speaking)
        _add_all_four(db_session, imm_user.id, test_lesson_for_imm.id, test_chapter_for_imm.id, 0)
        ts = _study_day_start(1).replace(tzinfo=None)
        _add_listening(db_session, imm_user.id, test_lesson_for_imm.id, created_at=ts)
        _add_writing(db_session, imm_user.id, test_lesson_for_imm.id, created_at=ts)
        _add_reading(db_session, imm_user.id, test_chapter_for_imm.id, started_at=ts.replace(tzinfo=timezone.utc))
        # no speaking for yesterday → yesterday not counted
        result = get_immersion_streak(imm_user.id, db_session=db_session, tz='UTC')
        assert result == 1


class TestImmersionWeekBadge:
    """immersion_week badge is granted when get_immersion_streak >= 7."""

    @pytest.mark.usefixtures('study_day_clock')
    def test_seven_day_streak_grants_immersion_week(
        self, db_session, imm_user, test_lesson_for_imm, test_chapter_for_imm
    ):
        seed_achievements()
        db_session.flush()
        week_badge = Achievement.query.filter_by(code='immersion_week').first()
        assert week_badge is not None, "immersion_week badge not seeded"

        for offset in range(7):
            _add_all_four(db_session, imm_user.id, test_lesson_for_imm.id, test_chapter_for_imm.id, offset)

        awarded = check_immersion_achievement(imm_user.id, study_day_date_for_tz('UTC'), db_session)
        codes = {a.code for a in awarded}
        assert 'immersion_week' in codes

    def test_fewer_than_seven_days_no_immersion_week(
        self, db_session, imm_user, test_lesson_for_imm, test_chapter_for_imm
    ):
        seed_achievements()
        db_session.flush()

        for offset in range(3):
            _add_all_four(db_session, imm_user.id, test_lesson_for_imm.id, test_chapter_for_imm.id, offset)

        awarded = check_immersion_achievement(imm_user.id, study_day_date_for_tz('UTC'), db_session)
        codes = {a.code for a in awarded}
        assert 'immersion_week' not in codes

    def test_seven_day_grant_is_idempotent(
        self, db_session, imm_user, test_lesson_for_imm, test_chapter_for_imm
    ):
        seed_achievements()
        db_session.flush()

        for offset in range(7):
            _add_all_four(db_session, imm_user.id, test_lesson_for_imm.id, test_chapter_for_imm.id, offset)

        check_immersion_achievement(imm_user.id, study_day_date_for_tz('UTC'), db_session)
        awarded2 = check_immersion_achievement(imm_user.id, study_day_date_for_tz('UTC'), db_session)
        assert awarded2 == []


class TestImmersionTimezoneEdge:
    """Verify that check_immersion_achievement windows activity to the user's STUDY day.

    Uses Asia/Kolkata (UTC+5:30) so the UTC day boundary falls at an unusual fractional offset.
    Kolkata study day Jan 2, 2025 runs 02:00 Jan 2 … 02:00 Jan 3 local,
    i.e. UTC 2025-01-01T20:30:00 … 2025-01-02T20:30:00.
    """

    TZ = 'Asia/Kolkata'
    TARGET = date(2025, 1, 2)
    # Start of the Kolkata study day Jan 2 (02:00 local) in naive UTC
    WIN_START = datetime(2025, 1, 1, 20, 30, 0)
    # End of it (exclusive), 02:00 local Jan 3
    WIN_END = datetime(2025, 1, 2, 20, 30, 0)

    def _add_all_at(self, db_session, user_id, lesson_id, chapter_id, ts_naive):
        ts_tz = ts_naive.replace(tzinfo=timezone.utc)
        _add_listening(db_session, user_id, lesson_id, created_at=ts_naive)
        _add_writing(db_session, user_id, lesson_id, created_at=ts_naive)
        _add_speaking(db_session, user_id, created_at=ts_naive)
        _add_reading(db_session, user_id, chapter_id, started_at=ts_tz)

    def test_activity_just_inside_window_counts(
        self, db_session, imm_user, imm_badge, test_lesson_for_imm, test_chapter_for_imm
    ):
        # 21:00 UTC Jan 1 = 02:30 Kolkata Jan 2 — just inside the study day
        ts = self.WIN_START + timedelta(minutes=30)
        self._add_all_at(db_session, imm_user.id, test_lesson_for_imm.id, test_chapter_for_imm.id, ts)
        awarded = check_immersion_achievement(imm_user.id, self.TARGET, db_session, tz=self.TZ)
        assert BADGE_CODE in {a.code for a in awarded}

    def test_activity_just_before_window_does_not_count(
        self, db_session, imm_user, imm_badge, test_lesson_for_imm, test_chapter_for_imm
    ):
        # 20:29 UTC Jan 1 = 01:59 Kolkata Jan 2 — still the previous study day
        ts = self.WIN_START - timedelta(minutes=1)
        self._add_all_at(db_session, imm_user.id, test_lesson_for_imm.id, test_chapter_for_imm.id, ts)
        awarded = check_immersion_achievement(imm_user.id, self.TARGET, db_session, tz=self.TZ)
        assert awarded == []

    def test_activity_just_after_window_end_does_not_count(
        self, db_session, imm_user, imm_badge, test_lesson_for_imm, test_chapter_for_imm
    ):
        # 20:31 UTC Jan 2 = 02:01 Kolkata Jan 3 — already the next study day
        ts = self.WIN_END + timedelta(minutes=1)
        self._add_all_at(db_session, imm_user.id, test_lesson_for_imm.id, test_chapter_for_imm.id, ts)
        awarded = check_immersion_achievement(imm_user.id, self.TARGET, db_session, tz=self.TZ)
        assert awarded == []

    def test_activity_spanning_utc_midnight_counts(
        self, db_session, imm_user, imm_badge, test_lesson_for_imm, test_chapter_for_imm
    ):
        # 23:00 UTC Jan 1 = 04:30 Kolkata Jan 2 — crosses UTC midnight, still study day Jan 2
        ts = datetime(2025, 1, 1, 23, 0, 0)
        self._add_all_at(db_session, imm_user.id, test_lesson_for_imm.id, test_chapter_for_imm.id, ts)
        awarded = check_immersion_achievement(imm_user.id, self.TARGET, db_session, tz=self.TZ)
        assert BADGE_CODE in {a.code for a in awarded}

    def test_unknown_timezone_falls_back_to_default(
        self, db_session, imm_user, imm_badge, test_lesson_for_imm, test_chapter_for_imm
    ):
        # An unparseable zone resolves to DEFAULT_TIMEZONE — the same policy the
        # rest of the study-day helpers use — so the window is that zone's
        # 02:00, not a bare UTC midnight.
        from config.settings import DEFAULT_TIMEZONE

        from app.utils.time_utils import study_day_start_utc

        target = date(2025, 1, 2)
        inside = study_day_start_utc(
            DEFAULT_TIMEZONE, target
        ).replace(tzinfo=None) + timedelta(minutes=30)
        self._add_all_at(
            db_session, imm_user.id, test_lesson_for_imm.id, test_chapter_for_imm.id, inside
        )
        awarded = check_immersion_achievement(
            imm_user.id, target, db_session, tz='Not/ATimezone'
        )
        assert BADGE_CODE in {a.code for a in awarded}

    def test_after_midnight_activity_belongs_to_the_running_study_day(
        self, db_session, imm_user, imm_badge, test_lesson_for_imm, test_chapter_for_imm
    ):
        """The DP-013 regression: 00:30 local is still yesterday's study day.

        The caller hands over a study-day date, so a calendar-midnight window
        put every after-midnight attempt outside its own day and the badge was
        unreachable for exactly the night-study pattern the 02:00 anchor
        exists for.
        """
        # 19:00 UTC Jan 2 = 00:30 Kolkata Jan 3 — calendar Jan 3, study day Jan 2.
        ts = datetime(2025, 1, 2, 19, 0, 0)
        self._add_all_at(
            db_session, imm_user.id, test_lesson_for_imm.id, test_chapter_for_imm.id, ts
        )
        awarded = check_immersion_achievement(
            imm_user.id, self.TARGET, db_session, tz=self.TZ
        )
        assert BADGE_CODE in {a.code for a in awarded}
