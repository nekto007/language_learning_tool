import logging
from datetime import UTC, datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import Index, func
from sqlalchemy.ext.hybrid import hybrid_property

from app.srs.constants import MASTERED_THRESHOLD_DAYS as _MASTERED_DAYS
from app.srs.constants import MATURE_THRESHOLD_DAYS as _MATURE_DAYS
from app.srs.constants import (
    DIRECTION_ENG_RUS,
    DIRECTION_RUS_ENG,
    RATING_DOUBT,
    STATUS_LEARNING,
    STATUS_NEW,
    STATUS_REVIEW,
    CardState,
)
from app.srs.mixins import SRSFieldsMixin
from app.utils.db import db

# A word is only "learned" once BOTH recall directions hold. Recognising the
# English form says nothing about being able to produce it.
_BOTH_DIRECTIONS = frozenset((DIRECTION_ENG_RUS, DIRECTION_RUS_ENG))


PLAN_SRS_SESSION_TYPE = 'cards_linear_plan'
CARD_SESSION_TYPES = ('cards', PLAN_SRS_SESSION_TYPE)


class StudySession(db.Model):
    """
    Model to track study sessions and their results
    """
    __tablename__ = 'study_sessions'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)

    session_type = db.Column(db.String(20), nullable=False, default='cards')  # 'cards', 'quiz', etc.

    # Which curated set a themed quiz run belongs to, written when the session
    # is opened. The completion endpoint used to take the learner's word for it
    # (the slug travels in the request body), so a run started on set A could
    # be reported — and ranked, and fed to `suggest_for_user` — as set B.
    # NULL for every other session type.
    word_set_id = db.Column(
        db.Integer, db.ForeignKey('word_sets.id', ondelete='SET NULL'), nullable=True
    )

    course_lesson_id = db.Column(
        db.Integer, db.ForeignKey('lessons.id', name='fk_study_sessions_course_lesson', ondelete='CASCADE'),
        nullable=True,
    )
    card_round = db.Column(db.JSON, nullable=True)

    start_time = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    end_time = db.Column(db.DateTime, nullable=True)

    words_studied = db.Column(db.Integer, default=0)
    correct_answers = db.Column(db.Integer, default=0)
    incorrect_answers = db.Column(db.Integer, default=0)

    # Relationship
    user = db.relationship('User', backref=db.backref('study_sessions', lazy='dynamic', cascade='all, delete-orphan'))

    def __repr__(self):
        return f"<StudySession {self.id}: {self.session_type} user={self.user_id}>"

    def complete_session(self):
        """Mark the session as complete"""
        self.end_time = datetime.now(timezone.utc)

    @property
    def duration(self):
        """Calculate session duration in minutes"""
        end = self.end_time or datetime.now(timezone.utc)
        
        # Ensure both datetimes are timezone-aware
        if self.start_time and self.start_time.tzinfo is None:
            # If start_time is naive, assume it's UTC
            start = self.start_time.replace(tzinfo=timezone.utc)
        else:
            start = self.start_time
            
        if end and end.tzinfo is None:
            # If end is naive, assume it's UTC
            end = end.replace(tzinfo=timezone.utc)
        
        if not start:
            return 0
            
        delta = end - start
        return round(delta.total_seconds() / 60, 1)

    @property
    def performance_percentage(self):
        """Calculate percentage of correct answers"""
        total = self.correct_answers + self.incorrect_answers
        if total == 0:
            return 0
        return round((self.correct_answers / total) * 100)


class StudySettings(db.Model):
    """
    User preferences for study sessions
    """
    __tablename__ = 'study_settings'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, unique=True)

    # Session settings
    new_words_per_day = db.Column(db.Integer, default=5)
    reviews_per_day = db.Column(db.Integer, default=20)

    # Study preferences
    include_translations = db.Column(db.Boolean, default=True)
    include_examples = db.Column(db.Boolean, default=True)
    include_audio = db.Column(db.Boolean, default=True)

    # Difficulty settings
    show_hint_time = db.Column(db.Integer, default=10)  # Seconds until hint is shown
    # Item 14: personal daily reading goal in minutes; 0 = reading stays optional
    # (no required slot, no norm). Replaces the 5/10 day-of-month alternation.
    reading_minutes_per_day = db.Column(db.SmallInteger, nullable=False, default=0, server_default='0')

    # Relationship
    user = db.relationship('User', backref=db.backref('study_settings', uselist=False, cascade='all, delete-orphan'))

    def __repr__(self):
        return f"<StudySettings user={self.user_id}>"

    @classmethod
    def get_settings(cls, user_id, lock_for_update=False, *, commit_if_created=True):
        """Get or create settings for user

        Args:
            user_id: User ID
            lock_for_update: If True, use SELECT FOR UPDATE to prevent race conditions
            commit_if_created: If False, leave a new row in the caller's transaction.

        Read-path (``lock_for_update=False``) is memoized per request so the
        dashboard / plan assembly doesn't re-query the same row 8+ times.
        Write-path always re-fetches and locks.
        """
        if lock_for_update:
            return cls._fetch_settings(user_id, lock_for_update=True)
        return cls._fetch_settings_cached(user_id, commit_if_created=commit_if_created)

    @classmethod
    def _fetch_settings(cls, user_id, lock_for_update=False, *, commit_if_created=True):
        query = cls.query.filter_by(user_id=user_id)
        if lock_for_update:
            query = query.with_for_update()
        settings = query.first()
        if not settings:
            settings = cls(user_id=user_id)
            db.session.add(settings)
            if not lock_for_update and commit_if_created:
                db.session.commit()
            else:
                db.session.flush()
        return settings

    @classmethod
    def _fetch_settings_cached(cls, user_id, *, commit_if_created=True):
        from app.utils.request_cache import _get_cache

        cache = _get_cache()
        if cache is None:
            return cls._fetch_settings(user_id, commit_if_created=commit_if_created)
        key = ('StudySettings.get_settings', user_id)
        if key not in cache:
            cache[key] = cls._fetch_settings(user_id, commit_if_created=commit_if_created)
        return cache[key]


