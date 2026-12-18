"""Native account entry points. No browser session is created by these endpoints."""

import hashlib
import hmac
import re
import secrets
import math
from datetime import timedelta
from flask import Blueprint, Response, current_app, g, jsonify, request
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from email_validator import validate_email, EmailNotValidError
from app import csrf, limiter
from app.api.native_lessons import private_response
from app.auth.models import User
from app.auth.mobile_models import (
    MobileAuthChallenge,
    MobileAuthThrottle,
    MobileAuthMail,
    utcnow,
)
from app.auth.mobile_mail import AUTH_MAIL_LOCALES, cipher, nudge_auth_mail
from app.auth.signup_failures import record_signup_failure
from app.utils.db import db
from app.utils.password_validator import PasswordStrengthValidator

mobile_auth = Blueprint("mobile_auth", __name__)
mobile_auth.after_request(private_response)


class AuthProblem(Exception):
    def __init__(
        self, code, message, status=400, *, retry_after=None, attempts_remaining=None,
        signup_reasons: tuple[str, ...] = (), registration_pairs: list[dict[str, str]] | None = None,
    ):
        self.signup_reasons = signup_reasons
        self.code, self.message, self.status = code, message, status
        self.retry_after = retry_after
        self.attempts_remaining = attempts_remaining
        self.registration_pairs = registration_pairs


@mobile_auth.errorhandler(AuthProblem)
def problem(error):
    db.session.rollback()
    if request.endpoint == 'mobile_auth.register_start':
        g.signup_failure_reasons = error.signup_reasons or ({
            'invalid_email': 'email_invalid',
            'invalid_username': 'username_invalid',
            'username_taken': 'username_taken',
            'account_exists': 'email_taken',
        }.get(error.code, 'other'),)
    payload = dict(success=False, error=error.code, message=error.message)
    if error.retry_after is not None:
        payload["retry_after"] = error.retry_after
    if error.attempts_remaining is not None:
        payload["attempts_remaining"] = error.attempts_remaining
    if error.registration_pairs is not None:
        payload["registration_locale_pairs"] = error.registration_pairs
    response = jsonify(payload)
    response.status_code = error.status
    if error.retry_after is not None:
        response.headers["Retry-After"] = str(error.retry_after)
    return response


@mobile_auth.after_request
def record_register_start_failure(response: Response) -> Response:
    if request.endpoint == 'mobile_auth.register_start' and response.status_code >= 400:
        record_signup_failure('mobile', g.get('signup_failure_reasons', ('other',)))
    return response


def body(keys):
    if request.content_length and request.content_length > 32000:
        raise AuthProblem("invalid_input", "Слишком большой запрос.", 413)
    value = request.get_json(silent=True)
    if not isinstance(value, dict) or set(value) - set(keys):
        raise AuthProblem("invalid_input", "Проверьте заполненные поля.")
    return value


