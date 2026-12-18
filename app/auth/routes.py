import logging
import secrets
from datetime import datetime, timezone

from flask_babel import gettext, ngettext
from flask import (
    Blueprint, Response, current_app, flash, make_response, redirect, render_template, request, session, url_for,
)
from flask_babel import lazy_gettext as _l
from flask_login import current_user, login_required, login_user, logout_user
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app import csrf, limiter
from app.auth.forms import LoginForm, RegistrationForm, RequestResetForm, ResetPasswordForm
from app.auth.models import PasswordResetToken, ReferralLog, User
from app.auth.signup_failures import record_signup_failure
from app.utils.db import db
from app.utils.email_utils import email_sender
from config.settings import Config

logger = logging.getLogger(__name__)

auth = Blueprint('auth', __name__)


def _check_referral_achievements(referrer_id: int) -> None:
    """Check and award referral achievements based on referral count."""
    from app.achievements.services import grant_achievement
    from app.notifications.services import notify_achievement
    from app.study.models import Achievement

    referral_count = User.query.filter_by(referred_by_id=referrer_id).count()

    milestones = [
        (1, 'first_referral', 'Первое приглашение', '👥', 50),
        (5, 'referrals_5', '5 приглашений', '🤝', 200),
        (10, 'referrals_10', '10 приглашений', '🌟', 500),
    ]

    for threshold, code, name, icon, xp_reward in milestones:
        if referral_count < threshold:
            continue

        # Check if achievement exists, create if not
        ach = Achievement.query.filter_by(code=code).first()
        if not ach:
            ach = Achievement(code=code, name=name, icon=icon, xp_reward=xp_reward, category='referral')
            db.session.add(ach)
            db.session.flush()

        _, is_new = grant_achievement(referrer_id, ach.id)
        if not is_new:
            continue

        from app.achievements.xp_service import award_xp as _award_xp_unified
        _award_xp_unified(referrer_id, xp_reward, f'referral_achievement:{code}')

        notify_achievement(referrer_id, name, icon)


def _default_fallback() -> str:
    """Return words.dashboard if user has the module, else landing page."""
    from app.modules.service import ModuleService
    if current_user.is_authenticated and ModuleService.is_module_enabled_for_user(current_user.id, 'words'):
        return 'words.dashboard'
    return 'landing.index'


def get_safe_redirect_url(next_url, fallback=None):
    """
    Get a safe redirect URL, checking for security issues.

    SECURITY: Only allows relative paths (starting with /).
    Rejects absolute URLs, protocol-relative URLs (//evil.com),
    and any URL with a scheme or netloc to prevent open redirect attacks.
    """
    if fallback is None:
        fallback = _default_fallback()

    if not next_url:
        return url_for(fallback)

    from urllib.parse import urlparse

    parsed = urlparse(next_url)

    # SECURITY: Reject any URL with scheme or netloc (absolute URLs)
    if parsed.scheme or parsed.netloc:
        return url_for(fallback)

    # SECURITY: Only allow paths starting with / (reject protocol-relative //evil.com)
    if not next_url.startswith('/'):
        return url_for(fallback)

    # SECURITY: Reject every leading-slash-run, not just two. `urlparse` reads
    # `///evil.com/path` as the local path `/evil.com/path` (empty netloc), but
    # the WHATWG URL parser browsers use skips ANY run of slashes after the
    # scheme and lands on the authority — so the browser resolves it as
    # https://evil.com/path. Checking `parsed.netloc` alone therefore misses it.
    if next_url.startswith('//'):
        return url_for(fallback)

    # SECURITY: Reject backslash tricks (e.g. /\evil.com interpreted as //evil.com)
    if '\\' in next_url:
        return url_for(fallback)

    return next_url


def _auth_entry_context() -> dict[str, str]:
    """Keep the validated destination and existing signup context across forms."""
    values = {key: (request.args.get(key) or request.form.get(key, '')).strip()
              for key in ('next', 'level', 'entry', 'ref')}
    context = {}
    if values['next']:
        context['next'] = get_safe_redirect_url(values['next'], fallback='words.dashboard')
    level = values['level'].upper()
    if level in {'A1', 'A2', 'B1', 'B2', 'C1'}:
        context['level'] = level
    if values['entry'] == 'preview' and level == 'A1':
        context['entry'] = 'preview'
    if values['ref'].isalnum() and len(values['ref']) <= 16:
        context['ref'] = values['ref']
    return context


