# app/curriculum/models.py

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    event,
    func,
    inspect,
    tuple_,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.orm import joinedload, relationship
from sqlalchemy.ext.hybrid import hybrid_property

from app.utils.db import db
from config.settings import PASSING_SCORE_PERCENT

if TYPE_CHECKING:
    from app.curriculum.progression import CourseFloor

logger = logging.getLogger(__name__)


class FinalExamSession(db.Model):
    """Private exam edition bound to the nonce of the signed start token."""

    __tablename__ = 'final_exam_sessions'

    id = Column(String(32), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    lesson_id = Column(Integer, ForeignKey('lessons.id', ondelete='CASCADE'), nullable=False)
    course = Column(Boolean, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    snapshot = Column(JSON, nullable=False)
    explanation_locale = Column(String(24), nullable=False, default='ru', server_default='ru')

    __table_args__ = (Index('ix_final_exam_sessions_user_expiry', 'user_id', 'expires_at'),)


class FinalExamReceipt(db.Model):
    """Private, repeatable receipt of a versioned final-exam submission."""

    __tablename__ = 'final_exam_receipts'

    id = Column(String(32), primary_key=True)
    attempt_id = Column(Integer, ForeignKey('lesson_attempts.id', ondelete='CASCADE'), nullable=False, unique=True)
    revision = Column(String(64), nullable=False)
    answers_digest = Column(String(64), nullable=False)
    study_day = Column(Date, nullable=False)
    streak_multiplier = Column(Float, nullable=False)
    original_score = Column(Float, nullable=False)
    qualified_at = Column(DateTime(timezone=True))
    xp_awarded = Column(Integer, nullable=False)
    review = Column(JSON, nullable=False)

    attempt = relationship('LessonAttempt')


class FinalExamDisputeRetry(db.Model):
    """One additional attempt per learner and final exam, granted by moderation."""

    __tablename__ = 'final_exam_dispute_retries'

    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    lesson_id = Column(Integer, ForeignKey('lessons.id', ondelete='CASCADE'), primary_key=True)
    granted_at = Column(DateTime(timezone=True), nullable=False)
    consumed_at = Column(DateTime(timezone=True))
    attempt_id = Column(Integer, ForeignKey('lesson_attempts.id', ondelete='SET NULL'), unique=True)


class CEFRLevel(db.Model):
    """Model representing a CEFR language proficiency level (A1, A2, B1, B2, C1)"""
    __tablename__ = 'cefr_levels'

    id = Column(Integer, primary_key=True)
    code = Column(String(2), unique=True, nullable=False)  # A1, A2, B1, B2, C1
    name = Column(String(100), nullable=False)  # Pre-Beginner, Beginner, Elementary, etc.
    description = Column(Text)
    order = Column(Integer, default=0)  # For custom ordering
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc),
                        onupdate=lambda: datetime.now(timezone.utc))

    # Relationships
    modules = relationship('Module', back_populates='level', cascade='all, delete-orphan')

    __table_args__ = (
        Index('idx_cefr_levels_code', 'code'),
        Index('idx_cefr_levels_order', 'order'),
    )

    def __repr__(self):
        return f"<CEFRLevel {self.code}: {self.name}>"


