"""Anonymous registration funnel events."""

from collections.abc import Iterable
from typing import Literal

from flask import current_app
from sqlalchemy.exc import SQLAlchemyError

from app.utils.db import db
from app.utils.gtag_events import queue_gtag_event

REASONS = frozenset({
    'password_too_short', 'password_too_long', 'password_no_digit',
    'password_no_upper', 'password_no_lower', 'password_no_letter',
    'password_common', 'password_matches_identity',
    'password_trivial', 'passwords_mismatch', 'username_taken',
    'username_invalid', 'email_taken', 'email_invalid', 'csrf', 'other',
})


class SignupFailure(db.Model):
    __tablename__ = 'signup_failures'

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, server_default=db.func.now(), index=True)
    platform = db.Column(db.String(6), nullable=False)
    reasons = db.Column(db.JSON, nullable=False)


def record_signup_failure(platform: Literal['web', 'mobile'], reasons: Iterable[str]) -> None:
    codes = sorted(REASONS.intersection(reasons)) or ['other']
    try:
        # Keep telemetry independent of the account transaction.
        with db.engine.begin() as conn:
            conn.execute(SignupFailure.__table__.insert(), {'platform': platform, 'reasons': codes})
    except SQLAlchemyError:
        current_app.logger.warning('Signup failure persistence failed for platform=%s', platform)

    if platform == 'web':
        for code in codes:
            queue_gtag_event('signup_failed', {'reason': code})
