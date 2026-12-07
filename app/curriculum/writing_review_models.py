"""Private writing review queue and daily provider-call budget."""

from app.utils.db import db


class WritingReview(db.Model):
    __tablename__ = 'writing_reviews'

    id = db.Column(db.Integer, primary_key=True)
    attempt_id = db.Column(db.Integer, db.ForeignKey('user_writing_attempts.id', ondelete='CASCADE'),
                           nullable=False, unique=True)
    status = db.Column(db.String(24), nullable=False)
    consent_version = db.Column(db.SmallInteger, nullable=False)
    revision = db.Column(db.Integer, nullable=False, server_default='1')
    model_attempts = db.Column(db.SmallInteger, nullable=False, server_default='0')
    model_input_tokens = db.Column(db.Integer)
    model_output_tokens = db.Column(db.Integer)
    available_at = db.Column(db.DateTime(timezone=True), nullable=False, server_default=db.func.now())
    lease_until = db.Column(db.DateTime(timezone=True))
    lease_token = db.Column(db.String(32))
    input_notice_state = db.Column(db.String(12))
    notice_state = db.Column(db.String(12))
    provider_input = db.Column(db.JSON(none_as_null=True))
    provider_input_digest = db.Column(db.String(64))
    input_approved_by = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'))
    input_approved_at = db.Column(db.DateTime(timezone=True))
    failure = db.Column(db.String(32))
    draft = db.Column(db.JSON(none_as_null=True))
    published = db.Column(db.JSON(none_as_null=True))
    decision_message = db.Column(db.Text)
    notification_id = db.Column(db.Integer, db.ForeignKey('notifications.id', ondelete='SET NULL'), unique=True)
    requested_at = db.Column(db.DateTime(timezone=True), nullable=False, server_default=db.func.now())
    decided_at = db.Column(db.DateTime(timezone=True))

    notification = db.relationship('Notification')

    __table_args__ = (
        db.CheckConstraint("status IN ('awaiting_input_review', 'queued', 'processing', 'in_review', 'approved', 'rejected', 'failed')",
                           name='ck_writing_review_status'),
        db.Index('ix_writing_review_queue', 'status', 'available_at', 'id'),
        db.Index('ix_writing_review_lease', 'status', 'lease_until', 'id'),
        db.Index('ix_writing_review_notice', 'notice_state', 'id'),
        db.Index('ix_writing_review_input_notice', 'input_notice_state', 'id'),
    )


class WritingReviewBudget(db.Model):
    __tablename__ = 'writing_review_budgets'

    utc_day = db.Column(db.Date, primary_key=True)
    model_calls = db.Column(db.Integer, nullable=False, server_default='0')