class Module(db.Model):
    """Model representing a learning module within a CEFR level"""
    __tablename__ = 'modules'

    PUBLICATION_STATUS_DRAFT = 'draft'
    PUBLICATION_STATUS_PUBLISHED = 'published'

    id = Column(Integer, primary_key=True)
    level_id = Column(Integer, ForeignKey('cefr_levels.id', ondelete='CASCADE'), nullable=False)
    number = Column(Integer, nullable=False)  # Module number within the level
    curriculum_version = Column(SmallInteger, nullable=False, default=1, server_default='1')
    publication_status = Column(
        String(20), nullable=False, default=PUBLICATION_STATUS_PUBLISHED, server_default=PUBLICATION_STATUS_PUBLISHED,
    )
    title = Column(String(200), nullable=False)
    description = Column(Text)
    raw_content = Column(JSON)
    course_audio_overrides = Column(JSON)
    prerequisites = Column(JSON)  # JSON array of prerequisite module IDs or conditions
    min_score_required = Column(Integer, default=PASSING_SCORE_PERCENT)  # Minimum score to unlock next module
    allow_skip_test = Column(Boolean, default=False)  # Allow skip test for this module
    input_mode = Column(String(50),
                        default='selection_only')  # Input difficulty: selection_only, selection_and_ordering, mixed, advanced
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc),
                        onupdate=lambda: datetime.now(timezone.utc))

    # Relationships
    level = relationship('CEFRLevel', back_populates='modules')
    lessons = relationship('Lessons', back_populates='module', cascade='all, delete-orphan')
    audio_assets = relationship('CourseAudioAsset', cascade='all, delete-orphan', passive_deletes=True)

    @hybrid_property
    def is_published(self):
        return self.publication_status == self.PUBLICATION_STATUS_PUBLISHED

    __table_args__ = (
        CheckConstraint('curriculum_version IN (1, 2)', name='ck_modules_curriculum_version'),
        CheckConstraint("publication_status IN ('draft', 'published')", name='ck_modules_publication_status'),
        # v1 and v2 stay published side by side (D40): one module per edition and position.
        Index(
            'idx_modules_published_version_level_number', 'curriculum_version', 'level_id', 'number', unique=True,
            postgresql_where=publication_status == PUBLICATION_STATUS_PUBLISHED,
            sqlite_where=publication_status == PUBLICATION_STATUS_PUBLISHED,
        ),
        Index('idx_modules_curriculum_version_level_number', 'curriculum_version', 'level_id', 'number', unique=True),
        Index('idx_modules_level_id', 'level_id'),
        Index('idx_modules_number', 'number'),
    )

    def check_prerequisites(
        self, user_id: int, min_level_order: int | None = None, *, course_floor=None,
    ) -> tuple[bool, list[str]]:
        """
        Check if user meets prerequisites for this module.

        Args:
            user_id: target user.
            min_level_order: when provided, prerequisites that point to
                modules whose CEFR level is strictly below this order
                are ignored. Use the user's ``onboarding_level`` order
                so a placement-test C1 student isn't required to grind
                through A1-B2 modules they were placed past.

        Returns:
            tuple: (is_accessible, reasons_blocked)
        """
        blockers = self.prerequisite_blockers(user_id, min_level_order, course_floor=course_floor)
        return not blockers, [reason for _, reason in blockers]

    def prerequisite_blockers(
        self, user_id: int, min_level_order: int | None = None, *, course_floor: 'CourseFloor | None' = None,
    ) -> list[tuple['Module', str]]:
        """Return each unmet prerequisite with the module where it can be resolved."""
        blockers: list[tuple[Module, str]] = []

        # No prerequisites mean always accessible
        if not self.prerequisites:
            return blockers

        # Collect all prerequisite module IDs and batch load them
        module_prereqs = [
            prereq for prereq in self.prerequisites
            if isinstance(prereq, dict) and prereq.get('type') == 'module'
        ]
        prereq_ids = [p['id'] for p in module_prereqs]

        if not prereq_ids:
            return blockers

        # Eager-load CEFRLevel so the optional min_level_order filter
        # doesn't fan out into N extra queries.
        prereq_modules = {
            m.id: m for m in (
                Module.query
                .filter(Module.id.in_(prereq_ids), Module.is_published)
                .options(joinedload(Module.level))
                .all()
            )
        }

        if course_floor is None:
            from app.auth.models import User
            from app.curriculum.progression import module_on_learner_route

            learner = db.session.get(User, user_id)

            def off_route(candidate):
                return not module_on_learner_route(candidate, learner, db)
        else:
            def off_route(candidate):
                return not course_floor.on_route(candidate)

        # Check each prerequisite using pre-loaded modules
        for prereq in module_prereqs:
            prereq_module = prereq_modules.get(prereq['id'])
            if prereq_module is None:
                continue
            # A prerequisite outside the learner's edition (v1 for a v2
            # learner and vice versa) is satisfied, like an unpublished one.
            if off_route(prereq_module):
                continue

            # Placement-aware skip: a C1 student shouldn't be told to
            # finish a B1 prereq they were never expected to study.
            if course_floor is not None and course_floor.skips(prereq_module):
                continue
            if min_level_order is not None and prereq_module.level is not None:
                if (prereq_module.level.order or 0) < min_level_order:
                    continue

            # Check if user completed this module.
            # `min_progress` lets the data express the same 80% bar the
            # intra-level rule in check_module_access uses; without it a
            # level-entry prereq would demand 100%, a stricter gate than
            # anywhere else in the product (audit CNT-005).
            progress = self._get_module_completion(user_id, prereq['id'])

            # A prerequisite module with no lessons can never be completed:
            # `_get_module_completion` reports 0% for it, so any bar above 0
            # locks this module — and, through the level-entry gates, the rest
            # of the catalogue — for good. Nothing to finish means nothing to
            # demand, so treat it as satisfied instead of unsatisfiable.
            if progress.get('lesson_count', 0) == 0:
                logger.warning(
                    "module %s has prerequisite module %s with no lessons — treating as satisfied",
                    self.id, prereq['id'],
                )
                continue

            min_score = prereq.get('min_score', PASSING_SCORE_PERCENT)
            min_progress = prereq.get('min_progress', 100)

            # These strings are user-facing: the blocked-spine empty state in
            # `partials/unified_daily_plan.html` renders them verbatim under a
            # Russian sentence. Both name the bar as well as the module — a
            # learner who finished every lesson but averaged below `min_score`
            # must not be told to «finish» a module they already completed.
            if progress['progress_percent'] < min_progress:
                blockers.append((
                    prereq_module,
                    f"Пройдите модуль «{prereq_module.title}» "
                    f"минимум на {min_progress}% (сейчас: {progress['progress_percent']:.0f}%)",
                ))
            elif progress['avg_score'] < min_score:
                blockers.append((
                    prereq_module,
                    f"Наберите {min_score}% в модуле «{prereq_module.title}» "
                    f"(сейчас: {progress['avg_score']:.0f}%)",
                ))

        return blockers

    def _get_module_completion(self, user_id: int, module_id: int) -> dict:
        """Get module completion stats for user."""
        from sqlalchemy import func

        lessons = Lessons.query.filter_by(module_id=module_id).all()
        if not lessons:
            return {'progress_percent': 0, 'avg_score': 0, 'lesson_count': 0}

        lesson_ids = [l.id for l in lessons]
        stats = db.session.query(
            func.count(LessonProgress.id).label('completed'),
            func.avg(LessonProgress.score).label('avg_score')
        ).filter(
            LessonProgress.user_id == user_id,
            LessonProgress.lesson_id.in_(lesson_ids),
            LessonProgress.status == 'completed'
        ).first()

        completed = stats.completed or 0
        avg_score = stats.avg_score or 0
        progress_percent = round((completed / len(lessons) * 100) if lessons else 0)

        return {
            'progress_percent': progress_percent,
            'avg_score': avg_score,
            'lesson_count': len(lessons),
        }

    def __repr__(self):
        return f"<Module {self.number}: {self.title} ({self.level.code if self.level else 'No Level'})>"


