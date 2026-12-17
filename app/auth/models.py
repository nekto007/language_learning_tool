import hashlib
import hmac
import re
import secrets
import uuid
from datetime import datetime, timezone

from flask import current_app
from flask_login import UserMixin
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    desc,
    false,
)
from sqlalchemy.orm import relationship, validates
from werkzeug.security import check_password_hash, generate_password_hash

from app.utils.db import db
from app.utils.types import JSONBCompat


def _generate_referral_code() -> str:
    """Generate a short unique referral code."""
    return uuid.uuid4().hex[:8]


class User(db.Model, UserMixin):
    __tablename__ = 'users'

    CURRICULUM_ASSIGNMENT_REASON_SIGNUP = 'signup'
    CURRICULUM_ASSIGNMENT_REASON_ZERO_LESSONS_BATCH = 'zero_lessons_batch'
    CURRICULUM_ASSIGNMENT_REASON_ADMIN = 'admin'
    CURRICULUM_ASSIGNMENT_REASON_INACTIVE_V1 = 'inactive_v1'  # D42: long-idle v1 learner restarted on v2

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String(64), unique=True, nullable=False)
    email = Column(String(120), unique=True)
    password_hash = Column(Text, nullable=False)
    salt = Column(Text, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    last_login = Column(DateTime)
    active = Column(Boolean, default=True)
    is_admin = Column(Boolean, default=False)
    is_moderator = Column(Boolean, nullable=False, default=False, server_default=false())
    onboarding_completed = Column(Boolean, default=False, nullable=False, server_default='false')
    onboarding_level = Column(String(4), nullable=True)  # CEFR level chosen during onboarding (A1-C1)
    placement_pending_level = Column(String(4), nullable=True)
    placement_pending_on = Column(Date, nullable=True)
    onboarding_focus = Column(String(100), nullable=True)  # Study focus chosen during onboarding

    # 1 = v1 learner finishing the legacy course, 2 = v2 learner (D40/D41).
    curriculum_version = Column(SmallInteger, nullable=False, default=2, server_default='2')
    curriculum_assigned_at = Column(DateTime(timezone=False), nullable=True)  # Naive UTC
    curriculum_assignment_reason = Column(String(32), nullable=True)
    course_entry_module_id = Column(
        Integer, ForeignKey('modules.id', name='fk_users_course_entry_module_id', ondelete='SET NULL'),
        nullable=True,
    )
    course_entry_is_pin = Column(Boolean, nullable=False, default=False, server_default=false())

    # Referral system
    referral_code = Column(String(16), unique=True, nullable=True, default=_generate_referral_code)
    referred_by_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    
    # Default deck for adding words to study (null = "только в изучение")
    default_study_deck_id = Column(Integer, ForeignKey('quiz_decks.id', ondelete='SET NULL'), nullable=True)

    # Web reader appearance, with its own optimistic-lock revision.
    reader_preferences = Column(JSONBCompat, nullable=True)

    # Email unsubscribe
    email_unsubscribe_token = Column(String(64), nullable=True, unique=True)
    email_opted_out = Column(Boolean, default=False, nullable=False)

    # Profile settings
    timezone = Column(String(50), nullable=True, default='Europe/Moscow')
    # ISO country code only (never an IP address); see app/geoip.
    signup_country = Column(String(2), nullable=True)
    last_seen_country = Column(String(2), nullable=True)
    last_seen_country_at = Column(Date, nullable=True)
    explanation_locale = Column(String(24), nullable=False, default='ru', server_default='ru')
    strict_course_locale = Column(Boolean, nullable=False, default=False, server_default=false())
    english_explanations_accepted = Column(Boolean, nullable=True)

    @validates('explanation_locale')
    def _validate_explanation_locale(self, _key, value):
        if value != 'ru':
            from app.curriculum.localizations import LOCALE_PATTERN
            from app.curriculum.models import ExplanationLocale

            if not isinstance(value, str) or not LOCALE_PATTERN.fullmatch(value):
                raise ValueError(f'Некорректный код языка объяснений: {value!r}')
            locale = (ExplanationLocale.query.filter_by(code=value)
                      .populate_existing().with_for_update().one_or_none())
            if locale is None or not locale.enabled:
                raise ValueError(f'Язык объяснений недоступен: {value!r}')
        return value

    daily_goal_minutes = Column(Integer, nullable=True, default=15)
    listening_goal_minutes = Column(Integer, nullable=True, default=10)

    # Notification preferences
    notify_email_reminders = Column(Boolean, default=True, nullable=False, server_default='true')
    notify_in_app_achievements = Column(Boolean, default=True, nullable=False, server_default='true')
    notify_in_app_streaks = Column(Boolean, default=True, nullable=False, server_default='true')
    notify_in_app_weekly = Column(Boolean, default=True, nullable=False, server_default='true')

    # Privacy: публичные страницы /u/<username> и /streak/<username>
    profile_is_public = Column(Boolean, default=True, nullable=False, server_default='true')

    # Age gating: used to determine adult status for rival strip (Phase 3).
    # Null = unknown age (treated as adult for backward compatibility).
    birth_year = Column(Integer, nullable=True)

    # Phase 3: permanently dismiss the rival strip per user.
    rival_strip_dismissed = Column(Boolean, default=False, nullable=False, server_default='false')

    # Plan pause / vacation mode: when set and >= today, plan returns paused mode.
    plan_paused_until = Column(Date, nullable=True)

    # Plan difficulty: controls how many baseline slots are built each day.
    # 'light' = 2 slots (curriculum + SRS); 'normal' = standard 3-4; 'intensive' = standard + 2 extra always shown.
    plan_difficulty = Column(String(20), nullable=False, default='normal', server_default='normal')

    # Learning goals displayed as context in plan header.
    daily_word_goal = Column(Integer, nullable=False, default=10, server_default='10')
    weekly_lesson_goal = Column(Integer, nullable=False, default=5, server_default='5')

    # Streak shield: use-once protection against a single missed day.
    # Earned at each 7-day streak milestone (7, 14, 21, …). Max 1 active at a time.
    streak_shield_active = Column(Boolean, default=False, nullable=False, server_default='false')

    # Acquisition attribution: first-touch UTM + referrer captured at registration.
    # Shape: {utm_source, utm_medium, utm_campaign, utm_content, utm_term,
    #         referrer, landing_path, captured_at_iso}
    acquisition_meta = Column(JSONBCompat, nullable=True)
    listening_playback_rate = Column(Integer, nullable=False, default=100, server_default='100')

    referred_by = relationship('User', remote_side='User.id', foreign_keys=[referred_by_id])

    __table_args__ = (
        CheckConstraint('curriculum_version IN (1, 2)', name='ck_users_curriculum_version'),
        CheckConstraint(
            "curriculum_assignment_reason IS NULL "
            "OR curriculum_assignment_reason IN ('signup', 'zero_lessons_batch', 'admin', 'inactive_v1')",
            name='ck_users_curriculum_assignment_reason',
        ),
        Index('idx_user_username', 'username'),
        Index('idx_user_email', 'email'),
    )

    def ensure_referral_code(self) -> str:
        """Generate a referral code if not set, and return it."""
        if not self.referral_code:
            self.referral_code = secrets.token_urlsafe(8)[:12]
            db.session.commit()
        return self.referral_code

    def set_password(self, password):
        self.salt = secrets.token_hex(16)
        self.password_hash = generate_password_hash(password + self.salt)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password + self.salt)

    def get_word_status(self, word_id):
        """
        Получает статус слова для пользователя.
        Возвращает целое число для API совместимости:
        0 = новое, 1 = изучаемое, 2 = на повторении, 3 = изучено
        """
        from app.study.models import UserWord
        from app.utils.db import string_to_status

        user_word = UserWord.query.filter_by(
            user_id=self.id,
            word_id=word_id
        ).first()

        if user_word:
            return string_to_status(user_word.status)
        return 0

    def set_word_status(self, word_id, status):
        """
        Добавляет или удаляет слово из изучения.

        status:
            0 = удалить из изучения (удаляет UserWord и направления)
            1 = добавить к изучению (статус 'new')
            2 = на повторении ('review')
            3 = уже знаю ('review' с высоким интервалом 180+ дней)
        """
        from app.srs.constants import DEFAULT_EASE_FACTOR
        from app.study.models import UserCardDirection, UserWord
        from app.utils.db import db
        from app.utils.time_utils import day_to_naive_utc

        # Числовой статус задаёт НАМЕРЕНИЕ (добавить / повторять / уже знаю),
        # а сам UserWord.status выводится из состояний карточек ниже. Раньше
        # здесь писалось строковое значение, которое recalculate_status тут же
        # затирал, — и API отвечал статусом, которого в базе не было.
        user_word = UserWord.query.filter_by(user_id=self.id, word_id=word_id).first()

        # Если статус 0 и запись существует, удаляем её
        if status == 0 and user_word:
            # Удаляем связанные направления
            UserCardDirection.query.filter_by(user_word_id=user_word.id).delete()
            # Удаляем запись UserWord
            db.session.delete(user_word)
            db.session.commit()
            return None

        # Определяем, нужно ли ставить высокий интервал (для "Уже знаю")
        is_already_known = (status == 3)
        # Day-anchored naive-UTC, как у всех SRS-путей (см. apply_review_schedule):
        # next_review считается от локальной полуночи юзера, а не от wall-clock.
        known_next_review = (
            day_to_naive_utc(self.id, db, days_ahead=UserWord.MASTERED_THRESHOLD_DAYS)
            if is_already_known else None
        )

        # Создаём новую запись, если её нет
        if not user_word and status > 0:
            user_word = UserWord(user_id=self.id, word_id=word_id)
            db.session.add(user_word)
            db.session.flush()  # Чтобы получить ID

            from app.study.deck_utils import ensure_word_in_default_deck
            ensure_word_in_default_deck(self.id, word_id, user_word.id)

            # Создаём направления для слова
            for direction_str in ['eng-rus', 'rus-eng']:
                direction = UserCardDirection(
                    user_word_id=user_word.id,
                    direction=direction_str
                )
                # Для "Уже знаю" - ставим высокий интервал и статус review.
                # first_reviewed/last_reviewed НЕ ставим: это не реальный
                # грейд, а массовая разметка известных слов мгновенно
                # съедала бы дневной бюджет новых карточек
                # (count_new_cards_today ключуется по first_reviewed).
                if is_already_known:
                    direction.state = 'review'
                    direction.interval = UserWord.MASTERED_THRESHOLD_DAYS  # 180 дней
                    direction.ease_factor = DEFAULT_EASE_FACTOR
                    direction.repetitions = 10  # Имитируем много успешных повторов
                    direction.next_review = known_next_review
                db.session.add(direction)
        elif user_word and status > 0:
            # Для "Уже знаю" - обновляем интервалы на карточках.
            # first_reviewed/last_reviewed не трогаем (см. комментарий выше).
            if is_already_known:
                directions = UserCardDirection.query.filter_by(user_word_id=user_word.id).all()
                for direction in directions:
                    direction.state = 'review'
                    direction.interval = UserWord.MASTERED_THRESHOLD_DAYS
                    direction.ease_factor = max(direction.ease_factor, DEFAULT_EASE_FACTOR)
                    direction.repetitions = max(direction.repetitions, 10)
                    direction.next_review = known_next_review

        # Пересчитываем статус UserWord на основе состояний карточек
        if user_word:
            db.session.flush()  # Flush card state changes so recalculate_status() sees them
            user_word.recalculate_status()

        db.session.commit()
        return user_word

    def get_recent_reading_progress(self, limit=3):
        """Get recent chapter reading progress"""
        from app.books.models import UserChapterProgress
        return UserChapterProgress.query.filter_by(
            user_id=self.id
        ).order_by(desc(UserChapterProgress.updated_at)).limit(limit).all()

    def get_last_read_book(self):
        """Get last read book from chapter progress"""
        from sqlalchemy.orm import joinedload

        from app.books.models import Book, Chapter, UserChapterProgress
        latest_progress = UserChapterProgress.query.filter_by(
            user_id=self.id
        ).join(Chapter).join(Book).options(
            joinedload(UserChapterProgress.chapter).joinedload(Chapter.book)
        ).order_by(
            desc(UserChapterProgress.updated_at)
        ).first()
        return latest_progress.chapter.book if latest_progress else None

    def get_reading_progress_count(self):
        """Get count of books with reading progress"""
        from app.books.models import Book, Chapter, UserChapterProgress
        return db.session.query(Book.id).join(Chapter).join(
            UserChapterProgress
        ).filter(UserChapterProgress.user_id == self.id).distinct().count()

    @property
    def is_active(self):
        return self.active

    @property
    def can_edit_content(self) -> bool:
        return bool(self.active and (self.is_admin or self.is_moderator))

    def get_id(self):
        """Bind session and remember cookies to the current password state."""
        return f'{self.id}:{self.auth_version()}'

    def auth_version(self) -> str:
        """Opaque credential version; never expose a password hash in a token.

        Every set_password() creates a fresh salted hash, so old credentials
        stop matching after either a password change or an email reset.
        """
        if self.id is None or not self.password_hash or not self.salt:
            raise ValueError('Authentication requires a persisted user with a password')
        secret = current_app.config.get('SECRET_KEY')
        if not secret:
            raise RuntimeError('SECRET_KEY is required for authentication')
        key = secret.encode('utf-8') if isinstance(secret, str) else secret
        state = f'llt-auth-v1\0{self.id}\0{self.password_hash}\0{self.salt}'.encode('utf-8')
        return hmac.new(key, state, hashlib.sha256).hexdigest()

    def has_auth_version(self, value) -> bool:
        if not isinstance(value, str) or re.fullmatch(r'[0-9a-f]{64}', value) is None:
            return False
        return hmac.compare_digest(self.auth_version(), value)

    @classmethod
    def from_session_id(cls, value):
        """Reject legacy IDs and stale signed cookies before publishing a user."""
        if not isinstance(value, str) or re.fullmatch(r'[1-9][0-9]{0,9}:[0-9a-f]{64}', value) is None:
            return None
        raw_id, version = value.split(':', 1)
        user_id = int(raw_id)
        if user_id > 2147483647:  # PostgreSQL users.id is an INTEGER.
            return None
        user = db.session.get(cls, user_id)
        if user is None or not user.active or not user.has_auth_version(version):
            return None
        return user
    
    def __repr__(self):
        return f'<User {self.username}>'


class PasswordResetToken(db.Model):
    """Tracks password reset tokens to enforce single-use."""
    __tablename__ = 'password_reset_tokens'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    token_hash = Column(String(64), nullable=False, unique=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    used_at = Column(DateTime, nullable=True)

    user = relationship('User', foreign_keys=[user_id])

    __table_args__ = (
        Index('idx_prt_token_hash', 'token_hash'),
        Index('idx_prt_user_id', 'user_id'),
    )

    def __repr__(self):
        return f'<PasswordResetToken user_id={self.user_id} used={self.used_at is not None}>'


class ReferralLog(db.Model):
    __tablename__ = 'referral_logs'

    id = Column(Integer, primary_key=True, autoincrement=True)
    referrer_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    referred_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, unique=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    referrer = relationship('User', foreign_keys=[referrer_id], backref='referrals_made')
    referred = relationship('User', foreign_keys=[referred_id], backref='referral_log_entry')

    __table_args__ = (
        Index('idx_referral_referrer', 'referrer_id'),
    )

    def __repr__(self):
        return f'<ReferralLog referrer={self.referrer_id} referred={self.referred_id}>'