def _get_reset_salt(user: User) -> str:
    """Per-user salt derived from password hash — token auto-invalidates on password change."""
    import hashlib
    pw_hash = user.password_hash or ''
    return 'password-reset-' + hashlib.sha256(pw_hash.encode()).hexdigest()[:16]


def _hash_token(token: str) -> str:
    """Return SHA256 hex digest of a token string for safe DB storage."""
    import hashlib
    return hashlib.sha256(token.encode()).hexdigest()


def get_reset_token(user_id: int, expiration: int = 3600) -> str:
    """Generate a secure, per-user password reset token and record it for single-use enforcement."""
    user = User.query.get(user_id)
    if not user:
        raise ValueError(f'User {user_id} not found')
    serializer = URLSafeTimedSerializer(Config.SECRET_KEY)
    token = serializer.dumps(user_id, salt=_get_reset_salt(user))

    # Store token hash for single-use enforcement
    token_hash = _hash_token(token)
    record = PasswordResetToken(user_id=user_id, token_hash=token_hash)
    db.session.add(record)
    db.session.commit()

    return token


def verify_reset_token(token: str, expiration: int = 3600):
    """Verify reset token. Returns user_id or None.

    Token is invalidated when password changes (salt includes password hash).
    Also enforces single-use via PasswordResetToken.used_at DB record.
    """
    serializer = URLSafeTimedSerializer(Config.SECRET_KEY)
    # First decode without salt to get user_id, then verify with per-user salt
    try:
        user_id = serializer.loads(token, salt='password-reset-probe', max_age=expiration)
    except (BadSignature, SignatureExpired):
        try:
            s = URLSafeTimedSerializer(Config.SECRET_KEY)
            user_id = s.loads_unsafe(token)[1]
        except Exception:
            logger.exception("Failed to decode password reset token")
            return None

    if not isinstance(user_id, int):
        return None

    user = User.query.get(user_id)
    if not user:
        return None

    try:
        verified_id = serializer.loads(token, salt=_get_reset_salt(user), max_age=expiration)
    except SignatureExpired:
        logger.info("Expired password reset token for user %s", user_id)
        return None
    except BadSignature:
        logger.warning("Invalid password reset token for user %s", user_id)
        return None

    # Single-use check: token must exist in DB and not yet consumed
    token_hash = _hash_token(token)
    record = PasswordResetToken.query.filter_by(token_hash=token_hash).first()
    if record is None or record.used_at is not None:
        logger.warning("Password reset token already used or not found for user %s", user_id)
        return None

    return verified_id


@auth.route('/reset_password', methods=['GET', 'POST'])
@limiter.limit("3 per hour", methods=["POST"])
def reset_request():
    next_url = _auth_entry_context().get('next', '')
    auth_context = {'next': next_url} if next_url else {}
    if current_user.is_authenticated:
        return redirect(next_url or url_for(_default_fallback()))

    form = RequestResetForm()
    if form.validate_on_submit():
        user = User.query.filter_by(email=form.email.data).first()
        if user:
            token = get_reset_token(user.id)
            from app.utils.url_helpers import canonical_external_url
            reset_url = canonical_external_url('auth.reset_password', token=token, **auth_context)

            # Отправляем электронное письмо
            email_sent = email_sender.send_email(
                subject="Сброс пароля",
                to_email=user.email,
                template_name="password_reset",
                context={
                    "username": user.username,
                    "reset_url": reset_url
                }
            )

            if not email_sent:
                logger.warning('Password reset email submission failed user_id=%s', user.id)

        # Keep the public response identical even when SMTP rejects submission.
        flash(gettext('Если этот email зарегистрирован, ищите инструкцию по сбросу пароля в почте. '
              'Если письма нет, проверьте «Спам» или повторите запрос позже.'), 'info')

        return redirect(url_for('auth.login', **auth_context))

    return render_template('auth/reset_request.html', form=form, auth_context=auth_context)