class CourseAudioAsset(db.Model):
    """A self-hosted recording for one authored module audio slot."""

    __tablename__ = 'course_audio_assets'

    id = Column(Integer, primary_key=True)
    module_id = Column(Integer, ForeignKey('modules.id', ondelete='CASCADE'), nullable=False)
    slot = Column(Integer)
    file_name = Column(String(80))
    slot_signature = Column(String(64), nullable=False)
    spoken_text = Column(Text)
    url = Column(String(255), nullable=False, unique=True)
    source = Column(String(200), nullable=False)
    license = Column(String(200), nullable=False)
    source_url = Column(String(2048))
    size_bytes = Column(Integer, nullable=False)
    duration_ms = Column(Integer, nullable=False)
    uploaded_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))
    uploaded_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint('module_id', 'slot', name='uq_course_audio_assets_module_slot'),
        CheckConstraint('slot > 0', name='ck_course_audio_assets_slot'),
        CheckConstraint('(slot IS NULL) <> (file_name IS NULL)', name='ck_course_audio_assets_locator'),
        Index('uq_course_audio_assets_module_file_name', 'module_id', 'file_name', unique=True,
              postgresql_where=file_name.is_not(None), sqlite_where=file_name.is_not(None)),
    )


class Lessons(db.Model):
    """Model representing a lesson within a module"""
    __tablename__ = 'lessons'

    id = Column(Integer, primary_key=True)
    module_id = Column(Integer, ForeignKey('modules.id', ondelete='CASCADE'), nullable=False)
    number = Column(Integer, nullable=False)  # Lesson number within the module
    title = Column(String(200), nullable=False)
    type = Column(String(50), nullable=False)  # vocabulary, grammar, quiz, matching, text, anki_cards, checkpoint
    description = Column(Text)
    order = Column(Integer, default=0)  # Order within the lesson
    content = Column(JSON)  # Flexible JSON content based on component type
    content_keys = Column(JSON)  # v2 private source bindings, never part of rendered content
    source_revision = Column(String(64))
    content_version = Column(Integer, default=1, nullable=False)  # Content schema version
    collection_id = Column(Integer, ForeignKey('collections.id', ondelete='SET NULL'))  # For vocabulary components
    book_id = Column(Integer, ForeignKey('book.id', ondelete='SET NULL'))  # For text components
    grammar_topic_id = Column(Integer, ForeignKey('grammar_topics.id', ondelete='SET NULL'))  # For grammar lessons
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc),
                        onupdate=lambda: datetime.now(timezone.utc))

    min_cards_required = Column(Integer, default=10)  # Минимум карточек для завершения
    min_accuracy_required = Column(Integer, default=80)  # Минимум процент правильных ответов

    @classmethod
    def follows(cls, lesson: 'Lessons') -> ColumnElement[bool]:
        """Compare positions within the same module, using ID for equal numbers."""
        return tuple_(cls.number, cls.id) > (lesson.number, lesson.id)

    @property
    def input_mode(self):
        """Get input mode from parent module"""
        return self.module.input_mode if self.module else 'mixed'

    @property
    def is_card_lesson(self):
        """Check if this is a card (SRS) lesson"""
        return self.type == 'card'

    def get_srs_settings(self):
        """Get SRS settings for this lesson"""
        if not self.is_card_lesson:
            return None

        # Default settings, can be overridden in content
        settings = {
            'min_cards_required': self.min_cards_required or 10,
            'min_accuracy_required': self.min_accuracy_required or 80,
            'new_cards_limit': 10,  # Максимум новых карточек за урок
            'show_hint_time': 7,  # Время до показа подсказки в секундах
        }

        # Override with content settings if available
        if self.content and isinstance(self.content, dict):
            settings.update(self.content.get('srs_settings', {}))

        return settings


    def validate_content_schema(self) -> tuple[bool, str]:
        """
        Validate content against schema for current version.

        Returns:
            tuple: (is_valid, error_message)
        """
        from marshmallow import ValidationError

        from app.curriculum.validators import LessonContentValidator

        try:
            return LessonContentValidator.validate(self.type, self.content)
        except ValidationError as e:
            return (False, str(e.messages), None)

    # Relationships
    module = relationship('Module', back_populates='lessons')
    collection = relationship('Collection', backref='lessons')
    book = relationship('Book', backref='lesson_components')
    grammar_topic = relationship('GrammarTopic', backref='curriculum_lessons', foreign_keys=[grammar_topic_id])
    lesson_progress = relationship(
        'LessonProgress',
        back_populates='lesson',
        cascade='all, delete-orphan'
    )
    grades = relationship(
        'LessonGrade',
        back_populates='lesson',
        cascade='all, delete-orphan'
    )
    attempts = relationship(
        'LessonAttempt',
        back_populates='lesson',
        cascade='all, delete-orphan'
    )

    __table_args__ = (
        Index('idx_lessons_module_number', 'module_id', 'number', unique=True),
        Index('idx_lessons_module_id', 'module_id'),
        Index('idx_lessons_type', 'type'),
        Index('idx_lessons_order', 'order'),
        Index('idx_lessons_collection_id', 'collection_id'),
        Index('idx_lessons_book_id', 'book_id'),
        Index('idx_lessons_grammar_topic_id', 'grammar_topic_id'),
        Index('idx_lessons_module_order', 'module_id', 'order'),
    )

    def __repr__(self):
        return f"<Lesson {self.number}: {self.title}>"