class GameScore(db.Model):
    """
    Model to track high scores and leaderboards for games
    """
    __tablename__ = 'game_scores'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    game_type = db.Column(db.String(20), nullable=False)  # 'matching', 'quiz', etc.
    difficulty = db.Column(db.String(20), nullable=True)  # 'easy', 'medium', 'hard'
    score = db.Column(db.Integer, default=0)
    time_taken = db.Column(db.Integer, default=0)  # В секундах
    pairs_matched = db.Column(db.Integer, default=0)
    total_pairs = db.Column(db.Integer, default=0)
    moves = db.Column(db.Integer, default=0)
    correct_answers = db.Column(db.Integer, default=0)
    total_questions = db.Column(db.Integer, default=0)
    date_achieved = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    # Relationship
    user = db.relationship('User', backref=db.backref('game_scores', lazy='dynamic', cascade='all, delete-orphan'))

    def __repr__(self):
        return f"<GameScore {self.id}: {self.game_type} score={self.score}>"

    @classmethod
    def get_leaderboard(cls, game_type, difficulty=None, limit=10):
        """Get leaderboard for a game type with eager loading to avoid N+1 queries"""
        from sqlalchemy.orm import joinedload

        query = cls.query.options(joinedload(cls.user)).filter_by(game_type=game_type)

        if difficulty:
            query = query.filter_by(difficulty=difficulty)

        return query.order_by(cls.score.desc()).limit(limit).all()

    def get_rank(self):
        """Get rank of this score in leaderboard"""
        query = GameScore.query.filter(
            GameScore.game_type == self.game_type,
            GameScore.score > self.score
        )

        if self.difficulty:
            query = query.filter_by(difficulty=self.difficulty)

        return query.count() + 1


class UserWord(db.Model):
    """
    Links a user to a word with overall learning status.

    Status is derived from UserCardDirection states:
    - 'new': word added but no cards answered yet (all directions have repetitions=0)
    - 'learning': at least one direction is in learning/relearning state
    - 'review': all directions graduated to review state

    Mature/mastered are thresholds within review, not separate statuses:
    - is_mature: min(interval) >= 21 days
    - is_mastered: min(interval) >= 180 days
    """
    __tablename__ = 'user_words'

    # Thresholds for mature/mastered (in days) — canonical source: app/srs/constants.py
    MATURE_THRESHOLD_DAYS = _MATURE_DAYS
    MASTERED_THRESHOLD_DAYS = _MASTERED_DAYS

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    word_id = db.Column(db.Integer, db.ForeignKey('collection_words.id', ondelete='CASCADE'), nullable=False)

    # Status: new, learning, review (mastered removed - it's now a threshold)
    status = db.Column(db.String(20), default='new')
    # A user can remove a word from their personal SRS without deleting its
    # history. Keep the record so the word is not offered as "new" again.
    srs_excluded = db.Column(
        db.Boolean, default=False, nullable=False, server_default='false',
    )
    srs_excluded_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    # Relationships
    user = db.relationship('User', backref=db.backref('user_words', lazy='dynamic', cascade='all, delete-orphan'))
    word = db.relationship('CollectionWords',
                           backref=db.backref('user_words', lazy='dynamic', cascade='all, delete-orphan'))
    directions = db.relationship('UserCardDirection', backref='user_word', lazy='dynamic', cascade='all, delete-orphan')

    __table_args__ = (
        db.UniqueConstraint('user_id', 'word_id', name='uix_user_word'),
        Index('idx_user_word_user_id', 'user_id'),
        Index('idx_user_word_word_id', 'word_id'),
        Index('idx_user_word_status', 'status'),
        Index('idx_user_word_user_status', 'user_id', 'status'),
    )

    def __init__(self, user_id, word_id):
        self.user_id = user_id
        self.word_id = word_id
        self.status = 'new'

    def __repr__(self):
        return f"<UserWord {self.id}: user={self.user_id} word={self.word_id} status={self.status}>"

    @classmethod
    def get_or_create(cls, user_id: int, word_id: int) -> 'UserWord':
        """Get existing user_word or create a new one.

        Safe under concurrent writers: the INSERT is wrapped in a savepoint;
        if another writer raced us and the ``uix_user_word`` unique constraint
        fires, the savepoint rolls back and we re-fetch the row that landed.
        Same pattern as ``UserGrammarExercise.get_or_create``.
        """
        from sqlalchemy.exc import IntegrityError

        user_word = cls.query.filter_by(user_id=user_id, word_id=word_id).first()
        if user_word is None:
            user_word = cls(user_id=user_id, word_id=word_id)
            try:
                with db.session.begin_nested():
                    db.session.add(user_word)
            except IntegrityError:
                user_word = cls.query.filter_by(user_id=user_id, word_id=word_id).first()
        return user_word

    def recalculate_status(self):
        """
        Derive status from UserCardDirection states.

        Priority:
        1. Any direction in 'learning' or 'relearning' → 'learning'
        2. BOTH directions present and all in 'review'  → 'review'
        3. Any direction already graded                 → 'learning'
        4. Otherwise                                    → 'new'

        Rule 2 is the important one: without the both-directions requirement a
        single "Знаю" on a freshly seen word created one direction, jumped it
        straight to REVIEW and the word counted as learned — in the achievement
        totals and in every "выучено" widget — after one keypress.

        Exclusion is deliberately not consulted here. Status describes learning
        progress; hiding an excluded word is the visibility rule's job
        (app/srs/visibility.py). Returning early for excluded words used to
        freeze their status forever, which is why the dashboard and the
        achievement counters disagreed about the same user.
        """
        directions_list = self.directions.all()

        if not directions_list:
            # No directions yet - keep as 'new'
            return

        states = [d.state for d in directions_list]
        has_both_directions = _BOTH_DIRECTIONS.issubset({d.direction for d in directions_list})

        if any(s in (CardState.LEARNING.value, CardState.RELEARNING.value) for s in states):
            new_status = STATUS_LEARNING
        elif has_both_directions and all(s == CardState.REVIEW.value for s in states):
            new_status = STATUS_REVIEW
        elif any(
            d.first_reviewed is not None or d.state != CardState.NEW.value
            for d in directions_list
        ):
            # Started, but not finished in both directions.
            new_status = STATUS_LEARNING
        else:
            new_status = STATUS_NEW

        if self.status != new_status:
            self.status = new_status
            self.updated_at = datetime.now(timezone.utc)

            if new_status == STATUS_REVIEW:
                try:
                    from app.achievements.services import AchievementService
                    AchievementService.check_words_learned_achievements(self.user_id)
                except Exception:
                    pass

    @property
    def min_interval(self):
        """Get minimum interval across all directions (in days)."""
        directions_list = self.directions.all()
        if not directions_list:
            return 0
        intervals = [d.interval for d in directions_list if d.interval is not None]
        return min(intervals) if intervals else 0

    @property
    def is_mature(self):
        """Word is mature once its shortest interval reaches MATURE_THRESHOLD_DAYS."""
        return self.status == STATUS_REVIEW and self.min_interval >= self.MATURE_THRESHOLD_DAYS

    @property
    def is_mastered(self):
        """Word is mastered once its shortest interval reaches MASTERED_THRESHOLD_DAYS.

        'mastered' is a threshold on top of 'review', never a stored status.
        """
        return self.status == STATUS_REVIEW and self.min_interval >= self.MASTERED_THRESHOLD_DAYS

    def update_status(self, new_status):
        """Update the status of the user word (legacy method, prefer recalculate_status)"""
        self.status = new_status
        self.updated_at = datetime.now(timezone.utc)
        db.session.flush()

        if new_status == 'review':
            try:
                from app.achievements.services import AchievementService
                AchievementService.check_words_learned_achievements(self.user_id)
            except Exception:
                pass

    @hybrid_property
    def performance_percentage(self):
        """Calculate percentage of correct answers across all directions"""
        directions = UserCardDirection.query.filter_by(user_word_id=self.id).all()
        total_correct = sum(d.correct_count for d in directions)
        total_incorrect = sum(d.incorrect_count for d in directions)
        total = total_correct + total_incorrect

        if total == 0:
            return 0
        return round((total_correct / total) * 100)

    @performance_percentage.expression
    def performance_percentage(cls):
        """SQL expression for calculating percentage"""
        return (
            db.session.query(
                func.sum(UserCardDirection.correct_count) * 100.0 /
                func.sum(UserCardDirection.correct_count + UserCardDirection.incorrect_count)
            )
            .filter(UserCardDirection.user_word_id == cls.id)
            .scalar_subquery()
        )