@auth.route('/reset_password/<token>', methods=['GET', 'POST'])
def reset_password(token):
    next_url = _auth_entry_context().get('next', '')
    auth_context = {'next': next_url} if next_url else {}
    if current_user.is_authenticated:
        return redirect(next_url or url_for(_default_fallback()))

    user_id = verify_reset_token(token)
    if user_id is None:
        flash(gettext('Недействительная или истекшая ссылка для сброса пароля'), 'warning')
        return redirect(url_for('auth.reset_request', **auth_context))

    user = User.query.get(user_id)
    if not user:
        flash(gettext('Пользователь не найден'), 'danger')
        return redirect(url_for('auth.reset_request', **auth_context))

    form = ResetPasswordForm()
    form.account = user
    if form.validate_on_submit():
        # Atomically mark token as used to prevent race conditions.
        # The conditional UPDATE ensures only one concurrent request can consume the token.
        token_hash = _hash_token(token)
        rows_updated = PasswordResetToken.query.filter_by(
            token_hash=token_hash, used_at=None
        ).update({'used_at': datetime.now(timezone.utc)})
        if rows_updated == 0:
            flash(gettext('Недействительная или истекшая ссылка для сброса пароля'), 'warning')
            return redirect(url_for('auth.reset_request', **auth_context))

        # Generate a new salt
        user.salt = secrets.token_hex(16)
        user.set_password(form.password.data)

        db.session.commit()
        # Drop stale browser/remember state; password reset never signs in.
        logout_user()
        flash(gettext('Ваш пароль был обновлен! Теперь вы можете войти с новым паролем.'), 'success')
        return redirect(url_for('auth.login', **auth_context))

    return render_template('auth/reset_password.html', form=form, auth_context=auth_context)


@auth.route('/login', methods=['GET', 'POST'])
@limiter.limit("10 per minute", methods=["POST"])
def login():
    auth_context = _auth_entry_context()
    next_url = auth_context.get('next', '')
    if current_user.is_authenticated:
        return redirect(next_url or url_for(_default_fallback()))

    form = LoginForm()
    if form.validate_on_submit():
        login_input = form.username_or_email.data.strip()

        if '@' in login_input:
            user = User.query.filter_by(email=login_input).first()
        else:
            user = User.query.filter_by(username=login_input).first()

        if user and user.check_password(form.password.data):
            if not user.is_active:
                flash(gettext('Ваша учетная запись неактивна. Пожалуйста, обратитесь к администратору.'), 'danger')
                return render_template('auth/login.html', form=form, auth_context=auth_context, next_url=next_url)

            login_user(user, remember=form.remember_me.data)

            user.last_login = datetime.now(timezone.utc)
            db.session.commit()

            next_page = request.args.get('next') or request.form.get('next')

            # Redirect to onboarding if not completed, preserving next param
            if not user.onboarding_completed:
                safe_next = get_safe_redirect_url(next_page) if next_page else None
                if safe_next and safe_next != url_for('words.dashboard'):
                    return redirect(url_for('onboarding.wizard', next=safe_next))
                return redirect(url_for('onboarding.wizard'))

            safe_url = get_safe_redirect_url(next_page)
            return redirect(safe_url)
        else:
            logger.warning(
                'failed login attempt: user=%s ip=%s',
                login_input,
                request.remote_addr,
            )
            flash(_l('Invalid email or password'), 'danger')
            return render_template('auth/login.html', form=form, auth_context=auth_context, next_url=next_url,
                                   credentials_rejected=True), 401

    return render_template('auth/login.html', form=form, auth_context=auth_context, next_url=next_url)