class ExplanationLocale(db.Model):
    __tablename__ = 'explanation_locales'

    code = Column(String(24), primary_key=True)
    name = Column(String(100), nullable=False)
    enabled = Column(Boolean, nullable=False, default=False, server_default='false')
    base_locale = Column(String(24), ForeignKey('explanation_locales.code'))
    fallback_locale = Column(String(24), ForeignKey('explanation_locales.code'))

    __table_args__ = (CheckConstraint("code <> 'ru' OR enabled", name='ck_explanation_base_enabled'),)


class LevelTranslationInterest(db.Model):
    __tablename__ = 'level_translation_interest'

    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    locale = Column(String(24), ForeignKey('explanation_locales.code'), primary_key=True)
    level_code = Column(String(10), primary_key=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    @classmethod
    def subscribe(cls, user_id: int, locale: str, level_code: str) -> None:
        insert = sqlite_insert if db.session.get_bind().dialect.name == 'sqlite' else pg_insert
        db.session.execute(insert(cls).values(user_id=user_id, locale=locale, level_code=level_code)
                           .on_conflict_do_nothing(index_elements=[cls.user_id, cls.locale, cls.level_code]))


class LessonLocalization(db.Model):
    __tablename__ = 'lesson_localizations'

    lesson_id = Column(Integer, ForeignKey('lessons.id', ondelete='CASCADE'), primary_key=True)
    locale = Column(String(24), ForeignKey('explanation_locales.code'), primary_key=True)
    source_revision = Column(String(64), nullable=False)
    translation_version = Column(Integer, nullable=False, server_default='1')
    status = Column(String(12), nullable=False, default='draft', server_default='draft')
    translations = Column(JSON, nullable=False)
    translation_source = Column(String(24))
    base_locale = Column(String(24), ForeignKey('explanation_locales.code'))
    base_translation_version = Column(Integer)
    created_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))
    updated_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    reviewed_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))
    reviewed_at = Column(DateTime(timezone=True))
    published_by = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'))
    published_at = Column(DateTime(timezone=True))

    __mapper_args__ = {'version_id_col': translation_version}

    __table_args__ = (
        CheckConstraint("status IN ('draft', 'reviewed', 'published')", name='ck_lesson_localization_status'),
        CheckConstraint("locale <> 'ru'", name='ck_lesson_localization_nonbase'),
    )


@event.listens_for(Lessons, 'before_insert')
@event.listens_for(Lessons, 'before_update')
def _update_lesson_source_revision(_mapper, _connection, lesson):
    from app.curriculum.localizations import source_revision

    lesson.source_revision = source_revision(lesson)


