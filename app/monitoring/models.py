"""Diagnostic events independent of the learner's transaction."""

from app.utils.db import db


class LearnerFailureEvent(db.Model):
    __tablename__ = 'learner_failure_events'
    __table_args__ = (
        db.Index('ix_learner_failure_user_created', 'user_id', 'created_at'),
        db.Index('ix_learner_failure_created', 'created_at'),
    )

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, nullable=False)
    # A failing request may still hold FOR UPDATE on users. Our separate
    # INSERT would wait for that request's own transaction if it had a FK.
    user_id = db.Column(db.Integer, nullable=True)
    source = db.Column(db.String(4), nullable=False)
    method = db.Column(db.String(16), nullable=False)
    path = db.Column(db.String(255), nullable=False)
    endpoint = db.Column(db.String(128), nullable=True)
    status = db.Column(db.SmallInteger, nullable=True)
    error_code = db.Column(db.String(64), nullable=True)
    message = db.Column(db.String(255), nullable=True)
    flash_category = db.Column(db.String(8), nullable=True)
    request_id = db.Column(db.String(32), nullable=True)
    duration_ms = db.Column(db.Integer, nullable=False)
    alerted_at = db.Column(db.DateTime, nullable=True)