@auth.route('/register', methods=['GET', 'POST'])
@limiter.limit("5 per minute", methods=["POST"])
def register():
    auth_context = _auth_entry_context()
    next_url = auth_context.get('next', '')
    if current_user.is_authenticated:
        return redirect(next_url or url_for(_default_fallback()))

    from app.curriculum.explanation_settings import locale_choices, lock_locale
    from app.utils.i18n import browser_language, language_code

    languages = locale_choices()
    suggested_locale = browser_language()
    selected_locale = request.form.get('explanation_locale') or 'ru'
    if request.method == 'GET':
        available = dict(languages)
        preferred_locale = language_code(session.get('lang') or '')
        if preferred_locale in available:
            selected_locale = preferred_locale
        elif suggested_locale in available:
            selected_locale = suggested_locale
    language_context = dict(explanation_locales=languages, selected_locale=selected_locale,
                            suggested_locale=suggested_locale)

    level_param = request.args.get('level', '').strip().upper()
    if level_param not in {'A1', 'A2', 'B1', 'B2', 'C1'}:
        level_param = ''
    entry_param = 'preview' if request.args.get('entry') == 'preview' and level_param == 'A1' else ''
    if request.method == 'GET' and entry_param:
        from app.landing.analytics import record_registration_open
        record_registration_open()

    # Capture ?ref= parameter and store in cookie so it survives form submission
    ref_code = request.args.get('ref', '').strip()
    if ref_code and len(ref_code) <= 16 and ref_code.isalnum() and request.method == 'GET':
        resp = make_response(render_template(
            'auth/register.html',
            form=RegistrationForm(),
            level_param=level_param,
            entry_param=entry_param,
            ref_param=ref_code,
            auth_context=auth_context, next_url=next_url, **language_context,
        ))
        resp.set_cookie('ref', ref_code, max_age=86400 * 30, httponly=True,
                       samesite='Lax', secure=not current_app.debug)
        return resp

    form = RegistrationForm()

    ref_param = request.args.get('ref', '')

    if form.validate_on_submit():
        try:
            lock_locale(selected_locale)
        except ValueError as error:
            db.session.rollback()
            return render_template('auth/register.html', form=form, level_param=level_param,
                                   entry_param=entry_param, ref_param=ref_param,
                                   auth_context=auth_context, next_url=next_url, locale_error=str(error),
                                   **language_context), 400
        # Pull captured first-touch attribution from session before any commits;
        # consume() clears the session entry so it doesn't leak into a second
        # signup from the same browser.
        from app.middleware.acquisition import consume_acquisition_meta
        acq_meta = {**(consume_acquisition_meta() or {}), 'platform': 'web'}
        if entry_param:
            acq_meta.setdefault('entry_point', 'landing_preview')

        user = User(
            username=form.username.data,
            email=form.email.data,
            active=True,
            explanation_locale=selected_locale,
        )
        user.set_password(form.password.data)
        user.acquisition_meta = acq_meta
        from app.geoip.tracking import stamp_signup_country
        stamp_signup_country(user)

        # Pre-fill onboarding level from param (validated against canonical CEFR codes)
        if selected_locale != 'ru':
            user.onboarding_level = 'A0'
        elif level_param:
            normalized_level = level_param.upper()
            if normalized_level in ('A1', 'A2', 'B1', 'B2', 'C1'):
                user.onboarding_level = normalized_level

        # Handle referral code — validate format before DB lookup
        ref_code = (ref_param or request.form.get('ref', '') or '').strip()
        if ref_code and len(ref_code) <= 16 and ref_code.isalnum():
            referrer = User.query.filter_by(referral_code=ref_code).first()
            if referrer:
                user.referred_by_id = referrer.id

        try:
            db.session.add(user)
            db.session.flush()
            from app.auth.welcome_email import enqueue_welcome_email
            from app.landing.analytics import link_registration
            enqueue_welcome_email(user)
            link_registration(user)
            db.session.commit()

            # Guard: clear self-referral in case IDs collided (shouldn't happen, but safe)
            if user.referred_by_id is not None and user.referred_by_id == user.id:
                user.referred_by_id = None
                db.session.commit()

            # Process referral
            saved_ref = request.cookies.get('ref')
            if saved_ref and len(saved_ref) <= 16 and saved_ref.isalnum():
                try:
                    referrer = User.query.filter_by(referral_code=saved_ref).first()
                    if referrer and referrer.id != user.id:
                        referral_log = ReferralLog(referrer_id=referrer.id, referred_id=user.id)
                        db.session.add(referral_log)
                        db.session.commit()
                except (IntegrityError, SQLAlchemyError):
                    current_app.logger.warning(
                        "Referral processing failed for ref=%s", saved_ref, exc_info=True
                    )
                    db.session.rollback()  # Don't fail registration over referral

            # Grant default modules to the new user
            from app.modules.service import ModuleService
            try:
                ModuleService.grant_default_modules_to_user(user.id)
            except SQLAlchemyError:
                current_app.logger.warning("Module granting failed for user=%s, retrying", user.id, exc_info=True)
                db.session.rollback()
                user = db.session.merge(user)
                try:
                    ModuleService.grant_default_modules_to_user(user.id)
                except SQLAlchemyError:
                    current_app.logger.error("Module granting failed on retry for user=%s", user.id, exc_info=True)
                    db.session.rollback()
                    user = db.session.merge(user)

            # Auto-login after registration
            login_user(user)
            user.last_login = datetime.now(timezone.utc)
            db.session.commit()

            # Fire GA4 signup_completed on the next page render (onboarding wizard).
            # Carries the captured source so funnel analysis works per channel.
            from app.utils.gtag_events import queue_gtag_event
            queue_gtag_event(
                'signup_completed',
                {
                    'method': 'email',
                    'utm_source': (acq_meta or {}).get('utm_source', ''),
                    'utm_medium': (acq_meta or {}).get('utm_medium', ''),
                    'utm_campaign': (acq_meta or {}).get('utm_campaign', ''),
                    'entry_point': 'landing_preview' if entry_param else 'standard',
                    'level': user.onboarding_level or '',
                },
            )

            if selected_locale == 'ru':
                flash(gettext('Добро пожаловать! Ваш аккаунт создан.'), 'success')
            resp = redirect(url_for('onboarding.wizard', next=next_url) if next_url else url_for('onboarding.wizard'))
            resp.delete_cookie('ref')
            return resp
        except IntegrityError as e:
            db.session.rollback()
            constraint = getattr(getattr(e.orig, 'diag', None), 'constraint_name', '') or ''
            if not constraint:
                constraint = {
                    'UNIQUE constraint failed: users.email': 'users_email_key',
                    'UNIQUE constraint failed: users.username': 'users_username_key',
                }.get(str(e.orig))
            if constraint == 'users_email_key':
                record_signup_failure('web', ['email_taken'])
                learner_count = User.query.filter_by(active=True).count()
                flash(gettext('Этот email уже зарегистрирован. Попробуйте войти.'), 'danger')
                return render_template('auth/register.html', form=form,
                                       learner_count=learner_count,
                                       level_param=level_param,
                                       entry_param=entry_param,
                                       ref_param=ref_param, auth_context=auth_context, next_url=next_url, **language_context), 400
            record_signup_failure('web', ['username_taken' if constraint == 'users_username_key' else 'other'])
            logger.error("Registration IntegrityError")
            flash(gettext('Регистрация не удалась. Попробуйте позже.'), 'danger')
        except SQLAlchemyError:
            db.session.rollback()
            record_signup_failure('web', ['other'])
            logger.error("Registration failed")
            flash(gettext('Регистрация не удалась. Попробуйте позже.'), 'danger')
    elif request.method == 'POST':
        record_signup_failure('web', form.signup_failure_codes())

    # Social proof
    learner_count = User.query.filter_by(active=True).count()

    return render_template('auth/register.html', form=form,
                           learner_count=learner_count,
                           level_param=level_param,
                           entry_param=entry_param,
                           ref_param=ref_param, auth_context=auth_context, next_url=next_url, **language_context)


