"""Fingerprint the persisted inputs for the course pin simulation."""

import hashlib

from sqlalchemy import Text, case, cast, func, literal, literal_column, select, union_all
from sqlalchemy.dialects.postgresql import aggregate_order_by

from app.achievements.models import StreakEvent, UserStatistics
from app.admin.site_settings import SiteSettings
from app.books.models import Book, Chapter, UserChapterProgress
from app.books.reading_session import UserReadingSession
from app.curriculum.cache import COURSE_REVISION_KEY
from app.curriculum.daily_lessons import UserLessonProgress
from app.curriculum.models import CEFRLevel, LessonAttempt, LessonProgress, Lessons, ListeningAttempt, Module
from app.curriculum.transfer_models import CourseTransferExemption
from app.daily_plan.linear.models import GrammarTheoryView, QuizErrorLog, UserReadingPreference
from app.daily_plan.models import DailyChallenge, DailyChallengeCompletion, DailyPlanEvent, DailyPlanLog, LessonSkip
from app.grammar_lab.models import GrammarExercise, GrammarTopic, UserGrammarExercise, UserGrammarTopicStatus
from app.onboarding.placement_models import PlacementAttempt, PlacementBank, PlacementPreference, PlacementReview
from app.study.models import (
    CardGradeEvent, QuizDeck, QuizDeckWord, ReaderPhrase, StudySession, StudySettings,
    UserCardDirection, UserWord, WordSet, WordSetQuizResult, WordSetWord,
)
from app.utils.db import db
from app.utils.time_utils import get_user_local_date


_USER_INPUTS = (
    LessonProgress, LessonAttempt, CourseTransferExemption,
    PlacementAttempt, PlacementPreference, PlacementReview,
    DailyPlanLog, DailyPlanEvent, DailyChallengeCompletion, LessonSkip,
    GrammarTheoryView, QuizErrorLog, StreakEvent, UserStatistics,
    UserChapterProgress, UserReadingPreference, UserReadingSession, UserLessonProgress, ListeningAttempt,
    UserGrammarExercise, UserGrammarTopicStatus,
    CardGradeEvent, StudySession, StudySettings, UserWord, ReaderPhrase, QuizDeck, WordSetQuizResult,
)


def _row_versions(model):
    # PostgreSQL's row version changes even for edits which don't bump an
    # application timestamp (for example changing a progress score in place).
    table = model.__table__.name
    location = literal_column(f'{table}.ctid', Text)
    version = cast(literal_column(f'{table}.xmin'), Text) + literal(':') + cast(location, Text)
    if model is UserCardDirection:
        # A card can become available during the same study day without a write.
        now = func.timezone('UTC', func.statement_timestamp())
        version += case((model.next_review <= now, 'd'), else_='')
        version += case((model.buried_until > now, 'b'), else_='')
    return func.md5(func.string_agg(version, aggregate_order_by(literal(','), location)))


def pin_fingerprints(users):
    if not users:
        return {}
    published = select(Module.id).where(Module.is_published)
    shared = db.session.execute(select(
        select(SiteSettings.value).where(SiteSettings.key == COURSE_REVISION_KEY).scalar_subquery(),
        select(_row_versions(Module)).where(Module.is_published).scalar_subquery(),
        select(_row_versions(Lessons)).where(Lessons.module_id.in_(published)).scalar_subquery(),
        *(select(_row_versions(model)).select_from(model).scalar_subquery() for model in (
            CEFRLevel, DailyChallenge, PlacementBank, GrammarTopic, GrammarExercise, Book, Chapter, WordSet, WordSetWord,
        )),
    )).one()

    user_ids = [user.id for user in users]
    inputs = [
        select(model.user_id, literal(model.__tablename__), _row_versions(model))
        .where(model.user_id.in_(user_ids)).group_by(model.user_id)
        for model in _USER_INPUTS
    ]
    for model, owner, foreign_key in (
        (UserCardDirection, UserWord, UserCardDirection.user_word_id),
        (UserCardDirection, ReaderPhrase, UserCardDirection.reader_phrase_id),
        (QuizDeckWord, QuizDeck, QuizDeckWord.deck_id),
    ):
        inputs.append(
            select(owner.user_id, literal(owner.__tablename__ + '.' + model.__tablename__), _row_versions(model))
            .select_from(model).join(owner, owner.id == foreign_key)
            .where(owner.user_id.in_(user_ids)).group_by(owner.user_id)
        )
    versions = {user_id: [] for user_id in user_ids}
    for user_id, source, digest in db.session.execute(union_all(*inputs)):
        versions[user_id].append((source, digest))

    return {
        user.id: hashlib.sha256(repr((
            tuple(shared), sorted(versions[user.id]), get_user_local_date(user.id, db),
            user.course_entry_module_id, user.course_entry_is_pin,
            user.onboarding_level, user.placement_pending_level, user.placement_pending_on,
            user.onboarding_completed, user.onboarding_focus, user.curriculum_version,
            user.timezone, user.plan_difficulty, user.plan_paused_until, user.default_study_deck_id,
        )).encode()).hexdigest()
        for user in users
    }