class ReaderPhrase(db.Model):
    """Private phrase enrolled through the reader, independent of a deck row."""

    __tablename__ = 'reader_phrases'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    identity = db.Column(db.String(64), nullable=False)
    english_word = db.Column(db.String(400), nullable=False)
    russian_word = db.Column(db.String(400), nullable=False)
    contexts = db.Column(db.JSON, nullable=False, default=list)
    srs_excluded = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    directions = db.relationship('UserCardDirection', backref='reader_phrase', lazy='dynamic',
                                 cascade='all, delete-orphan')

    __table_args__ = (
        db.UniqueConstraint('user_id', 'identity', name='uq_reader_phrase_identity'),
    )

    @property
    def sentences(self) -> str:
        return '\n\n'.join(
            c['sentence'] + ('\n' + c['translation'] if c.get('translation') else '')
            for c in self.contexts
        )


class UserCardDirection(SRSFieldsMixin, db.Model):
    """
    Represents a specific direction (eng→rus or rus→eng) for a user's word.
    Tracks spaced repetition parameters for each direction separately.

    Anki-like state machine:
        NEW → LEARNING → REVIEW ⟷ RELEARNING
    """
    __tablename__ = 'user_card_directions'

    id = db.Column(db.Integer, primary_key=True)
    user_word_id = db.Column(db.Integer, db.ForeignKey('user_words.id', ondelete='CASCADE'), nullable=True)
    reader_phrase_id = db.Column(db.Integer, db.ForeignKey('reader_phrases.id', name='fk_srs_direction_reader_phrase', ondelete='CASCADE'), nullable=True)
    direction = db.Column(db.String(10), nullable=False)  # 'eng-rus' or 'rus-eng'

    # Anki-like card state: 'new', 'learning', 'review', 'relearning'
    state = db.Column(db.String(15), default='new', nullable=False)

    # Learning step index (0-based, for LEARNING and RELEARNING states)
    step_index = db.Column(db.Integer, default=0, nullable=False)

    # Lapse count (number of times card went from REVIEW to RELEARNING)
    lapses = db.Column(db.Integer, default=0, nullable=False)

    # Per-direction recovery state. Unlike ``lapses``, the score includes
    # failures during LEARNING and RELEARNING, so we can intervene before a
    # card becomes a long-term leech.
    difficulty_score = db.Column(
        db.Integer, default=0, nullable=False, server_default='0',
    )
    recovery_required = db.Column(
        db.Boolean, default=False, nullable=False, server_default='false',
    )
    recovery_successes = db.Column(
        db.Integer, default=0, nullable=False, server_default='0',
    )
    recovery_due_at = db.Column(db.DateTime, nullable=True)

    # Bury until - card won't be shown until this timestamp (for session-level bury)
    buried_until = db.Column(db.DateTime, nullable=True)

    # Consecutive leech burials without an intervening successful review.
    # Drives progressive ``bury_days`` scaling in ``_handle_review``
    # (Раздел 9 of docs/srs-fix-plan.md). Resets to 0 when the card is
    # graded ≥ Doubt while in or returning to REVIEW.
    consecutive_leech_burials = db.Column(
        db.Integer, default=0, nullable=False, server_default='0',
    )

    # Spaced repetition parameters
    repetitions = db.Column(db.Integer, default=0)
    ease_factor = db.Column(db.Float, default=2.5)
    interval = db.Column(db.Integer, default=0)
    last_reviewed = db.Column(db.DateTime, nullable=True)
    first_reviewed = db.Column(db.DateTime, nullable=True)  # When card was first studied (for new card limit tracking)
    next_review = db.Column(db.DateTime, nullable=True, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    session_attempts = db.Column(db.Integer, default=0)

    # Stats
    correct_count = db.Column(db.Integer, default=0)
    incorrect_count = db.Column(db.Integer, default=0)

    # Source of this card: 'lesson_vocab', 'book_reading', 'custom_list', 'manual', or None
    source = db.Column(db.String(50), nullable=True)

    __table_args__ = (
        db.UniqueConstraint('user_word_id', 'direction', name='uix_user_word_direction'),
        db.UniqueConstraint('reader_phrase_id', 'direction', name='uq_reader_phrase_direction'),
        db.CheckConstraint('(user_word_id IS NULL) <> (reader_phrase_id IS NULL)',
                           name='ck_srs_direction_one_parent'),
        Index('idx_card_direction_user_word_id', 'user_word_id'),
        Index('idx_card_direction_next_review', 'next_review'),
        Index('idx_card_direction_state', 'state'),
        Index('idx_card_direction_buried_until', 'buried_until'),
        Index('idx_card_direction_state_review', 'state', 'next_review'),
    )

    def __repr__(self):
        return f"<UserCardDirection {self.id}: word={self.user_word_id} {self.direction} state={self.state}>"

    def __init__(self, user_word_id, direction, source=None, **kwargs):
        from app.srs.constants import DEFAULT_EASE_FACTOR

        self.user_word_id = user_word_id
        self.direction = direction
        self.source = source
        self.state = 'new'
        self.step_index = 0
        self.lapses = 0
        self.difficulty_score = 0
        self.recovery_required = False
        self.recovery_successes = 0
        self.recovery_due_at = None
        self.repetitions = 0
        self.ease_factor = DEFAULT_EASE_FACTOR
        self.interval = 0
        self.correct_count = 0
        self.incorrect_count = 0
        self.next_review = datetime.now(timezone.utc).replace(tzinfo=None)
        self.buried_until = None
        for k, v in kwargs.items():
            setattr(self, k, v)

    @classmethod
    def get_or_create(
        cls,
        user_word_id: int,
        direction: str,
        source: Optional[str] = None,
    ) -> 'UserCardDirection':
        """Get existing direction row or create a new one.

        Safe under concurrent writers: the INSERT is wrapped in a savepoint;
        if another writer raced us and the ``uix_user_word_direction`` unique
        constraint fires, the savepoint rolls back and we re-fetch the row
        that landed. Same pattern as ``UserWord.get_or_create`` /
        ``UserGrammarExercise.get_or_create`` — used by lesson card prep,
        ``UnifiedSRSService.get_or_create_cards_for_word`` and book vocab
        pull, all of which can race on the same ``(user_word_id, direction)``.
        """
        from sqlalchemy.exc import IntegrityError

        direction_row = cls.query.filter_by(
            user_word_id=user_word_id, direction=direction,
        ).first()
        if direction_row is None:
            direction_row = cls(
                user_word_id=user_word_id, direction=direction, source=source,
            )
            try:
                with db.session.begin_nested():
                    db.session.add(direction_row)
            except IntegrityError:
                direction_row = cls.query.filter_by(
                    user_word_id=user_word_id, direction=direction,
                ).first()
        return direction_row

    def bury_for_session(self, session_duration_hours: int = 4):
        """
        Bury card for the rest of the study session.
        Default assumes a session is about 4 hours max.

        Never shortens a longer rest: the same grade that exhausts the session
        attempts can also trigger the multi-day automatic rest, and overwriting
        it here would put the card back in tomorrow's queue.
        """
        until = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=session_duration_hours)
        if self.buried_until is None or self.buried_until < until:
            self.buried_until = until

    @property
    def is_buried(self) -> bool:
        """Check if this card is currently resting."""
        from app.srs.visibility import is_card_resting
        return is_card_resting(self)

    @property
    def is_leech(self) -> bool:
        """
        Check if this card is a 'leech' (stuck card with many lapses).
        Leech cards should show hints/examples to help the user.
        """
        from app.srs.constants import LEECH_THRESHOLD
        return (self.lapses or 0) >= LEECH_THRESHOLD

    def update_after_review(self, quality, *, context: str | None = None, session_id=None):
        """
        Update SRS parameters after review using Anki-like state machine.

        SM-2 math delegated to UnifiedSRSService.calculate_sm2_update so both
        grading surfaces share one engine. This wrapper additionally updates
        UserWord aggregate counters (correct/incorrect counts, session_attempts)
        and first_reviewed/last_reviewed timestamps — fields not managed by
        the canonical grade_card path.

        Caller commits.

        Returns:
            interval_days (int)
        """
        from app.srs.constants import (
            DEFAULT_EASE_FACTOR,
            RATING_DOUBT,
            CardState,
            quality_to_rating,
        )
        from app.srs.difficulty import update_recovery_state
        from app.srs.grade_log import CardSnapshot, record_grade_event
        from app.srs.scheduling import apply_review_schedule
        from app.srs.service import UnifiedSRSService

        # Map to unified 1-2-3 scale for legacy compatibility
        rating = quality_to_rating(quality)
        before = CardSnapshot.of(self)  # item 11: the grade log keeps the pre-answer state

        # Update correct/incorrect count
        if rating >= RATING_DOUBT:
            self.correct_count = (self.correct_count or 0) + 1
        else:
            self.incorrect_count = (self.incorrect_count or 0) + 1

        # Increment session_attempts
        self.session_attempts = (self.session_attempts or 0) + 1

        # Capture first-review flag before the engine mutates state.
        is_first_review = self.first_reviewed is None

        # Delegate SM-2 math to the canonical engine. Pass the leech-bury
        # streak so progressive bury scaling matches grade_card.
        previous_state = self.state or CardState.NEW.value
        update_result = UnifiedSRSService.calculate_sm2_update(
            rating=rating,
            state=previous_state,
            step_index=self.step_index or 0,
            repetitions=self.repetitions or 0,
            interval=self.interval or 0,
            ease_factor=self.ease_factor or DEFAULT_EASE_FACTOR,
            lapses=self.lapses or 0,
            consecutive_leech_burials=self.consecutive_leech_burials or 0,
            difficulty_score=self.difficulty_score or 0,
        )

        # Apply SM-2 results
        self.state = update_result['state']
        self.step_index = update_result['step_index']
        self.repetitions = update_result['repetitions']
        self.interval = update_result['interval']
        self.ease_factor = update_result['ease_factor']
        self.lapses = update_result['lapses']

        # Day-anchored review timestamps + next_review — shared with
        # grade_card so both grading surfaces schedule identically (user-local
        # midnight, not a raw UTC instant). See app/srs/scheduling.py.
        owner = self.user_word or self.reader_phrase
        user_id = owner.user_id if owner else None
        apply_review_schedule(
            self,
            update_result,
            rating=rating,
            is_first_review=is_first_review,
            user_id=user_id,
            db=db,
            was_new=previous_state == CardState.NEW.value,
        )

        update_recovery_state(
            self,
            rating=rating,
            previous_state=previous_state,
        )

        # Update the parent UserWord status if needed
        record_grade_event(
            self, rating=rating, before=before, user_id=user_id,
            context=context, session_id=session_id,
        )
        # The grade event must reach the database before anything best-effort
        # runs: an INSERT failure here has to surface to the caller (and roll
        # the grade back), not be swallowed by the guard below.
        db.session.flush()
        # The accuracy-tier floor used to be persisted only by grade_card;
        # every /study, lesson, game and book grade goes through here, so a
        # drop measured on those grades never stuck. Best-effort in a savepoint
        # so a failure leaves the session usable for the rest of the grade.
        if user_id is not None:
            try:
                from app.study.services import SRSService
                with db.session.begin_nested():
                    SRSService.record_tier_state(user_id)
            except Exception:
                logging.getLogger(__name__).warning(
                    "record_tier_state failed for user=%s", user_id, exc_info=True,
                )
        if self.user_word_id is not None:
            self.update_user_word_status()

        # Increment total_cards_reviewed in UserStatistics (best-effort)
        try:
            from app.achievements.services import StatisticsService
            if user_id is not None:
                _stats = StatisticsService.get_or_create_statistics(user_id)
                _stats.total_cards_reviewed = (_stats.total_cards_reviewed or 0) + 1
        except Exception:
            pass

        return self.interval

    def update_user_word_status(self):
        """Update the parent UserWord status based on card states using recalculate_status()

        Locks the parent row: grading both directions of a word concurrently
        otherwise lets each transaction read the other's pre-grade state, so
        the word never reaches 'review' until some later grade.
        Lock order is always direction → user_word.
        """
        # Flush first so that direction.all() query sees the updated state
        db.session.flush()
        user_word = (
            UserWord.query
            .filter_by(id=self.user_word_id)
            .with_for_update()
            .first()
        )
        if user_word:
            user_word.recalculate_status()
            db.session.flush()  # Flush the status change

    @property
    def due_for_review(self):
        """Check if this direction is due for review"""
        if not self.next_review:
            return True
        now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
        next_naive = self.next_review.replace(tzinfo=None) if self.next_review.tzinfo else self.next_review
        return now_naive >= next_naive

    @property
    def days_until_review(self):
        """Calculate days until next review"""
        if not self.next_review or self.due_for_review:
            return 0

        # Ensure next_review is timezone-aware
        if self.next_review.tzinfo is None:
            next_review_aware = self.next_review.replace(tzinfo=timezone.utc)
        else:
            next_review_aware = self.next_review

        delta = next_review_aware - datetime.now(timezone.utc)
        return max(0, delta.days)