@auth.post('/logout')
@login_required
def logout():
    logout_user()
    flash(gettext('Вы вышли из системы.'), 'info')
    return redirect(url_for('auth.login'))


def _get_profile_stats(user_id: int) -> dict:
    """Gather learning stats for profile page."""
    from app.achievements.models import UserStatistics
    from app.achievements.xp_service import get_level_info
    from app.curriculum.models import LessonProgress
    from app.study.models import UserWord
    from app.telegram.queries import get_current_streak

    # Words learned (any status means user is studying it)
    total_words = UserWord.query.filter_by(user_id=user_id).count()

    # Lessons completed
    lessons_completed = LessonProgress.query.filter_by(
        user_id=user_id, status='completed'
    ).count()

    # Streak record and XP from UserStatistics
    user_stats = UserStatistics.query.filter_by(user_id=user_id).first()
    total_xp = (user_stats.total_xp if user_stats else 0) or 0
    xp_level = get_level_info(total_xp).current_level

    # Streak
    current_streak = get_current_streak(user_id)

    longest_streak = user_stats.longest_streak_days if user_stats else current_streak

    return {
        'total_words': total_words,
        'lessons_completed': lessons_completed,
        'xp_level': xp_level,
        'total_xp': total_xp,
        'current_streak': current_streak,
        'longest_streak': max(longest_streak, current_streak),
    }