class LessonProgress(db.Model):
    """Model tracking user progress through individual lesson"""
    __tablename__ = 'lesson_progress'

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    lesson_id = Column(Integer, ForeignKey('lessons.id', ondelete='CASCADE'), nullable=False)
    status = Column(String(20), default='not_started')  # not_started, in_progress, completed
    # ``score`` remains the backwards-compatible best score. New callers
    # should use the explicit fields below to distinguish achievement from the
    # most recent retry.
    score = Column(Float, default=0.0)
    best_score = Column(Float, default=0.0)
    last_score = Column(Float)
    data = Column(JSON)  # Flexible JSON data for lesson-specific progress
    started_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    completed_at = Column(DateTime)
    last_activity = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    # Relationships
    user = relationship('User', backref='progress')
    lesson = relationship('Lessons', back_populates='lesson_progress')
    attempts = relationship('LessonAttempt', back_populates='lesson_progress', cascade='all, delete-orphan')

    __table_args__ = (
        Index('idx_lesson_progress_user_module', 'user_id', 'lesson_id', unique=True),
        Index('idx_lesson_progress_user_id', 'user_id'),
        Index('idx_lesson_progress_lesson_id', 'lesson_id'),
        Index('idx_lesson_progress_status', 'status'),
        Index('idx_lesson_progress_last_activity', 'last_activity'),
        Index('idx_lesson_progress_user_status', 'user_id', 'status'),
    )

    def __repr__(self):
        return f"<LessonProgress: Lesson {self.lesson_id} - {self.status}>"

    @property
    def rounded_score(self):
        """Returns score as a whole number"""
        return round(self.best_score if self.best_score is not None else self.score or 0)

    def set_score(self, value):
        """Legacy setter that replaces both stored score views.

        New lesson submissions must use :meth:`record_score` so a retry cannot
        lower the learner's best result.
        """
        normalized = max(0, min(100, round(float(value)))) if value is not None else 0.0
        self.score = normalized
        self.best_score = normalized
        self.last_score = normalized if value is not None else None

    def record_score(self, value):
        """Record a result without lowering the learner's best score."""
        if value is not None:
            normalized = max(0, min(100, round(float(value), 2)))
            self.last_score = normalized
            self.best_score = max(self.best_score or self.score or 0, normalized)
            self.score = self.best_score
        else:
            self.last_score = None
            self.best_score = self.best_score or self.score or 0.0
            self.score = self.best_score


@event.listens_for(LessonProgress, 'before_insert')
def _initialize_lesson_progress_scores(mapper, connection, target):
    """Keep direct legacy ``LessonProgress(score=...)`` inserts coherent."""
    legacy_score = target.score or 0.0
    if target.best_score is None or (target.best_score == 0 and legacy_score > 0):
        target.best_score = legacy_score
    if target.last_score is None and target.score is not None:
        target.last_score = target.score


