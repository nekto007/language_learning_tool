"""SMTP submission with safe outcomes and separate authentication transport."""

import logging
import os
import smtplib
import ssl
from dataclasses import dataclass, field
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate, make_msgid, parseaddr

from flask import current_app, render_template

from app.notifications.sent_text import capture, diagnostic_text, email_snapshot, with_failure
from app.utils.url_helpers import canonical_external_url

logger = logging.getLogger(__name__)


def list_unsubscribe_headers(context: dict | None) -> dict[str, str]:
    """RFC 2369/8058 headers for reminder mail that carries an unsubscribe link.

    Gmail and Apple Mail show their own "Unsubscribe" button for these and file
    bulk mail without them more readily as spam. Service mail (codes, password
    reset) has no unsubscribe link and gets no headers.
    """
    from urllib.parse import parse_qs, urlsplit

    url = (context or {}).get('unsubscribe_url')
    token = (context or {}).get('unsubscribe_token')
    if not token and isinstance(url, str):
        token = (parse_qs(urlsplit(url).query).get('token') or [None])[0]
    if not token:
        return {}
    one_click = canonical_external_url('auth.unsubscribe_one_click', token=token)
    return {
        'List-Unsubscribe': f'<{one_click}>',
        'List-Unsubscribe-Post': 'List-Unsubscribe=One-Click',
    }


@dataclass(frozen=True)
class MailSubmission:
    """SMTP handoff only. Acceptance never means inbox delivery."""

    accepted: bool
    message_id: str
    error: str | None = None
    smtp_code: int | None = None
    retryable: bool = True
    sent_payload: dict | None = field(default=None, repr=False)


def _plain_legacy_reminder(document: str) -> str:
    """Keep actual actions and prose in the plain alternative of a legacy preset."""
    from bs4 import BeautifulSoup

    body = BeautifulSoup(document, 'html.parser').body
    for link in body.find_all('a', href=True):
        link.replace_with(f"{link.get_text(' ', strip=True)} — {link['href']}")
    for line_break in body.find_all('br'):
        line_break.replace_with('\n')
    for block in body.find_all(['p', 'li', 'h1', 'h2', 'td']):
        block.append('\n')
    return '\n'.join(line for raw in body.get_text().splitlines() if (line := raw.strip()))