class CardGradeEvent(db.Model):
    """One row per grade of one card direction (lesson audit item 11, 2026-09-06).

    The adaptive SRS tier used to infer «recent accuracy» from the lifetime
    ``correct_count`` / ``incorrect_count`` of the recently touched cards, so a
    learner coming back to an old deck stayed in ``collapse`` on years-old
    misses and the review budget shrank to the 5-card floor. This log keeps
    every grade together with the card state *before* the answer, so
    retention is measured on genuine mature reviews and nothing else.

    Appended by both grading surfaces (``UnifiedSRSService.grade_card`` and
    ``UserCardDirection.update_after_review``) through
    :func:`app.srs.grade_log.record_grade_event`. Flush-only; the caller
    commits together with the grade itself, so a rolled-back grade leaves no
    orphan event. Append-only: rows are never updated.
    """
    __tablename__ = 'card_grade_events'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    direction_id = db.Column(
        db.Integer, db.ForeignKey('user_card_directions.id', ondelete='CASCADE'), nullable=False
    )
    word_id = db.Column(db.Integer, nullable=True)  # denormalised for analytics; no FK on purpose
    reader_phrase_id = db.Column(db.Integer, nullable=True)  # same lifetime as the direction via its FK
    rating = db.Column(db.SmallInteger, nullable=False)  # 1 don't know · 2 doubt · 3 know
    state_before = db.Column(db.String(16), nullable=False)
    step_before = db.Column(db.SmallInteger, nullable=False, default=0)
    interval_before = db.Column(db.Integer, nullable=False, default=0)
    ease_before = db.Column(db.Float, nullable=True)
    lapses_before = db.Column(db.Integer, nullable=False, default=0)
    state_after = db.Column(db.String(16), nullable=False)
    interval_after = db.Column(db.Integer, nullable=False, default=0)
    ease_after = db.Column(db.Float, nullable=True)
    is_first_review = db.Column(db.Boolean, nullable=False, default=False)
    context = db.Column(db.String(32), nullable=True)  # study / lesson / game / book / srs_api …
    session_id = db.Column(
        db.Integer, db.ForeignKey('study_sessions.id', ondelete='SET NULL'), nullable=True
    )
    graded_at = db.Column(
        db.DateTime, nullable=False,
        default=lambda: datetime.now(UTC).replace(tzinfo=None),  # naive UTC, like the SRS columns
    )

    __table_args__ = (
        Index('ix_card_grade_events_user_graded', 'user_id', 'graded_at'),
        Index('ix_card_grade_events_direction', 'direction_id'),
        # The retention metric reads «last N grades of REVIEW-state cards, newest
        # first»; a partial index keeps that a short index-only walk as the log grows.
        Index(
            'ix_card_grade_events_mature_recent',
            'user_id', db.desc('graded_at'), db.desc('id'),
            postgresql_where=db.text("state_before = 'review'"),
        ),
    )

    @property
    def is_correct(self) -> bool:
        """«Сомневаюсь» counts as recalled, the same rule as the lifetime counters."""
        return (self.rating or 0) >= RATING_DOUBT

    def __repr__(self) -> str:
        return f'<CardGradeEvent user={self.user_id} dir={self.direction_id} {self.state_before}->{self.state_after} r={self.rating}>'