class CourseLessonOpen(db.Model):
    """A successful opening of a published v2 lesson."""

    __tablename__ = 'course_lesson_opens'
    __table_args__ = (Index('idx_course_lesson_opens_user', 'user_id'),)

    lesson_id = Column(Integer, ForeignKey('lessons.id', ondelete='CASCADE'), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    opened_at = Column(DateTime, primary_key=True)


class CourseLessonCompletion(db.Model):
    """First completion of a course lesson, independent of progress and retries."""

    __tablename__ = 'course_lesson_completions'
    __table_args__ = (Index('idx_course_lesson_completions_user_completed', 'user_id', 'completed_at'),)

    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    lesson_id = Column(Integer, primary_key=True)  # Keep the history if the lesson is deleted.
    completed_at = Column(DateTime)  # Historical progress can have no recorded completion time.


@event.listens_for(LessonProgress, 'after_insert')
@event.listens_for(LessonProgress, 'after_update')
def _record_course_lesson_completion(_mapper, connection, progress):
    state = inspect(progress)
    if not (state.pending or state.attrs.status.history.has_changes()) or progress.status != 'completed':
        return

    completed_at = progress.completed_at or datetime.now(timezone.utc)
    if completed_at.tzinfo is not None:
        completed_at = completed_at.astimezone(timezone.utc).replace(tzinfo=None)
    table = CourseLessonCompletion.__table__
    insert = sqlite_insert if connection.dialect.name == 'sqlite' else pg_insert
    connection.execute(
        insert(table).values(user_id=progress.user_id, lesson_id=progress.lesson_id, completed_at=completed_at)
        .on_conflict_do_nothing(index_elements=[table.c.user_id, table.c.lesson_id])
    )


class LessonAttempt(db.Model):
    """Model tracking individual attempts at lessons for analytics"""
    __tablename__ = 'lesson_attempts'

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    lesson_id = Column(Integer, ForeignKey('lessons.id', ondelete='CASCADE'), nullable=False)
    lesson_progress_id = Column(Integer, ForeignKey('lesson_progress.id', ondelete='CASCADE'))

    explanation_locale = Column(String(24), nullable=False, default='ru', server_default='ru')
    answer_keys = Column(JSON)  # Durable selected and expected option keys at submission time
    submission_nonce = Column(String(32))  # Server-issued independent course session.
    attempt_number = Column(Integer, nullable=False)  # 1, 2, 3, etc.
    started_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    completed_at = Column(DateTime)
    time_spent_seconds = Column(Integer)  # Time spent in seconds

    score = Column(Float)  # Score achieved (0-100)
    passed = Column(Boolean)  # Whether passed (score >= passing_score)

    # Detailed analytics
    mistakes = Column(JSON)  # Array of mistakes with question IDs and answers
    correct_answers = Column(Integer, default=0)
    total_questions = Column(Integer, default=0)

    # Additional metadata
    device_info = Column(String(200))  # Browser/device info
    ip_address = Column(String(45))  # IPv4 or IPv6
    user_agent = Column(Text)

    # Relationships
    user = relationship('User', backref='lesson_attempts')
    lesson = relationship('Lessons', back_populates='attempts')
    lesson_progress = relationship('LessonProgress', back_populates='attempts')

    __table_args__ = (
        Index('idx_attempts_user_lesson', 'user_id', 'lesson_id'),
        Index('idx_attempts_user_id', 'user_id'),
        Index('idx_attempts_lesson_id', 'lesson_id'),
        Index('idx_attempts_started_at', 'started_at'),
        Index('idx_attempts_score', 'score'),
        Index('idx_attempts_passed', 'passed'),
    )

    def __repr__(self):
        return f"<LessonAttempt: User {self.user_id} - Lesson {self.lesson_id} - Attempt #{self.attempt_number}>"

    @classmethod
    def create_attempt(cls, user_id: int, lesson_id: int, lesson_progress_id: int = None):
        """Create a new attempt and determine attempt number."""
        # Get last attempt number
        last_attempt = db.session.query(func.max(cls.attempt_number)).filter(
            cls.user_id == user_id,
            cls.lesson_id == lesson_id
        ).scalar() or 0

        attempt = cls(
            user_id=user_id,
            lesson_id=lesson_id,
            lesson_progress_id=lesson_progress_id,
            attempt_number=last_attempt + 1
        )
        db.session.add(attempt)
        return attempt

    def complete(self, score: float, mistakes: list = None, correct: int = 0, total: int = 0):
        """Mark attempt as completed with results."""
        self.completed_at = datetime.now(timezone.utc)
        self.score = score
        self.passed = score >= PASSING_SCORE_PERCENT if score is not None else False
        self.mistakes = mistakes or []
        self.correct_answers = correct
        self.total_questions = total

        if self.started_at and self.completed_at:
            # Ensure both datetimes are timezone-aware
            started = self.started_at
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)

            completed = self.completed_at
            if completed.tzinfo is None:
                completed = completed.replace(tzinfo=timezone.utc)

            delta = completed - started
            self.time_spent_seconds = int(delta.total_seconds())


class ListeningAttempt(db.Model):
    """Tracks each dictation/audio_fill_blank submission for analytics."""
    __tablename__ = 'listening_attempts'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    lesson_id = Column(Integer, ForeignKey('lessons.id', ondelete='CASCADE'), nullable=False)
    score = Column(Float)
    replay_count = Column(Integer, nullable=False, default=0)
    playback_ms = Column(Integer)
    coverage_ms = Column(Integer)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

    __table_args__ = (
        Index('idx_listening_attempts_user_created', 'user_id', 'created_at'),
        Index('idx_listening_attempts_lesson', 'lesson_id'),
    )

    def __repr__(self) -> str:
        return f'<ListeningAttempt id={self.id} user={self.user_id} lesson={self.lesson_id} score={self.score}>'


class ListeningPlayback(db.Model):
    """Resumable playback and latest confirmed result for a course recording."""

    __tablename__ = 'listening_playback'

    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    lesson_id = Column(Integer, ForeignKey('lessons.id', ondelete='CASCADE'), primary_key=True)
    draft = Column(JSON)
    result = Column(JSON)