def _get_profile_rank(user_id: int) -> dict:
    """Gather rank progression data for profile page."""
    from app.achievements.models import UserStatistics
    from app.achievements.ranks import (
        days_at_current_rank,
        get_rank_history,
        get_user_rank,
    )

    user_stats = UserStatistics.query.filter_by(user_id=user_id).first()
    plans_completed = int(user_stats.plans_completed_total or 0) if user_stats else 0
    info = get_user_rank(plans_completed)
    history = get_rank_history(user_id)
    days = days_at_current_rank(user_id)

    return {
        'info': info,
        'plans_completed': plans_completed,
        'history': history,
        'days_at_rank': days,
    }


# Valid timezone choices for the settings form
TIMEZONE_CHOICES = [
    'Europe/Moscow', 'Europe/London', 'Europe/Berlin', 'Europe/Paris',
    'America/New_York', 'America/Chicago', 'America/Los_Angeles',
    'Asia/Tokyo', 'Asia/Shanghai', 'Asia/Dubai', 'Asia/Kolkata',
    'Australia/Sydney', 'Pacific/Auckland', 'UTC',
]


@auth.route('/profile')
@login_required
def profile():
    """Show account details, placement and rank."""
    from app.achievements.ranks import rank_names

    return render_template(
        'auth/profile.html',
        user=current_user,
        rank=_get_profile_rank(current_user.id),
        rank_labels=rank_names(),
    )


@auth.route('/profile', methods=['POST'])
@login_required
def profile_update():
    """Save profile settings: timezone, daily goal, notification preferences."""
    section = request.form.get('section', '')

    if section == 'settings':
        tz = request.form.get('timezone', '').strip()
        if tz in TIMEZONE_CHOICES:
            current_user.timezone = tz

        goal = request.form.get('daily_goal_minutes', '')
        if goal.isdigit():
            val = int(goal)
            if 5 <= val <= 120:
                current_user.daily_goal_minutes = val

    elif section == 'notifications':
        current_user.notify_email_reminders = 'notify_email_reminders' in request.form
        current_user.notify_in_app_achievements = 'notify_in_app_achievements' in request.form
        current_user.notify_in_app_streaks = 'notify_in_app_streaks' in request.form
        current_user.notify_in_app_weekly = 'notify_in_app_weekly' in request.form

    elif section == 'privacy':
        current_user.profile_is_public = 'profile_is_public' in request.form

    try:
        db.session.commit()
        flash(gettext('Настройки сохранены.'), 'success')
    except SQLAlchemyError:
        logger.exception("Failed to save profile settings for user %s", current_user.id)
        db.session.rollback()
        flash(gettext('Ошибка при сохранении настроек.'), 'danger')

    if section in {'settings', 'notifications'} and request.form.get('return_to') == 'settings':
        return redirect(url_for('study.settings'))
    return redirect(url_for('auth.profile'))


@auth.route('/change-password', methods=['GET', 'POST'])
@login_required
def change_password() -> str | Response:
    """Basic password change"""
    password_errors: dict[str, list[str]] = {}
    if request.method == 'POST':
        current_password = request.form.get('current_password')
        new_password = request.form.get('new_password')
        confirm_password = request.form.get('confirm_password')

        from app.utils.password_validator import validate_password_strength

        is_strong, strength_errors = validate_password_strength(
            new_password or '', current_user.username, current_user.email, localized=True,
        )

        # `or ''` is load-bearing: check_password concatenates the salt, so a
        # POST without the field (JS off, direct request) would raise TypeError
        # and 500 instead of reporting a wrong password.
        if not current_user.check_password(current_password or ''):
            password_errors['current_password'] = [gettext('Текущий пароль неверен.')]
        elif new_password != confirm_password:
            password_errors['confirm_password'] = [gettext('Новые пароли не совпадают.')]
        elif not is_strong:
            password_errors['new_password'] = strength_errors
        else:
            current_user.set_password(new_password)
            try:
                db.session.commit()
                # Keep this verified browser signed in with the new version;
                # clear its old remember cookie and revoke every other cookie.
                user = current_user._get_current_object()
                logout_user()
                login_user(user, remember=False, fresh=True)
                flash(gettext('Пароль изменен успешно.'), 'success')
                return redirect(url_for('auth.profile'))
            except SQLAlchemyError:
                logger.exception("Failed to change password for user %s", current_user.id)
                db.session.rollback()
                flash(gettext('Ошибка при изменении пароля.'), 'danger')

    return render_template('auth/change_password.html', password_errors=password_errors)