class QuizDeck(db.Model):
    """
    Quiz deck - a collection of words for quiz
    """
    __tablename__ = 'quiz_decks'

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)

    # Owner
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)

    # Sharing
    is_public = db.Column(db.Boolean, default=False)
    share_code = db.Column(db.String(20), unique=True, nullable=True, index=True)

    # Synchronization (for copied decks)
    parent_deck_id = db.Column(db.Integer, db.ForeignKey('quiz_decks.id'), nullable=True, index=True)
    last_synced_at = db.Column(db.DateTime, nullable=True)

    # Per-deck limits (NULL = fallback to StudySettings)
    new_words_per_day = db.Column(db.Integer, nullable=True)
    reviews_per_day = db.Column(db.Integer, nullable=True)

    # Stats
    times_played = db.Column(db.Integer, default=0)
    average_score = db.Column(db.Float, default=0.0)

    # Timestamps
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    # Relationships
    user = db.relationship('User', foreign_keys=[user_id], backref=db.backref('quiz_decks', lazy='dynamic', cascade='all, delete-orphan'))
    words = db.relationship('QuizDeckWord', back_populates='deck', cascade='all, delete-orphan', lazy='dynamic')
    results = db.relationship('QuizResult', back_populates='deck', cascade='all, delete-orphan', lazy='dynamic')
    parent_deck = db.relationship('QuizDeck', remote_side=[id], backref='forks')

    def get_new_words_limit(self, user_settings):
        """Get effective new words limit with fallback to user settings."""
        return self.new_words_per_day if self.new_words_per_day is not None else user_settings.new_words_per_day

    def get_reviews_limit(self, user_settings):
        """Get effective reviews limit with fallback to user settings."""
        return self.reviews_per_day if self.reviews_per_day is not None else user_settings.reviews_per_day

    def generate_share_code(self):
        """Generate unique share code for this deck"""
        import secrets
        import string
        while True:
            code = ''.join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(8))
            if not QuizDeck.query.filter_by(share_code=code).first():
                self.share_code = code
                return code

    @property
    def word_count(self):
        """Get total number of words in deck.

        Returns the cached value set by batch-preloading in routes (via _word_count)
        to avoid N+1 queries when iterating over multiple decks.
        """
        if '_word_count' in self.__dict__:
            return self.__dict__['_word_count']
        return self.words.count()

    def sync_from_parent(self):
        """Synchronize this deck with its parent: add new words only"""
        if not self.parent_deck:
            return 0

        # Get current word_ids in this deck
        current_word_ids = {w.word_id for w in self.words.all() if w.word_id}

        # Get words from parent deck
        parent_words = self.parent_deck.words.order_by(QuizDeckWord.order_index).all()

        added_count = 0
        for parent_word in parent_words:
            # Skip custom words without word_id
            if not parent_word.word_id:
                continue

            # Add only new words (not already in this deck)
            if parent_word.word_id not in current_word_ids:
                # Get or create UserWord for the deck owner
                user_word = UserWord.get_or_create(self.user_id, parent_word.word_id)

                new_word = QuizDeckWord(
                    deck_id=self.id,
                    word_id=parent_word.word_id,
                    user_word_id=user_word.id,  # Link to owner's UserWord
                    custom_english=parent_word.custom_english,
                    custom_russian=parent_word.custom_russian,
                    custom_sentences=parent_word.custom_sentences,
                    order_index=parent_word.order_index
                )
                db.session.add(new_word)
                added_count += 1

        # Update last sync timestamp
        self.last_synced_at = datetime.now(timezone.utc)

        return added_count

    def sync_to_forks(self):
        """Synchronize all forks of this deck (called when author saves changes)"""
        if not self.is_public:
            return 0, 0

        # Get all forks (copied decks)
        forks = QuizDeck.query.filter_by(parent_deck_id=self.id).all()

        if not forks:
            return 0, 0

        total_added = 0
        for fork in forks:
            added = fork.sync_from_parent()
            total_added += added

        db.session.commit()

        return len(forks), total_added

    def __repr__(self):
        return f'<QuizDeck {self.title}>'