class PronunciationAttempt(db.Model):
    """Tracks each pronunciation item attempt for analytics and weakness detection."""
    __tablename__ = 'pronunciation_attempts'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    word = Column(db.String(200), nullable=False)
    recognized_text = Column(db.String(500), nullable=False, default='')
    matched = Column(db.Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

    __table_args__ = (
        Index('idx_pronunciation_attempts_user_created', 'user_id', 'created_at'),
        Index('idx_pronunciation_attempts_word', 'word'),
    )

    def __repr__(self) -> str:
        return (
            f'<PronunciationAttempt id={self.id} user={self.user_id} '
            f'word="{self.word}" matched={self.matched}>'
        )


class UserWritingAttempt(db.Model):
    """Tracks each writing_prompt submission for analytics and history."""
    __tablename__ = 'user_writing_attempts'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    lesson_id = Column(Integer, ForeignKey('lessons.id', ondelete='CASCADE'), nullable=False)
    response_text = Column(db.Text, nullable=False)
    word_count = Column(Integer, nullable=False, default=0)
    checklist_completed = Column(db.Boolean, nullable=False, default=False)
    # Historical diagnostics. New attempts leave both fields NULL.
    grammar_error_count = Column(Integer, nullable=True)
    grammar_matches = Column(db.JSON, nullable=True)
    prompt_snapshot = Column(db.JSON(none_as_null=True), nullable=True)
    web_submission_id = Column(String(32), nullable=True)
    web_submission_receipt = Column(db.JSON(none_as_null=True), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

    __table_args__ = (
        Index('idx_writing_attempts_user_created', 'user_id', 'created_at'),
        Index('idx_writing_attempts_user_lesson', 'user_id', 'lesson_id'),
        db.UniqueConstraint('user_id', 'lesson_id', 'web_submission_id', name='uq_writing_web_submission'),
    )

    def __repr__(self) -> str:
        return (
            f'<UserWritingAttempt id={self.id} user={self.user_id} '
            f'lesson={self.lesson_id} words={self.word_count}>'
        )


def save_writing_attempt(
    user_id: int,
    lesson_id: int,
    text: str,
    checklist_completed: bool,
    db_session,
    *,
    prompt_snapshot: dict[str, str | None] | None = None,
    web_submission_id: str | None = None,
) -> 'UserWritingAttempt':
    """Persist a writing attempt and return the new row.

    Word count is computed from the submitted text. Multiple attempts per
    lesson are allowed — each submission creates a new row.
    Caller owns the commit.
    """
    if not text or not text.strip():
        raise ValueError("response_text cannot be empty")
    word_count = len(text.split()) if text.strip() else 0
    attempt = UserWritingAttempt(
        user_id=user_id,
        lesson_id=lesson_id,
        response_text=text,
        word_count=word_count,
        checklist_completed=checklist_completed,
        prompt_snapshot=prompt_snapshot,
        web_submission_id=web_submission_id,
    )
    db_session.session.add(attempt)
    db_session.session.flush()
    return attempt


class ModuleTestOut(db.Model):
    """Попытка сдать модуль экстерном (test-out).

    Прошедший тест получает массовый LessonProgress completed по урокам
    модуля — спайн и prerequisites видят модуль завершённым. XP за экстерн
    не начисляется (экономия времени, не фарм).
    """
    __tablename__ = 'module_test_outs'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    module_id = Column(Integer, ForeignKey('modules.id', ondelete='CASCADE'), nullable=False)
    score = Column(Float, nullable=False, default=0.0)
    passed = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

    __table_args__ = (
        Index('idx_module_test_outs_user_module', 'user_id', 'module_id', 'created_at'),
    )

    def __repr__(self) -> str:
        return (
            f'<ModuleTestOut user={self.user_id} module={self.module_id} '
            f'score={self.score} passed={self.passed}>'
        )


class WordCollocation(db.Model):
    """Collocation phrases associated with a vocabulary word."""
    __tablename__ = 'word_collocations'

    id = Column(Integer, primary_key=True, autoincrement=True)
    word_id = Column(Integer, ForeignKey('collection_words.id', ondelete='CASCADE'), nullable=False)
    collocation_phrase = Column(Text, nullable=False)
    translation = Column(Text, nullable=False)
    example = Column(Text, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

    __table_args__ = (
        Index('idx_word_collocations_word_id', 'word_id'),
    )

    def __repr__(self) -> str:
        return f'<WordCollocation id={self.id} word_id={self.word_id} phrase="{self.collocation_phrase}">'


def get_collocations_for_word(word_id: int, db_session) -> list['WordCollocation']:
    """Return all collocations for a given word, ordered by id."""
    return (
        db_session.session.query(WordCollocation)
        .filter(WordCollocation.word_id == word_id)
        .order_by(WordCollocation.id)
        .all()
    )


class VocabAnnotation(db.Model):
    """User personal notes on vocabulary words."""
    __tablename__ = 'vocab_annotations'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    word_id = Column(Integer, ForeignKey('collection_words.id', ondelete='CASCADE'), nullable=False)
    note = Column(Text, nullable=False)
    added_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

    __table_args__ = (
        Index('idx_vocab_annotations_user_word', 'user_id', 'word_id', unique=True),
        Index('idx_vocab_annotations_user_id', 'user_id'),
    )

    def __repr__(self) -> str:
        return f'<VocabAnnotation id={self.id} user={self.user_id} word={self.word_id}>'


def get_annotation_for_word(user_id: int, word_id: int, db_session) -> 'VocabAnnotation | None':
    """Return the user's annotation for a word, or None."""
    return (
        db_session.session.query(VocabAnnotation)
        .filter(VocabAnnotation.user_id == user_id, VocabAnnotation.word_id == word_id)
        .first()
    )


def save_annotation(user_id: int, word_id: int, note: str, db_session) -> 'VocabAnnotation':
    """Upsert a user annotation for a word. Caller owns the commit."""
    annotation = (
        db_session.session.query(VocabAnnotation)
        .filter(VocabAnnotation.user_id == user_id, VocabAnnotation.word_id == word_id)
        .first()
    )
    if annotation is None:
        annotation = VocabAnnotation(user_id=user_id, word_id=word_id, note=note)
        db_session.session.add(annotation)
    else:
        annotation.note = note
        annotation.added_at = datetime.now(timezone.utc)
    db_session.session.flush()
    return annotation


class DailyStudyMinutes(db.Model):
    """Accumulates study time per user per day across all slot completions."""
    __tablename__ = 'daily_study_minutes'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    study_date = Column(Date, nullable=False)
    minutes = Column(SmallInteger, nullable=False, default=0)

    __table_args__ = (
        Index('idx_daily_study_minutes_user_date', 'user_id', 'study_date', unique=True),
    )

    def __repr__(self) -> str:
        return f'<DailyStudyMinutes user={self.user_id} date={self.study_date} minutes={self.minutes}>'


def add_study_minutes(
    user_id: int,
    study_date,
    minutes: int,
    db_session,
) -> 'DailyStudyMinutes':
    """Add minutes to the user's study total for study_date.

    Upserts: increments existing row or creates a new one. Caller owns
    the commit.
    """
    row = (
        db_session.session.query(DailyStudyMinutes)
        .filter(DailyStudyMinutes.user_id == user_id, DailyStudyMinutes.study_date == study_date)
        .first()
    )
    if row is None:
        row = DailyStudyMinutes(user_id=user_id, study_date=study_date, minutes=minutes)
        db_session.session.add(row)
    else:
        row.minutes = (row.minutes or 0) + minutes
    db_session.session.flush()
    return row


def get_minutes_today(user_id: int, study_date, db_session) -> int:
    """Return total study minutes recorded for user on study_date."""
    row = (
        db_session.session.query(DailyStudyMinutes)
        .filter(DailyStudyMinutes.user_id == user_id, DailyStudyMinutes.study_date == study_date)
        .first()
    )
    return row.minutes if row else 0


class CulturalNote(db.Model):
    """Contextual cultural notes about word usage."""
    __tablename__ = 'cultural_notes'

    id = Column(Integer, primary_key=True, autoincrement=True)
    word_id = Column(Integer, ForeignKey('collection_words.id', ondelete='CASCADE'), nullable=False)
    note = Column(Text, nullable=False)
    context = Column(String(100), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

    __table_args__ = (
        Index('idx_cultural_notes_word_id', 'word_id'),
    )

    def __repr__(self) -> str:
        return f'<CulturalNote id={self.id} word_id={self.word_id} context="{self.context}">'


def get_cultural_notes_for_word(word_id: int, db_session) -> list['CulturalNote']:
    """Return all cultural notes for a given word, ordered by id."""
    return (
        db_session.session.query(CulturalNote)
        .filter(CulturalNote.word_id == word_id)
        .order_by(CulturalNote.id)
        .all()
    )


class LessonFeedback(db.Model):
    """User thumbs up/down feedback for a completed lesson. One row per user per lesson (upsert)."""
    __tablename__ = 'lesson_feedback'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    lesson_id = Column(Integer, ForeignKey('lessons.id', ondelete='CASCADE'), nullable=False)
    rating = Column(SmallInteger, nullable=False)  # 1-5; thumbs down = 1, thumbs up = 5
    comment = Column(Text, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

    __table_args__ = (
        Index('idx_lesson_feedback_user_lesson', 'user_id', 'lesson_id', unique=True),
        Index('idx_lesson_feedback_lesson_id', 'lesson_id'),
    )

    def __repr__(self) -> str:
        return f'<LessonFeedback id={self.id} user_id={self.user_id} lesson_id={self.lesson_id} rating={self.rating}>'


def save_lesson_feedback(user_id: int, lesson_id: int, rating: int, comment: str | None, db_session) -> 'LessonFeedback':
    """Upsert lesson feedback for a user. Rating must be 1-5."""
    row = (
        db_session.session.query(LessonFeedback)
        .filter(LessonFeedback.user_id == user_id, LessonFeedback.lesson_id == lesson_id)
        .first()
    )
    if row is None:
        row = LessonFeedback(user_id=user_id, lesson_id=lesson_id, rating=rating, comment=comment)
        db_session.session.add(row)
    else:
        row.rating = rating
        row.comment = comment
    db_session.session.flush()
    return row


# Import LessonGrade to register it with SQLAlchemy
# This needs to be at the end of the file to avoid circular imports
from app.achievements.models import LessonGrade  # noqa: F401, E402