class EmailSender:
    def __init__(self, *, auth=False):
        # Switch the entire transport together; never inherit another provider's
        # credentials when only AUTH_EMAIL_HOST is configured.
        self.dedicated_auth = auth and bool(os.environ.get('AUTH_EMAIL_HOST'))
        prefix = 'AUTH_EMAIL' if self.dedicated_auth else 'EMAIL'
        self.email_host = os.environ.get(prefix + '_HOST')
        self.email_port = int(os.environ.get(prefix + '_PORT') or 587)
        self.email_user = os.environ.get(prefix + '_HOST_USER')
        self.email_password = os.environ.get(prefix + '_HOST_PASSWORD')
        self.use_ssl = os.environ.get(prefix + '_USE_SSL', 'False').lower() == 'true'
        tls_default = 'True' if self.dedicated_auth and not self.use_ssl else 'False'
        self.use_tls = os.environ.get(prefix + '_USE_TLS', tls_default).lower() == 'true'
        self.default_from_email = (
            os.environ.get('AUTH_DEFAULT_FROM_EMAIL') if self.dedicated_auth else None
        ) or os.environ.get('DEFAULT_FROM_EMAIL')
        self.smtp_debug_level = int(os.environ.get('SMTP_DEBUG_LEVEL', 0))
        self.sensitive = auth

    def message_id(self):
        address = parseaddr(self.default_from_email or '')[1]
        domain = address.rsplit('@', 1)[-1] if '@' in address else None
        return make_msgid(domain=domain)

    def send_email(self, subject, to_email, template_name, context=None, *, timeout=None,
                   standalone=False):
        """Compatibility wrapper: True means accepted by configured SMTP."""
        return self.submit_email(
            subject, to_email, template_name, context,
            timeout=timeout, standalone=standalone,
        ).accepted

    def submit_email(self, subject, to_email, template_name, context=None, *, timeout=None,
                     standalone=False, message_id=None, capture_text: bool = False):
        """Return transport metadata and an optional redacted text snapshot."""
        message_id = message_id or self.message_id()
        payload = None

        def failure(error, smtp_code=None, retryable=True, *, reply=None, error_type=None):
            logger.warning('Email submission failed category=%s smtp_code=%s message_id=%s',
                           error, smtp_code, message_id)
            snapshot = payload
            if capture_text:
                details = {'kind': error_type or error}
                if smtp_code is not None:
                    details['code'] = smtp_code
                memo = diagnostic_text(reply, secrets=(to_email, self.email_password, self.email_user))
                if memo:
                    details['description'] = memo
                snapshot = with_failure(snapshot, details)
            return MailSubmission(False, message_id, error, smtp_code, retryable, sent_payload=snapshot)

        configuration_error = None
        if (not self.email_host or not self.default_from_email
                or (self.use_tls and self.use_ssl)
                or bool(self.email_user) != bool(self.email_password)):
            configuration_error = 'configuration'
        elif self.dedicated_auth and not (self.use_tls or self.use_ssl):
            configuration_error = 'tls_required'
        if configuration_error and not capture_text:
            return failure(configuration_error)
        context = {'email_url': canonical_external_url, **(context or {})}
        msg = MIMEMultipart('alternative')
        msg['Subject'] = subject
        msg['From'] = self.default_from_email
        msg['To'] = to_email
        msg['Date'] = formatdate(localtime=False, usegmt=True)
        msg['Message-ID'] = message_id
        for name, value in list_unsubscribe_headers(context).items():
            msg[name] = value

        try:
            def render(extension: str) -> str:
                name = f'emails/{template_name}.{extension}'
                if standalone:
                    return current_app.jinja_env.get_template(name).render(**context)
                return render_template(name, **context)

            html_body = render('html')
            text_body = (_plain_legacy_reminder(html_body)
                         if template_name == 'reminders/mailing' and context.get('legacy_template')
                         else render('txt'))
            if capture_text:
                payload = capture(lambda: email_snapshot(subject, text_body))
            msg.attach(MIMEText(text_body, 'plain', 'utf-8'))
            msg.attach(MIMEText(html_body, 'html', 'utf-8'))
        except Exception:
            return failure(configuration_error or 'template', retryable=bool(configuration_error))
        if configuration_error:
            return failure(configuration_error)

        try:
            smtp_options = {'timeout': timeout if timeout is not None else 10}
            transport = smtplib.SMTP_SSL if self.use_ssl else smtplib.SMTP
            if self.use_ssl:
                smtp_options['context'] = ssl.create_default_context()
            with transport(self.email_host, self.email_port, **smtp_options) as server:
                sensitive = self.sensitive or template_name == 'mobile_auth_code'
                server.set_debuglevel(0 if sensitive else self.smtp_debug_level)
                if self.use_tls:
                    server.starttls(context=ssl.create_default_context())
                if self.email_user and self.email_password:
                    server.login(self.email_user, self.email_password)
                refused = server.send_message(msg)
                if isinstance(refused, dict) and refused:
                    code, reply = next(iter(refused.values()))
                    return failure('recipient', smtp_code=code, retryable=400 <= code < 500, reply=reply)
            return MailSubmission(True, message_id, sent_payload=payload)
        except smtplib.SMTPRecipientsRefused as error:
            code, reply = next(iter(error.recipients.values()), (None, None))
            return failure('recipient', smtp_code=code, retryable=code is None or 400 <= code < 500,
                           reply=reply, error_type=type(error).__name__)
        except smtplib.SMTPAuthenticationError as error:
            return failure('authentication', smtp_code=error.smtp_code, reply=error.smtp_error,
                           error_type=type(error).__name__)
        except smtplib.SMTPResponseException as error:
            return failure('smtp', smtp_code=error.smtp_code, retryable=400 <= error.smtp_code < 500,
                           reply=error.smtp_error, error_type=type(error).__name__)
        except ssl.SSLError as error:
            return failure('tls', error_type=type(error).__name__)
        except OSError as error:
            return failure('network', error_type=type(error).__name__)
        except Exception as error:
            return failure('transport', error_type=type(error).__name__)


email_sender = EmailSender()
auth_email_sender = EmailSender(auth=True)