class QuizDeckWord(db.Model):
    """
    Word in a quiz deck
    Can reference existing word from collection_words or be a custom word
    """
    __tablename__ = 'quiz_deck_words'

    id = db.Column(db.Integer, primary_key=True)
    deck_id = db.Column(db.Integer, db.ForeignKey('quiz_decks.id', ondelete='CASCADE'), nullable=False)

    # Reference to existing word (optional)
    word_id = db.Column(db.Integer, db.ForeignKey('collection_words.id', ondelete='SET NULL'), nullable=True)

    # Direct link to user's word learning status (for efficient statistics)
    user_word_id = db.Column(
        db.Integer,
        db.ForeignKey('user_words.id', ondelete='SET NULL'),
        nullable=True,
        index=True
    )

    # Custom word fields (used if word_id is NULL)
    custom_english = db.Column(db.String(200), nullable=True)
    custom_russian = db.Column(db.String(200), nullable=True)
    custom_sentences = db.Column(db.Text, nullable=True)
    custom_audio_url = db.Column(db.String(500), nullable=True)

    # Order in deck
    order_index = db.Column(db.Integer, default=0)

    # Timestamps
    added_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    # Relationships
    deck = db.relationship('QuizDeck', back_populates='words')
    word = db.relationship('CollectionWords', foreign_keys=[word_id])
    user_word = db.relationship('UserWord', backref='deck_words')

    __table_args__ = (
        db.UniqueConstraint('deck_id', 'word_id', name='uix_deck_word'),
        Index('idx_deck_word_deck_id', 'deck_id'),
        Index('idx_deck_word_word_id', 'word_id'),
        Index('idx_deck_word_user_word_id', 'user_word_id'),
    )

    @property
    def english_word(self):
        """Get English word - custom override takes priority"""
        if self.custom_english:
            return self.custom_english
        if self.word:
            return self.word.english_word
        return None

    @property
    def russian_word(self):
        """Get Russian word - custom override takes priority"""
        if self.custom_russian:
            return self.custom_russian
        if self.word:
            return self.word.russian_word
        return None

    @property
    def sentences(self):
        """Get sentences - custom override takes priority"""
        if self.custom_sentences:
            return self.custom_sentences
        if self.word and self.word.sentences:
            return self.word.sentences
        return None

    @property
    def audio_url(self):
        """
        Get audio URL from collection_words or custom.
        Supports both formats in DB:
        - Clean filename: pronunciation_en_word.mp3
        - Legacy Anki format: [sound:pronunciation_en_word.mp3]
        """
        if self.word and self.word.get_download == 1 and self.word.listening:
            filename = self.word.listening
            # Extract filename from Anki format if needed
            if filename.startswith('[sound:') and filename.endswith(']'):
                filename = filename[7:-1]
            return f'/static/audio/{filename}'
        return self.custom_audio_url

    def __repr__(self):
        return f'<QuizDeckWord {self.english_word}>'


class QuizResult(db.Model):
    """
    Result of completing a quiz deck
    """
    __tablename__ = 'quiz_results'

    id = db.Column(db.Integer, primary_key=True)
    deck_id = db.Column(db.Integer, db.ForeignKey('quiz_decks.id', ondelete='CASCADE'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)

    # Results
    total_questions = db.Column(db.Integer, nullable=False)
    correct_answers = db.Column(db.Integer, nullable=False)
    score_percentage = db.Column(db.Float, nullable=False)
    time_taken = db.Column(db.Integer, nullable=False)  # seconds

    # Timestamps
    completed_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), index=True)

    # Relationships
    deck = db.relationship('QuizDeck', back_populates='results')
    user = db.relationship('User', backref=db.backref('quiz_results', lazy='dynamic', cascade='all, delete-orphan'))

    __table_args__ = (
        Index('idx_quiz_result_deck_user', 'deck_id', 'user_id'),
        Index('idx_quiz_result_completed', 'completed_at'),
    )

    def __repr__(self):
        return f'<QuizResult user={self.user_id} deck={self.deck_id} score={self.score_percentage}%>'