@auth.route('/referrals')
@login_required
def referrals():
    """Referral dashboard: shows user's referral code, link, and referred users."""
    from datetime import timedelta

    # Ensure user has a referral code
    current_user.ensure_referral_code()

    # Get referred users
    referred_users = (
        User.query
        .filter_by(referred_by_id=current_user.id)
        .order_by(User.created_at.desc())
        .all()
    )

    referral_link = url_for('auth.register', ref=current_user.referral_code, _external=True)

    # Active referred users: those who logged in within last 30 days
    thirty_days_ago = datetime.now(timezone.utc) - timedelta(days=30)
    active_referred = 0
    for u in referred_users:
        if u.last_login:
            login_dt = u.last_login if u.last_login.tzinfo else u.last_login.replace(tzinfo=timezone.utc)
            if login_dt > thirty_days_ago:
                active_referred += 1

    from app.admin.site_settings import get_referral_bonus_xp
    bonus_xp = get_referral_bonus_xp()

    from app.achievements.models import StreakEvent
    from app.achievements.xp_service import REFERRAL_XP_EVENT_TYPE
    referral_xp_events = (
        db.session.query(StreakEvent.details)
        .filter(
            StreakEvent.user_id == current_user.id,
            StreakEvent.event_type == REFERRAL_XP_EVENT_TYPE,
        )
        .all()
    )
    total_referral_xp = sum(
        int((details or {}).get('xp', 0) or 0) for (details,) in referral_xp_events
    )

    return render_template(
        'auth/referrals.html',
        referral_code=current_user.referral_code,
        referral_link=referral_link,
        referred_users=referred_users,
        referral_count=len(referred_users),
        active_referred=active_referred,
        total_referral_xp=total_referral_xp,
        referral_bonus_xp=bonus_xp,
    )


def _public_page_visible(user: User) -> bool:
    """Скрытый профиль виден только владельцу и админам (для остальных — 404)."""
    if user.profile_is_public:
        return True
    return (
        current_user.is_authenticated
        and (current_user.id == user.id or current_user.is_admin)
    )


@auth.route('/u/<username>', strict_slashes=False)
def public_profile(username: str):
    """Public user achievement showcase — no login required."""
    from flask import abort

    from app.achievements.models import UserStatistics
    from app.achievements.xp_service import get_level_info
    from app.curriculum.models import LessonProgress
    from app.study.models import Achievement, UserAchievement
    from app.telegram.queries import get_current_streak

    user = User.query.filter_by(username=username, active=True).first()
    if not user or not _public_page_visible(user):
        abort(404)

    # XP and level — read canonical UserStatistics.total_xp
    stats = UserStatistics.query.filter_by(user_id=user.id).first()
    total_xp = (stats.total_xp if stats else 0) or 0
    level = get_level_info(total_xp).current_level

    # Streak
    streak = get_current_streak(user.id)

    # Achievements
    achievements = (
        db.session.query(Achievement, UserAchievement.earned_at)
        .join(UserAchievement, UserAchievement.achievement_id == Achievement.id)
        .filter(UserAchievement.user_id == user.id)
        .order_by(UserAchievement.earned_at.desc())
        .all()
    )

    # Lessons completed
    lessons_completed = LessonProgress.query.filter_by(
        user_id=user.id, status='completed'
    ).count()

    meta_description = gettext(
        '%(username)s — уровень %(level)s, стрик: %(streak)s на LLT English. Пройдено уроков: %(lessons)s.',
        username=user.username,
        level=level,
        streak=ngettext('%(num)d день', '%(num)d дней', streak),
        lessons=lessons_completed,
    )

    return render_template(
        'auth/public_profile.html',
        profile_user=user,
        level=level,
        total_xp=total_xp,
        streak=streak,
        achievements=achievements,
        lessons_completed=lessons_completed,
        meta_description=meta_description,
    )


@auth.route('/streak/<username>', strict_slashes=False)
def public_streak(username: str):
    """Public streak page with activity calendar."""
    from flask import abort

    from app.achievements.streak_service import get_streak_calendar
    from app.utils.time_utils import get_user_timezone_name

    user = User.query.filter_by(username=username, active=True).first()
    if not user or not _public_page_visible(user):
        abort(404)

    calendar = get_streak_calendar(user.id, days=90, tz=get_user_timezone_name(user.id))

    meta_description = gettext(
        '%(username)s: стрик — %(streak)s на LLT English! Дней активности всего: %(active)s.',
        username=user.username,
        streak=ngettext('%(num)d день', '%(num)d дней', calendar['current_streak']),
        active=calendar['total_active_days'],
    )

    return render_template(
        'achievements/public_streak.html',
        profile_user=user,
        calendar=calendar,
        meta_description=meta_description,
    )


