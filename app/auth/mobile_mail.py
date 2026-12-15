"""Durable transactional auth mail, nudged after requests and retried by scheduler."""

import base64
import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from cryptography.fernet import Fernet
from flask import current_app
from sqlalchemy import and_, or_
from app.auth.mobile_models import MobileAuthChallenge, MobileAuthMail, utcnow
from app.utils.db import db
from app.utils.email_utils import auth_email_sender as email_sender

AUTH_MAIL_LOCALES = {
    'ru': 'Русский', 'en': 'English', 'fr-FR': 'Français', 'es-ES': 'Español (España)',
    'es-419': 'Español (Latinoamérica)', 'pt-BR': 'Português (Brasil)', 'pt-PT': 'Português (Portugal)',
}


@dataclass(frozen=True)
class AuthMailCopy:
    subject: str
    registration: str
    password: str
    deletion: str
    expiry: str
    unsolicited: str


_AUTH_MAIL_COPY = {
    'ru': AuthMailCopy(
        'Код для LLT English',
        'Код для подтверждения почты:', 'Код для смены пароля:', 'Код для подтверждения заявки на удаление аккаунта:',
        'Действует 10 минут. Не сообщайте этот код другим людям.',
        'Если вы не запрашивали код, просто проигнорируйте письмо.',
    ),
    'en': AuthMailCopy(
        'Your LLT English code',
        'Your email verification code:', 'Your password reset code:', 'Your code to confirm your account deletion request:',
        'This code expires in 10 minutes. Do not share it with anyone.',
        'If you did not request this code, you can ignore this email.',
    ),
    'fr-FR': AuthMailCopy(
        'Votre code LLT English',
        'Votre code de vérification de l’adresse e-mail :', 'Votre code de réinitialisation du mot de passe :',
        'Votre code de confirmation de la demande de suppression de compte :',
        'Ce code expire dans 10 minutes. Ne le communiquez à personne.',
        'Si vous n’avez pas demandé ce code, vous pouvez ignorer cet e-mail.',
    ),
    'es-ES': AuthMailCopy(
        'Tu código de LLT English',
        'Código para verificar tu correo electrónico:', 'Código para restablecer tu contraseña:',
        'Código para confirmar tu solicitud de eliminación de cuenta:',
        'El código caduca en 10 minutos. No lo compartas con nadie.',
        'Si no has solicitado este código, puedes ignorar este correo.',
    ),
    'es-419': AuthMailCopy(
        'Tu código de LLT English',
        'Código para verificar tu correo electrónico:', 'Código para restablecer tu contraseña:',
        'Código para confirmar tu solicitud de eliminación de cuenta:',
        'El código vence en 10 minutos. No lo compartas con nadie.',
        'Si no solicitaste este código, puedes ignorar este correo.',
    ),
    'pt-BR': AuthMailCopy(
        'Seu código do LLT English',
        'Código para verificar seu e-mail:', 'Código para redefinir sua senha:',
        'Código para confirmar sua solicitação de exclusão da conta:',
        'O código expira em 10 minutos. Não o compartilhe com ninguém.',
        'Se você não solicitou este código, pode ignorar este e-mail.',
    ),
    'pt-PT': AuthMailCopy(
        'O seu código do LLT English',
        'Código para verificar o seu e-mail:', 'Código para redefinir a sua palavra-passe:',
        'Código para confirmar o seu pedido de eliminação da conta:',
        'O código expira em 10 minutos. Não o partilhe com ninguém.',
        'Se não pediu este código, pode ignorar este e-mail.',
    ),
}


def auth_mail_presentation(locale: str, kind: str) -> tuple[str, dict[str, str]]:
    if not isinstance(locale, str) or locale not in _AUTH_MAIL_COPY:
        locale = 'ru'
    copy = _AUTH_MAIL_COPY[locale]
    intro = {'reset': copy.password, 'account_deletion': copy.deletion}.get(kind, copy.registration)
    return copy.subject, dict(
        mail_locale=locale, code_intro=intro, code_expiry=copy.expiry,
        code_unsolicited=copy.unsolicited, email_title=copy.subject,
    )


_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="llt-auth-mail")
_running = threading.Lock()