# Accent names a curated set may carry. Stored as a NAME, never a hex colour:
# the template turns it into a class (`wset-card--indigo`), so no colour value
# is ever printed into a `style="..."` attribute — inline styles would need a
# CSP exemption that the rest of the cabinet does not take.
WORD_SET_ACCENTS = (
    'indigo',
    'violet',
    'blue',
    'teal',
    'green',
    'amber',
    'rose',
    'slate',
)

DEFAULT_WORD_SET_ACCENT = 'indigo'

# Companion course a set may belong to. NULL is the general catalogue
# («Цвета», «Еда»); a named course is shown as its own section on /study/sets
# and gets its own plan item instead of competing with ``word_set_quiz``.
# Phase 0 of «Живой английский» (D46) runs entirely on sets marked with
# ``LIVING_ENGLISH_COURSE``; the real course replaces it after the January
# course architecture.
LIVING_ENGLISH_COURSE = 'living_english'
WORD_SET_COURSES = (LIVING_ENGLISH_COURSE,)

# Per-entry usage metadata of a phrase set. Stored as short codes so the
# template, not the importer, owns the wording.
WORD_SET_REGISTERS = ('neutral', 'informal', 'chat')
WORD_SET_REGIONS = ('both', 'UK', 'US')


class WordSet(db.Model):
    """A curated, themed group of words — «Цвета», «Одежда», «Еда».

    Distinct from :class:`~app.words.models.Topic` on purpose. Topics are an
    open, machine-populated space (thousands of rows, most holding a single
    word) and stay the admin/import-side vocabulary. A WordSet is the
    editorially controlled surface a learner actually browses and quizzes.
    """

    __tablename__ = 'word_sets'

    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(80), unique=True, nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    description = db.Column(db.Text, nullable=True)

    # Presentation
    icon = db.Column(db.String(8), nullable=True)  # single emoji
    accent = db.Column(db.String(20), nullable=False, default=DEFAULT_WORD_SET_ACCENT)

    # Optional CEFR scoping; NULL means "any level".
    level = db.Column(db.String(10), nullable=True)

    sort_order = db.Column(db.Integer, nullable=False, default=0)
    is_published = db.Column(db.Boolean, nullable=False, default=True)

    # Companion course (``WORD_SET_COURSES``); NULL = the general catalogue.
    course = db.Column(db.String(32), nullable=True, index=True)

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    entries = db.relationship(
        'WordSetWord',
        back_populates='word_set',
        cascade='all, delete-orphan',
        lazy='dynamic',
        order_by='WordSetWord.order_index',
    )
    # Name and description per learner locale; the Russian base stays on the
    # columns above (see ``WordSetTranslation``).
    translations = db.relationship(
        'WordSetTranslation',
        cascade='all, delete-orphan',
        passive_deletes=True,
    )

    __table_args__ = (
        Index('idx_word_set_published_order', 'is_published', 'sort_order'),
    )

    def __repr__(self):
        return f'<WordSet {self.slug} ({self.name})>'


class WordSetWord(db.Model):
    """Membership row: one word inside one curated set."""

    __tablename__ = 'word_set_words'

    id = db.Column(db.Integer, primary_key=True)
    set_id = db.Column(
        db.Integer, db.ForeignKey('word_sets.id', ondelete='CASCADE'), nullable=False
    )
    word_id = db.Column(
        db.Integer, db.ForeignKey('collection_words.id', ondelete='CASCADE'), nullable=False
    )
    order_index = db.Column(db.Integer, nullable=False, default=0)

    # Usage metadata of THIS entry inside THIS set. Lives on the membership
    # row, not on ``collection_words``: the dictionary row is shared by every
    # deck, topic and book, while «нейтрально, о задаче или экзамене» is an
    # editorial note of one course. All nullable — ordinary sets leave them
    # empty, and rows written before the column existed stay valid.
    usage_note = db.Column(db.Text, nullable=True)
    example = db.Column(db.Text, nullable=True)
    example_translation = db.Column(db.Text, nullable=True)
    register = db.Column(db.String(16), nullable=True)  # WORD_SET_REGISTERS
    region = db.Column(db.String(8), nullable=True)  # WORD_SET_REGIONS
    # The set's own translation of this entry. Curated set files carry a
    # translation reviewed to be distinct within the set (the quiz draws wrong
    # options from the other entries), while the shared dictionary row often
    # holds a longer, overlapping one that a course file must not rewrite.
    # Learner-facing set readers prefer this column; NULL falls back to
    # ``CollectionWords.russian_word``.
    translation = db.Column(db.String(255), nullable=True)

    word_set = db.relationship('WordSet', back_populates='entries')
    word = db.relationship('CollectionWords')
    translations = db.relationship(
        'WordSetWordTranslation',
        cascade='all, delete-orphan',
        passive_deletes=True,
    )

    __table_args__ = (
        db.UniqueConstraint('set_id', 'word_id', name='uix_word_set_word'),
        Index('idx_word_set_word_set', 'set_id'),
        Index('idx_word_set_word_word', 'word_id'),
    )

    def __repr__(self):
        return f'<WordSetWord set={self.set_id} word={self.word_id}>'


class WordSetTranslation(db.Model):
    """A set's name and description in one learner locale other than Russian.

    Russian is the base and stays on ``word_sets.name``/``description``. A
    regional locale (``es-419``, ``pt-PT``) may carry only what differs from
    its base (``es-ES``, ``pt-BR``); readers merge field by field along the
    learner's locale chain.
    """

    __tablename__ = 'word_set_translations'

    id = db.Column(db.Integer, primary_key=True)
    set_id = db.Column(
        db.Integer, db.ForeignKey('word_sets.id', ondelete='CASCADE'), nullable=False
    )
    locale = db.Column(db.String(24), nullable=False)
    name = db.Column(db.String(120), nullable=True)
    description = db.Column(db.Text, nullable=True)

    __table_args__ = (
        db.UniqueConstraint('set_id', 'locale', name='uq_word_set_translation_locale'),
    )