def _certificate_or_404(username: str, level_code: str):
    """Юзер + данные завершённого уровня; 404 при приватности/незавершённости."""
    from flask import abort

    from app.achievements.certificates import get_completed_level

    user = User.query.filter_by(username=username, active=True).first()
    if not user or not _public_page_visible(user):
        abort(404)
    cert = get_completed_level(user.id, level_code)
    if cert is None:
        abort(404)
    # Premium «certificates» (inert while premium is off): the owner sees the
    # paywall, everyone else the same 404 as for a private profile.
    from app.premium.gates import PremiumRequired, premium_required_for

    if premium_required_for(user, 'certificates'):
        if current_user.is_authenticated and current_user.id == user.id:
            raise PremiumRequired('certificates')
        abort(404)
    return user, cert


@auth.route('/u/<username>/certificate/<level_code>', strict_slashes=False)
def public_certificate(username: str, level_code: str):
    """Публичная страница сертификата уровня — шарящийся артефакт."""
    user, cert = _certificate_or_404(username, level_code)
    return render_template(
        'achievements/certificate_public.html',
        profile_user=user,
        cert=cert,
    )


@auth.route('/u/<username>/certificate/<level_code>.png')
def public_certificate_png(username: str, level_code: str):
    """PNG-сертификат 1200x630 — og:image публичной страницы."""
    from flask import Response

    from app.achievements.certificates import render_certificate_png

    user, cert = _certificate_or_404(username, level_code)
    png = render_certificate_png(
        user.username, cert['code'], cert['name'], cert['completed_at']
    )
    return Response(
        png,
        mimetype='image/png',
        headers={'Cache-Control': 'public, max-age=3600'},
    )


@auth.route('/unsubscribe', methods=['GET', 'POST'])
def unsubscribe():
    """One-click email unsubscribe via token.

    GET and HEAD leave subscriptions unchanged, including mail-client prefetches.
    POST actually performs the opt-out and renders a success page with
    instructions to re-enable.
    """
    token = request.args.get('token') or request.form.get('token')
    if not token:
        return render_template(
            'auth/unsubscribe_error.html',
            message=gettext('Ссылка для отписки повреждена или отсутствует.'),
        ), 400

    user = User.query.filter_by(email_unsubscribe_token=token).first()

    # Idempotent: a user can hit the same link twice (mail client prefetch
    # then human click) without seeing an error. If the token is gone but
    # there's no matching user, surface a friendly already-done state when
    # possible — we just can't show their email.
    if not user:
        return render_template(
            'auth/unsubscribe_done.html',
            email=None,
            already_done=True,
        )

    if request.method != 'POST':
        return render_template(
            'auth/unsubscribe_confirm.html',
            email=user.email,
            token=token,
        )

    user_email = user.email
    user.email_unsubscribe_token = None
    user.email_opted_out = True
    db.session.commit()

    return render_template(
        'auth/unsubscribe_done.html',
        email=user_email,
        already_done=False,
    )



@auth.route('/unsubscribe/one-click', methods=['POST'])
@csrf.exempt
def unsubscribe_one_click():
    """RFC 8058 one-click opt-out posted by the mail client (Gmail, Apple Mail).

    The client sends ``List-Unsubscribe=One-Click`` from its own servers, so no
    CSRF token can exist here. The unguessable per-user token in the URL is the
    credential, the only effect is opting this mailbox out of reminder emails,
    and the answer is the same for an unknown token, so it reveals nothing.
    """
    token = request.args.get('token')
    user = User.query.filter_by(email_unsubscribe_token=token).first() if token else None
    if user is not None:
        user.email_unsubscribe_token = None
        user.email_opted_out = True
        db.session.commit()
    return 'OK', 200, {'Content-Type': 'text/plain; charset=utf-8', 'Cache-Control': 'no-store'}

from app.auth.account_deletion_web import register_account_deletion_web
register_account_deletion_web(auth)