def cipher():
    secret = current_app.config["SECRET_KEY"]
    key = hashlib.sha256(("llt-mobile-auth-v1|" + str(secret)).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


MAX_MAIL_ATTEMPTS = 5


def cleanup_auth_mail():
    """Bounded housekeeping; kept off the request-triggered OTP path."""
    now = utcnow()
    stale = [
        r.id
        for r in MobileAuthChallenge.query.filter(
            MobileAuthChallenge.expires_at < now - timedelta(days=1)
        )
        .limit(200)
        .all()
    ]
    if stale:
        MobileAuthMail.query.filter(MobileAuthMail.challenge_id.in_(stale)).delete(
            synchronize_session=False
        )
        MobileAuthChallenge.query.filter(MobileAuthChallenge.id.in_(stale)).delete(
            synchronize_session=False
        )
    from app.auth.mobile_models import MobileAuthThrottle

    old_keys = [
        r.key
        for r in MobileAuthThrottle.query.filter(
            MobileAuthThrottle.last_at < now - timedelta(days=2)
        )
        .limit(500)
        .all()
    ]
    if old_keys:
        MobileAuthThrottle.query.filter(MobileAuthThrottle.key.in_(old_keys)).delete(
            synchronize_session=False
        )
    db.session.commit()


def process_auth_mail(batch_size=20, *, maintenance=True):
    """Claim with SKIP LOCKED; release DB locks before bounded SMTP I/O."""
    sent = 0
    for _ in range(min(100, max(0, batch_size))):
        now = utcnow()
        row = (
            MobileAuthMail.query.filter(
                or_(
                    and_(
                        MobileAuthMail.status == "pending",
                        MobileAuthMail.available_at <= now,
                    ),
                    and_(
                        MobileAuthMail.status == "sending",
                        MobileAuthMail.locked_at <= now - timedelta(seconds=60),
                    ),
                )
            )
            .order_by(MobileAuthMail.available_at, MobileAuthMail.id)
            .with_for_update(skip_locked=True)
            .first()
        )
        if row is None:
            db.session.commit()
            break
        proof = db.session.get(MobileAuthChallenge, row.challenge_id)
        if (
            proof is None
            or proof.used_at
            or proof.expires_at <= now
        ):
            row.status = "expired"
            row.encrypted_code = None
            db.session.commit()
            continue
        if row.attempts >= MAX_MAIL_ATTEMPTS:
            row.status = "failed"
            row.encrypted_code = None
            db.session.commit()
            continue
        row.status = "sending"
        if not row.message_id:
            row.message_id = email_sender.message_id()
        row.locked_at = now
        row.attempts += 1
        identifier, attempt, address, encrypted, purpose, ui_locale, message_id = (
            row.id,
            row.attempts,
            row.email,
            row.encrypted_code,
            proof.kind,
            (proof.payload or {}).get("ui_locale", "ru"),
            row.message_id,
        )
        db.session.commit()
        try:
            code = cipher().decrypt(encrypted.encode()).decode()
            subject, presentation = auth_mail_presentation(ui_locale, purpose)
            outcome = email_sender.submit_email(
                subject=subject,
                to_email=address,
                template_name="mobile_auth_code",
                context={**presentation, "code": code},
                timeout=8,
                standalone=True,
                message_id=message_id,
            )
        except Exception:
            from app.utils.email_utils import MailSubmission
            outcome = MailSubmission(False, message_id, error="internal")
            current_app.logger.warning("Native auth email submission failed")
        row = db.session.get(MobileAuthMail, identifier, with_for_update=True, populate_existing=True)
        if (
            row
            and row.status == "sending"
            and row.attempts == attempt
            and row.locked_at == now
        ):
            finished_at = utcnow()
            retry_at = finished_at + timedelta(seconds=30 * (2 ** (attempt - 1)))
            row.last_error = outcome.error
            row.last_smtp_code = outcome.smtp_code
            row.locked_at = None
            if outcome.accepted:
                row.status = "accepted"
                row.accepted_at = finished_at
                row.encrypted_code = None
                sent += 1
            elif not outcome.retryable or attempt >= MAX_MAIL_ATTEMPTS:
                row.status = "failed"
                row.encrypted_code = None
            elif proof.expires_at <= retry_at or proof.used_at:
                row.status = "expired"
                row.encrypted_code = None
            else:
                row.status = "pending"
                row.available_at = retry_at
            current_app.logger.info(
                "Auth mail outcome id=%s status=%s attempt=%s category=%s smtp_code=%s message_id=%s",
                row.id, row.status, attempt, row.last_error, row.last_smtp_code, row.message_id,
            )
            db.session.commit()
        else:
            # A newer lease owns the row. Release the read lock immediately.
            db.session.rollback()
    if maintenance:
        cleanup_auth_mail()
        from app.auth.account_deletion import process_account_deletion_files, process_account_deletion_mail
        process_account_deletion_files()
        process_account_deletion_mail()
    return sent


def nudge_auth_mail():
    if current_app.testing or not current_app.config.get(
        "MOBILE_AUTH_BACKGROUND_MAIL", True
    ):
        return
    if not _running.acquire(blocking=False):
        return
    app = current_app._get_current_object()

    def work():
        try:
            with app.app_context():
                process_auth_mail(maintenance=False)
        except Exception:
            app.logger.warning("Native auth mail worker deferred to scheduler")
        finally:
            _running.release()

    try:
        _pool.submit(work)
    except Exception:
        _running.release()