class WordSetWordTranslation(db.Model):
    """One set entry's translation, usage note and example translation in one locale.

    Same rules as ``WordSetTranslation``: Russian stays on ``word_set_words``,
    regional locales may carry only the fields that differ from their base.
    An entry with no translation anywhere in the learner's chain is not shown
    to that learner — neither as a question nor as a wrong option.
    """

    __tablename__ = 'word_set_word_translations'

    id = db.Column(db.Integer, primary_key=True)
    word_set_word_id = db.Column(
        db.Integer, db.ForeignKey('word_set_words.id', ondelete='CASCADE'), nullable=False
    )
    locale = db.Column(db.String(24), nullable=False)
    translation = db.Column(db.String(255), nullable=True)
    usage_note = db.Column(db.Text, nullable=True)
    example_translation = db.Column(db.Text, nullable=True)

    __table_args__ = (
        db.UniqueConstraint(
            'word_set_word_id', 'locale', name='uq_word_set_word_translation_locale',
        ),
    )


class WordSetQuizResult(db.Model):
    """One completed themed quiz.

    Mirrors :class:`QuizResult` (which is deck-scoped) so a set can show real
    progress on its card, and so the daily plan's optional slot has a durable
    per-day completion signal instead of inferring one from ``GameScore``,
    which carries no set reference.
    """

    __tablename__ = 'word_set_quiz_results'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False
    )
    set_id = db.Column(
        db.Integer, db.ForeignKey('word_sets.id', ondelete='CASCADE'), nullable=False
    )

    total_questions = db.Column(db.Integer, nullable=False)
    correct_answers = db.Column(db.Integer, nullable=False)
    score_percentage = db.Column(db.Float, nullable=False)
    time_taken = db.Column(db.Integer, nullable=False)  # seconds

    completed_at = db.Column(
        db.DateTime, default=lambda: datetime.now(timezone.utc), index=True
    )

    user = db.relationship(
        'User',
        backref=db.backref('word_set_quiz_results', lazy='dynamic', cascade='all, delete-orphan'),
    )
    word_set = db.relationship('WordSet')

    __table_args__ = (
        Index('idx_word_set_result_user_set', 'user_id', 'set_id'),
        Index('idx_word_set_result_user_completed', 'user_id', 'completed_at'),
    )

    def __repr__(self):
        return (
            f'<WordSetQuizResult user={self.user_id} set={self.set_id} '
            f'score={self.score_percentage}%>'
        )


class Achievement(db.Model):
    """
    Defines available achievements/badges that users can earn
    """
    __tablename__ = 'achievements'

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(50), unique=True, nullable=False)  # e.g., 'first_quiz', 'perfect_score'
    name = db.Column(db.String(100), nullable=False)  # e.g., 'Первый квиз'
    description = db.Column(db.String(255), nullable=True)
    icon = db.Column(db.String(10), default='🏆')  # Emoji icon
    xp_reward = db.Column(db.Integer, default=0)  # Bonus XP for earning this
    category = db.Column(db.String(50), default='general')  # 'quiz', 'study', 'streak', etc.

    # Relationships
    user_achievements = db.relationship('UserAchievement', back_populates='achievement', cascade='all, delete-orphan')

    def __repr__(self):
        return f'<Achievement {self.code}: {self.name}>'


class UserAchievement(db.Model):
    """
    Tracks which achievements a user has earned
    """
    __tablename__ = 'user_achievements'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    achievement_id = db.Column(db.Integer, db.ForeignKey('achievements.id', ondelete='CASCADE'), nullable=False)
    earned_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), index=True)
    seen_at = db.Column(db.DateTime, nullable=True)

    # Relationships
    user = db.relationship('User', backref=db.backref('achievements', lazy='dynamic', cascade='all, delete-orphan'))
    achievement = db.relationship('Achievement', back_populates='user_achievements')

    __table_args__ = (
        db.UniqueConstraint('user_id', 'achievement_id', name='uix_user_achievement'),
        Index('idx_user_achievement_user', 'user_id'),
        Index('idx_user_achievement_earned', 'earned_at'),
    )

    def __repr__(self):
        return f'<UserAchievement user={self.user_id} achievement={self.achievement_id}>'


class CustomWordList(db.Model):
    """User-created personal vocabulary list."""
    __tablename__ = 'custom_word_lists'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    name = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    user = db.relationship('User', backref=db.backref('custom_word_lists', lazy='dynamic', cascade='all, delete-orphan'))
    entries = db.relationship('CustomWordListEntry', back_populates='word_list', cascade='all, delete-orphan', lazy='dynamic')

    __table_args__ = (
        Index('idx_custom_word_list_user_id', 'user_id'),
    )

    def __repr__(self):
        return f'<CustomWordList {self.id}: user={self.user_id} name={self.name!r}>'


class CustomWordListEntry(db.Model):
    """A word entry in a user's custom vocabulary list."""
    __tablename__ = 'custom_word_list_entries'

    id = db.Column(db.Integer, primary_key=True)
    list_id = db.Column(db.Integer, db.ForeignKey('custom_word_lists.id', ondelete='CASCADE'), nullable=False)
    word = db.Column(db.Text, nullable=False)
    translation = db.Column(db.Text, nullable=False)
    added_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    word_list = db.relationship('CustomWordList', back_populates='entries')

    __table_args__ = (
        db.UniqueConstraint('list_id', 'word', name='uix_custom_list_word'),
        Index('idx_custom_word_list_entry_list_id', 'list_id'),
    )

    def __repr__(self):
        return f'<CustomWordListEntry {self.id}: list={self.list_id} word={self.word!r}>'


class NativeSRSState(db.Model):
    """One resumable server-owned native review run per account."""
    __tablename__ = 'native_srs_state'
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    session_id = db.Column(db.Integer, db.ForeignKey('study_sessions.id', ondelete='CASCADE'), nullable=False)
    study_day = db.Column(db.String(10), nullable=False)
    state = db.Column(db.JSON, nullable=False)
    updated_at = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(UTC))


class NativeLearningRun(db.Model):
    """Server-selected native practice with an atomic repeat receipt."""
    __tablename__ = 'native_learning_runs'
    session_id = db.Column(db.Integer, db.ForeignKey('study_sessions.id', ondelete='CASCADE'), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    request_id = db.Column(db.String(36), nullable=False)
    kind = db.Column(db.String(40), nullable=False)
    payload = db.Column(db.JSON, nullable=False)
    response = db.Column(db.JSON, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(UTC))
    __table_args__ = (db.UniqueConstraint('user_id', 'request_id', name='uq_native_learning_request'),)


class NativeReaderVocabulary(db.Model):
    """Private versioned reader collection and replay receipts per account."""
    __tablename__ = 'native_reader_vocabulary'
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    payload = db.Column(db.JSON, nullable=False)
    version = db.Column(db.Integer, nullable=False, default=0)
    updated_at = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(UTC))