def text(value, limit, minimum=1):
    if (
        not isinstance(value, str)
        or not minimum <= len(value) <= limit
        or "\x00" in value
    ):
        raise AuthProblem("invalid_input", "Проверьте заполненные поля.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise AuthProblem("invalid_input", "Проверьте заполненные поля.") from None
    return value


def email_address(value):
    try:
        value = validate_email(
            text(value, 120).strip(), check_deliverability=False, allow_smtputf8=False
        ).normalized.lower()
    except (EmailNotValidError, AuthProblem):
        raise AuthProblem("invalid_email", "Проверьте адрес электронной почты.") from None
    if len(value) > 120:
        raise AuthProblem("invalid_email", "Адрес почты слишком длинный.")
    return value


def username(value):
    try:
        value = text(value, 64, 3).strip()
    except AuthProblem as exc:
        exc.signup_reasons = ('username_invalid',)
        raise
    if not re.fullmatch(r"[\w.-]{3,64}", value):
        raise AuthProblem(
            "invalid_username",
            "Имя: от 3 до 64 букв, цифр, точек, тире или подчёркиваний.",
        )
    return value


def password(value, name=None, email=None):
    try:
        value = text(value, 128, 8)
    except AuthProblem as exc:
        if isinstance(value, str):
            if len(value) < 8:
                exc.signup_reasons = ('password_too_short',)
            elif len(value) > 128:
                exc.signup_reasons = ('password_too_long',)
        raise
    issues = PasswordStrengthValidator.validation_issues(value, username=name, email=email)
    if issues:
        raise AuthProblem(
            "weak_password", " ".join(message for _, message in issues),
            signup_reasons=tuple(code for code, _ in issues),
        )
    return value


def digest(value):
    return hmac.new(
        str(current_app.config["SECRET_KEY"]).encode(), value.encode(), hashlib.sha256
    ).hexdigest()


def throttle(address=None, channel="email"):
    now = utcnow()
    identifiers = [(channel + ":ip:" + (request.remote_addr or "unknown"), 30, 0)]
    if address:
        identifiers.append((channel + ":email:" + address, 5, 60))
    for raw, limit, cooldown in sorted(identifiers):
        key = digest(raw)
        row = db.session.get(MobileAuthThrottle, key)
        if row is None:
            try:
                with db.session.begin_nested():
                    row = MobileAuthThrottle(
                        key=key, window_at=now, last_at=now - timedelta(days=1), count=0
                    )
                    db.session.add(row)
                    db.session.flush()
            except IntegrityError:
                pass
        row = MobileAuthThrottle.query.filter_by(key=key).with_for_update().one()
        if now - row.window_at >= timedelta(hours=1):
            row.window_at = now
            row.count = 0
        if row.count >= limit or (now - row.last_at).total_seconds() < cooldown:
            wait = (
                3600 - (now - row.window_at).total_seconds()
                if row.count >= limit else cooldown - (now - row.last_at).total_seconds()
            )
            raise AuthProblem(
                "rate_limited", "Подождите немного перед новой попыткой.", 429,
                retry_after=max(1, math.ceil(wait)),
            )
        row.count += 1
        row.last_at = now


def make_challenge(kind, *, email=None, user_id=None, payload=None, minutes=10):
    now = utcnow()
    row = MobileAuthChallenge(
        id=secrets.token_urlsafe(32),
        kind=kind,
        email=email,
        user_id=user_id,
        payload=payload or {},
        created_at=now,
        expires_at=now + timedelta(minutes=minutes),
        attempts=0,
    )
    db.session.add(row)
    return row


def proof(identifier, kind):
    identifier = text(identifier, 64, 20)
    row = MobileAuthChallenge.query.filter_by(id=identifier).with_for_update().first()
    if (
        row is None
        or row.kind != kind
        or row.used_at
        or row.expires_at <= utcnow()
        or row.attempts >= 5
    ):
        raise AuthProblem(
            "challenge_expired", "Код больше не действует. Запросите новый."
        )
    return row


def check_code(row, value):
    value = text(value, 6, 6)
    if not value.isascii() or not value.isdigit():
        raise AuthProblem("invalid_code", "Введите шесть цифр из письма.")
    if not hmac.compare_digest(row.code_hash or "", digest(row.id + "|" + value)):
        row.attempts += 1
        db.session.commit()
        remaining = max(0, 5 - row.attempts)
        raise AuthProblem(
            "invalid_code" if remaining else "code_attempts_exhausted",
            "Код не подошёл. Проверьте письмо и попробуйте ещё раз."
            if remaining else "Попытки закончились. Запросите новый код.",
            attempts_remaining=remaining,
        )


def code_mail(row, deliver=True):
    code = f"{secrets.randbelow(1000000):06d}"
    row.code_hash = digest(row.id + "|" + code)
    if deliver:
        db.session.add(
            MobileAuthMail(
                challenge_id=row.id,
                email=row.email,
                encrypted_code=cipher().encrypt(code.encode()).decode(),
            )
        )


def find_email(address):
    return User.query.filter(func.lower(User.email) == address).first()


def response_for(user, provider=None):
    from app.api.app_usage import note_native_usage
    from app.utils.jwt_auth import create_tokens_for_user

    if not user.active:
        raise AuthProblem(
            "account_inactive", "Аккаунт недоступен. Обратитесь в поддержку.", 403
        )
    user.last_login = utcnow()
    tokens = create_tokens_for_user(user)
    note_native_usage(user.id, getattr(user, 'timezone', None), success_only=True)
    from app.premium.service import premium_payload

    return {
        "success": True,
        "status": "authenticated",
        **tokens,
        "user": {
            "id": user.id,
            "username": user.username,
            "is_admin": bool(user.is_admin),
            "premium": premium_payload(user),
        },
        "auth_provider": provider or "password",
    }


def _registration_platform(user_agent: str) -> str:
    from app.api.app_usage import parse_native_client

    client = parse_native_client(user_agent)
    return client.platform if client else 'native'


_STANDARD_REGISTRATION_LEVELS = ("A1", "A2", "B1", "B2", "C1")


def _starter_registration_available() -> bool:
    from app.curriculum.models import CEFRLevel, Lessons, Module

    first = (
        Lessons.query.join(Module).join(CEFRLevel)
        .filter(CEFRLevel.code == "A0", Module.curriculum_version == 2,
                Module.number == 1, Module.is_published)
        .order_by(Lessons.number, Lessons.id).first()
    )
    return first is not None and first.type in {"vocabulary", "card", "flashcards"} and bool(first.content)


def registration_level(value: object) -> str:
    if isinstance(value, str) and (
        value in _STANDARD_REGISTRATION_LEVELS
        or (value == "A0" and _starter_registration_available())
    ):
        return value
    raise AuthProblem("invalid_level", "Выберите уровень английского.")


def auth_ui_locale(data: dict) -> str:
    if 'ui_locale' not in data:
        return 'ru'
    value = data['ui_locale']
    if not isinstance(value, str) or value not in AUTH_MAIL_LOCALES:
        raise AuthProblem('invalid_ui_locale', 'Choose an available interface language.')
    return value


def registration_presentation(data: dict) -> tuple[str, str | None]:
    from app.curriculum.explanation_settings import registration_locale_pairs

    if 'explanation_locale' not in data:
        return registration_level(data.get('level', 'A1')), None
    locale = data['explanation_locale']
    level = data.get('level')
    if not isinstance(locale, str) or locale not in AUTH_MAIL_LOCALES:
        raise AuthProblem('invalid_explanation_locale', 'Choose an available course language.')
    if not isinstance(level, str):
        raise AuthProblem('invalid_level', 'Choose an English level.')
    pairs = registration_locale_pairs(locked=True)
    if {'explanation_locale': locale, 'level': level} not in pairs:
        raise AuthProblem(
            'registration_locale_unavailable', 'This course language and level are no longer available.', 409,
            registration_pairs=pairs,
        )
    return level, locale


def create_user(name, address, encoded_password, level="A1", *, explanation_locale: str | None = None):
    from app.modules.models import UserModule
    from app.modules.service import ModuleService
    from app.auth.welcome_email import enqueue_welcome_email

    level = registration_level(level)
    if User.query.filter(func.lower(User.username) == name.lower()).first():
        raise AuthProblem("username_taken", "Это имя уже занято. Выберите другое.", 409)
    if address and find_email(address):
        raise AuthProblem(
            "account_exists",
            "Этот адрес уже зарегистрирован. Войдите в аккаунт или восстановите пароль.",
            409,
        )
    user = User(
        username=name,
        email=address,
        active=True,
        onboarding_completed=True,
        onboarding_level=level,
        explanation_locale=explanation_locale or "ru",
        strict_course_locale=explanation_locale is not None,
        onboarding_focus="all",
        daily_goal_minutes=15,
    )
    user.password_hash = encoded_password["password_hash"]
    user.salt = encoded_password["salt"]
    platform = _registration_platform(request.headers.get("User-Agent", ""))
    user.acquisition_meta = {
        "entry_point": platform,
        "platform": platform,
        "terms_accepted_at": utcnow().isoformat(),
        "method": encoded_password.get("method", "email"),
    }
    from app.geoip.tracking import stamp_signup_country
    stamp_signup_country(user)
    db.session.add(user)
    db.session.flush()
    for module in ModuleService.get_default_modules():
        db.session.add(
            UserModule(
                user_id=user.id,
                module_id=module.id,
                is_enabled=True,
                granted_by_admin=False,
            )
        )
    if address:
        enqueue_welcome_email(user)
    return user


@mobile_auth.get("/config")
def config():
    from app.curriculum.explanation_settings import registration_locale_pairs

    return jsonify(
        success=True,
        email_registration=True,
        registration_locale_pairs=registration_locale_pairs(),
        ui_locales=[{"code": code, "name": name} for code, name in AUTH_MAIL_LOCALES.items()],
        registration_levels=(["A0"] if _starter_registration_available() else []) + list(_STANDARD_REGISTRATION_LEVELS),
        apple=bool(
            current_app.config.get("MOBILE_APPLE_ENABLED")
            and current_app.config.get("MOBILE_APPLE_PRIVATE_KEY")
            and current_app.config.get("MOBILE_APPLE_TEAM_ID")
            and current_app.config.get("MOBILE_APPLE_KEY_ID")
        ),
        google=bool(
            current_app.config.get("MOBILE_GOOGLE_CLIENT_ID")
            and current_app.config.get("MOBILE_GOOGLE_CLIENT_SECRET")
        ),
    )


@mobile_auth.post("/register/start")
@csrf.exempt
@limiter.limit("20 per hour")
def register_start():
    data = body(["email", "username", "password", "terms_accepted", "level", "explanation_locale", "ui_locale"])
    address = email_address(data.get("email"))
    name = username(data.get("username"))
    raw = password(data.get("password"), name, address)
    if data.get("terms_accepted") is not True:
        raise AuthProblem(
            "consent_required",
            "Чтобы создать аккаунт, прими политику конфиденциальности.",
        )
    ui_locale = auth_ui_locale(data)
    level, explanation_locale = registration_presentation(data)
    throttle(address)
    if find_email(address):
        raise AuthProblem(
            "account_exists",
            "Этот адрес уже зарегистрирован. Войдите в аккаунт или восстановите пароль.",
            409,
        )
    if User.query.filter(func.lower(User.username) == name.lower()).first():
        raise AuthProblem("username_taken", "Это имя уже занято. Выберите другое.", 409)
    temporary = User(username=name, email=address)
    temporary.set_password(raw)
    row = make_challenge(
        "register",
        email=address,
        payload={
            "username": name,
            "password_hash": temporary.password_hash,
            "salt": temporary.salt,
            "level": level,
            "ui_locale": ui_locale,
            **({"explanation_locale": explanation_locale} if explanation_locale is not None else {}),
        },
    )
    code_mail(row)
    db.session.commit()
    nudge_auth_mail()
    return jsonify(success=True, challenge_id=row.id, expires_in=600, resend_after=60)


@mobile_auth.post("/register/verify")
@csrf.exempt
@limiter.limit("30 per minute")
def register_verify():
    data = body(["challenge_id", "code"])
    row = proof(data.get("challenge_id"), "register")
    check_code(row, data.get("code"))
    level, explanation_locale = registration_presentation(row.payload)
    try:
        user = create_user(
            row.payload["username"],
            row.email,
            row.payload,
            level, explanation_locale=explanation_locale,
        )
        row.used_at = utcnow()
        row.payload = {}
        reply = response_for(user)
        db.session.commit()
        return jsonify(reply)
    except IntegrityError:
        db.session.rollback()
        raise AuthProblem(
            "account_exists", "Имя или почта уже используются. Попробуйте войти.", 409
        ) from None


@mobile_auth.post("/password/start")
@csrf.exempt
@limiter.limit("20 per hour")
def password_start():
    data = body(["email", "ui_locale"])
    ui_locale = auth_ui_locale(data)
    address = email_address(data.get("email"))
    throttle(address)
    user = find_email(address)
    row = make_challenge(
        "reset",
        email=address,
        user_id=user.id if user and user.active else None,
        payload={"ui_locale": ui_locale,
                 **({"auth_version": user.auth_version()} if user and user.active else {})},
    )
    code_mail(row, deliver=bool(user and user.active))
    db.session.commit()
    nudge_auth_mail()
    return jsonify(success=True, challenge_id=row.id, expires_in=600, resend_after=60)


@mobile_auth.post("/password/verify")
@csrf.exempt
@limiter.limit("30 per minute")
def password_verify():
    data = body(["challenge_id", "code", "password"])
    raw = password(data.get("password"))
    row = proof(data.get("challenge_id"), "reset")
    check_code(row, data.get("code"))
    user = db.session.get(User, row.user_id) if row.user_id else None
    if (
        user is None
        or not user.active
        or not user.has_auth_version(row.payload.get("auth_version"))
    ):
        raise AuthProblem(
            "invalid_code", "Код не подошёл или больше не действует. Запросите новый."
        )
    password(raw, user.username, user.email)
    user.set_password(raw)
    row.used_at = utcnow()
    row.payload = {}
    # Password reset invalidates every earlier reset proof and auth_version rejects existing JWTs/cookies.
    MobileAuthChallenge.query.filter_by(
        user_id=user.id, kind="reset", used_at=None
    ).update({"used_at": utcnow()}, synchronize_session=False)
    db.session.commit()
    return jsonify(success=True, status="password_changed")


@mobile_auth.post("/code/resend")
@csrf.exempt
@limiter.limit("20 per hour")
def resend_code():
    data = body(["challenge_id"])
    identifier = text(data.get("challenge_id"), 64, 20)
    row = MobileAuthChallenge.query.filter_by(id=identifier).with_for_update().first()
    if (
        row is None
        or row.kind not in ["register", "reset"]
        or row.used_at
        or row.created_at < utcnow() - timedelta(hours=1)
    ):
        raise AuthProblem(
            "challenge_expired",
            "Откройте регистрацию или восстановление и запросите новый код.",
        )
    throttle(row.email)
    row.used_at = utcnow()
    replacement = make_challenge(
        row.kind, email=row.email, user_id=row.user_id, payload=dict(row.payload)
    )
    code_mail(replacement, deliver=row.kind == "register" or row.user_id is not None)
    row.payload = {}
    db.session.commit()
    nudge_auth_mail()
    return jsonify(
        success=True, challenge_id=replacement.id, expires_in=600, resend_after=60
    )
