"""Weekly registration cohorts and cumulative activation steps."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TypedDict

from sqlalchemy import func, inspect, or_, select, union_all
from sqlalchemy.orm import Session

from app.achievements.models import StreakEvent
from app.admin.services.acquisition_metrics import _bucket
from app.admin.services.growth_service import exclusion_reason, load_overrides
from app.admin.services.student_activity_service import _real_progress
from app.auth.models import User
from app.books.models import UserChapterProgress
from app.curriculum.daily_lessons import UserLessonProgress
from app.curriculum.models import LessonProgress, ListeningAttempt
from app.daily_plan.models import DailyPlanLog
from app.grammar_lab.models import UserGrammarExercise
from app.study.models import ReaderPhrase, StudySession, UserCardDirection, UserWord
from app.utils.time_utils import study_day_date_for_tz, study_day_start_utc
from config.settings import DEFAULT_TIMEZONE

_WEEK_COUNT = 8
_STEP_COUNT = 8
_COLUMN_COUNT = _STEP_COUNT + 2
_PLATFORM_LABELS = {
    'web': 'Веб',  # noqa: RUF001
    'native_ios': 'iOS',
    'native_android': 'Android',
    'unknown': 'Неизвестно',
}


@dataclass
class ActivationRow:
    week: date
    label: str
    immature: bool
    counts: list[int]

    @property
    def percentages(self) -> list[float]:
        signups = self.counts[0]
        return [round(100 * count / signups, 1) if signups else 0.0 for count in self.counts]


class ActivationReport(TypedDict):
    weekly: list[ActivationRow]
    by_source: list[ActivationRow]
    by_platform: list[ActivationRow]


def _monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _platform(meta: dict) -> str:
    platform = meta.get('platform')
    if isinstance(platform, str) and platform in _PLATFORM_LABELS:
        return platform
    if platform is None and meta.get('landing_path'):
        return 'web'
    return 'unknown'


def _latest_activity(
    session: Session, user_ids: Sequence[int], start: datetime, end: datetime,
) -> dict[int, datetime]:
    """Use activity_tracker sources, excluding synthetic test-out progress."""
    # The book-course timestamp is timezone-aware. Filter in the native type
    # to retain the timestamp index, and normalize to naive UTC for the UNION.
    book_course_at = UserLessonProgress.completed_at
    sources = (
        (LessonProgress.user_id, LessonProgress.last_activity, (_real_progress(LessonProgress),)),
        (UserGrammarExercise.user_id, UserGrammarExercise.last_reviewed, ()),
        (UserChapterProgress.user_id, UserChapterProgress.updated_at, ()),
        (StudySession.user_id, StudySession.start_time, ()),
        (StreakEvent.user_id, StreakEvent.created_at, (StreakEvent.event_type.like('xp_linear%'),)),
        (ListeningAttempt.user_id, ListeningAttempt.created_at, ()),
    )
    branches = [
        select(owner.label('user_id'), func.max(timestamp).label('activity_at'))
        .where(owner.in_(user_ids), timestamp.between(start, end), *filters)
        .group_by(owner)
        for owner, timestamp, filters in sources
    ]
    branches.append(
        select(
            UserLessonProgress.user_id,
            func.timezone('UTC', func.max(book_course_at)).label('activity_at'),
        )
        .where(
            UserLessonProgress.user_id.in_(user_ids),
            book_course_at.between(start.replace(tzinfo=UTC), end.replace(tzinfo=UTC)),
        )
        .group_by(UserLessonProgress.user_id)
    )
    # As in personal_card_scope(include_excluded=True), each review belongs to
    # the owner of its word or phrase, even if the item is now excluded from SRS.
    card_parents = [(UserWord, UserCardDirection.user_word_id)]
    # Older reporting snapshots predate the reader phrase SRS migration.
    if inspect(session.connection()).has_table(ReaderPhrase.__tablename__):
        card_parents.append((ReaderPhrase, UserCardDirection.reader_phrase_id))
    for parent, key in card_parents:
        branches.append(
            select(parent.user_id, func.max(UserCardDirection.last_reviewed).label('activity_at'))
            .join(UserCardDirection, key == parent.id)
            .where(parent.user_id.in_(user_ids), UserCardDirection.last_reviewed.between(start, end))
            .group_by(parent.user_id)
        )
    activity = union_all(*branches).subquery()
    latest = select(activity.c.user_id, func.max(activity.c.activity_at)).group_by(activity.c.user_id)
    return {user_id: timestamp for user_id, timestamp in session.execute(latest)}


def get_activation_report(db_session: Session, *, now: datetime | None = None) -> ActivationReport:
    """Return 8 UTC registration weeks, including the current week.

    The funnel requires every preceding step. The last two columns measure
    returns among all signups, regardless of earlier funnel steps.
    """
    end = now or datetime.now(UTC)
    if end.tzinfo is not None:
        end = end.astimezone(UTC).replace(tzinfo=None)
    current_week = _monday(end.date())
    weeks = [current_week - timedelta(weeks=offset) for offset in range(_WEEK_COUNT)]
    start = datetime.combine(weeks[-1], datetime.min.time())

    overrides = load_overrides(db_session)
    users = [
        user for user in db_session.execute(select(
            User.id, User.username, User.is_admin, User.created_at, User.onboarding_completed,
            User.timezone, User.acquisition_meta,
        ).where(User.created_at.between(start, end))).mappings()
        if not exclusion_reason(user, overrides)
    ]
    enrolled = [user['id'] for user in users if user['onboarding_completed']]
    lesson_counts = {}
    secured = set()
    if enrolled:
        lesson_counts = {
            user_id: (opened, completed)
            for user_id, opened, completed in db_session.execute(
                select(
                    LessonProgress.user_id,
                    func.count(),
                    func.count().filter(
                        LessonProgress.status == 'completed',
                        or_(LessonProgress.completed_at.is_(None), LessonProgress.completed_at <= end),
                    ),
                ).where(
                    LessonProgress.user_id.in_(enrolled),
                    _real_progress(LessonProgress),
                    or_(LessonProgress.started_at.is_(None), LessonProgress.started_at <= end),
                ).group_by(LessonProgress.user_id)
            )
        }
        secured = set(db_session.scalars(
            select(DailyPlanLog.user_id).where(
                DailyPlanLog.user_id.in_([user_id for user_id, (_, completed) in lesson_counts.items() if completed >= 3]),
                DailyPlanLog.secured_at.between(start, end),
            ).distinct()
        ))
    latest_activity = _latest_activity(db_session, [user['id'] for user in users], start, end) if users else {}

    totals = {week: [0] * _COLUMN_COUNT for week in weeks}
    by_source: dict[tuple[date, str], list[int]] = defaultdict(lambda: [0] * _COLUMN_COUNT)
    by_platform: dict[tuple[date, str], list[int]] = defaultdict(lambda: [0] * _COLUMN_COUNT)
    immature = {current_week}
    for user in users:
        user_id, signup = user['id'], user['created_at']
        week = _monday(signup.date())
        zone = user['timezone'] or DEFAULT_TIMEZONE
        day_zero = study_day_date_for_tz(zone, signup)
        day_one = study_day_start_utc(zone, day_zero + timedelta(days=1)).replace(tzinfo=None)
        day_seven = study_day_start_utc(zone, day_zero + timedelta(days=7)).replace(tzinfo=None)
        if day_seven > end:
            immature.add(week)
        opened, completed = lesson_counts.get(user_id, (0, 0))
        last = latest_activity.get(user_id)
        returned = (last is not None and last >= day_one, last is not None and last >= day_seven)
        steps = (
            True, user['onboarding_completed'], opened > 0, completed > 0, completed >= 3,
            user_id in secured, *returned,
        )
        meta = user['acquisition_meta']
        meta = meta if isinstance(meta, dict) else {}
        source = meta.get('utm_source')
        source = _bucket(source if isinstance(source, str) else None)
        counters = (totals[week], by_source[week, source], by_platform[week, _platform(meta)])
        for index, reached in enumerate(steps):
            if not reached:
                break
            for counts in counters:
                counts[index] += 1
        for counts in counters:
            counts[_STEP_COUNT] += returned[0]
            counts[_STEP_COUNT + 1] += returned[1]

    return {
        'weekly': [ActivationRow(week, '', week in immature, totals[week]) for week in weeks],
        'by_source': [
            ActivationRow(week, label, week in immature, counts)
            for (week, label), counts in sorted(by_source.items(), reverse=True)
        ],
        'by_platform': [
            ActivationRow(week, _PLATFORM_LABELS[label], week in immature, counts)
            for (week, label), counts in sorted(by_platform.items(), reverse=True)
        ],
    }
