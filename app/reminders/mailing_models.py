"""Durable state for administrator mailings and learning-retention contacts."""

from app.utils.db import db


class MailingSegment(db.Model):
    __tablename__ = 'mailing_segments'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False, unique=True)
    filters = db.Column(db.JSON, nullable=False)


class MailingTemplate(db.Model):
    __tablename__ = 'mailing_templates'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False, unique=True)
    content = db.Column(db.JSON, nullable=False)


class MailingRule(db.Model):
    __tablename__ = 'mailing_rules'

    key = db.Column(db.String(32), primary_key=True)
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    settings = db.Column(db.JSON, nullable=False)


class MailingRun(db.Model):
    __tablename__ = 'mailing_runs'

    id = db.Column(db.Integer, primary_key=True)
    actor_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'))
    rule = db.Column(db.String(32), index=True)
    request_key = db.Column(db.String(64), nullable=False, unique=True)
    created_at = db.Column(db.DateTime, nullable=False)
    scheduled_at = db.Column(db.DateTime, nullable=False)
    segment = db.Column(db.JSON, nullable=False)
    content = db.Column(db.JSON, nullable=False)
    is_test = db.Column(db.Boolean, nullable=False, default=False)

    deliveries = db.relationship('MailingDelivery', passive_deletes=True, back_populates='run')


class MailingDelivery(db.Model):
    __tablename__ = 'mailing_deliveries'

    id = db.Column(db.Integer, primary_key=True)
    run_id = db.Column(db.Integer, db.ForeignKey('mailing_runs.id', ondelete='CASCADE'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    channel = db.Column(db.String(12), nullable=False)
    state = db.Column(db.String(16), nullable=False, default='queued')
    due_at = db.Column(db.DateTime, nullable=False)
    claimed_at = db.Column(db.DateTime)
    resolved_at = db.Column(db.DateTime)
    reason = db.Column(db.String(48))
    transport_id = db.Column(db.String(255))
    sent_payload = db.Column(db.JSON(none_as_null=True))
    token = db.Column(db.String(32), nullable=False, unique=True)
    opened_at = db.Column(db.DateTime)
    clicked_at = db.Column(db.DateTime)

    run = db.relationship('MailingRun', back_populates='deliveries')

    __table_args__ = (
        db.UniqueConstraint('run_id', 'user_id', 'channel', name='uq_mailing_recipient'),
        db.CheckConstraint("channel IN ('email', 'telegram', 'push')", name='ck_mailing_channel'),
        db.CheckConstraint("state IN ('queued', 'claimed', 'accepted', 'failed', 'unknown', 'skipped')",
                           name='ck_mailing_state'),
        db.Index('ix_mailing_due', 'state', 'due_at', 'id'),
        db.Index('ix_mailing_contact', 'user_id', 'channel', 'claimed_at'),
    )


class MailingAutoDayClaim(db.Model):
    __tablename__ = 'mailing_auto_day_claims'

    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    study_date = db.Column(db.Date, primary_key=True)
    rule = db.Column(db.String(32), nullable=False)


class MailingRuleFire(db.Model):
    __tablename__ = 'mailing_rule_fires'

    rule = db.Column(db.String(32), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    fired_at = db.Column(db.DateTime, nullable=False)
