"""Records the cohorts and original entries for course publication changes."""

from sqlalchemy import false

from app.utils.db import db


class CoursePinCheck(db.Model):
    __tablename__ = 'course_pin_checks'

    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    module_id = db.Column(db.Integer, db.ForeignKey('modules.id', ondelete='SET NULL'))
    fingerprint = db.Column(db.String(64), nullable=False)
    problem = db.Column(db.Text)


class CourseTransferBatch(db.Model):
    __tablename__ = 'course_transfer_batches'

    id = db.Column(db.Integer, primary_key=True)
    level_id = db.Column(db.Integer, db.ForeignKey('cefr_levels.id', ondelete='SET NULL'))
    level_code = db.Column(db.String(4), nullable=False)
    applied_at = db.Column(db.DateTime, nullable=False)
    applied_by_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'))
    publication_audit_id = db.Column(
        db.Integer, db.ForeignKey('admin_course_publication_audit.audit_id', ondelete='SET NULL'),
    )
    rolled_back_at = db.Column(db.DateTime)
    rolled_back_by_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'))

    learners = db.relationship('CourseTransferLearner', cascade='all, delete-orphan', passive_deletes=True)
    exempt_learners = db.relationship('CourseTransferExemption', cascade='all, delete-orphan', passive_deletes=True)
    publication_audit = db.relationship('CoursePublicationAudit')
    applied_by = db.relationship('User', foreign_keys=[applied_by_id])
    rolled_back_by = db.relationship('User', foreign_keys=[rolled_back_by_id])

    @property
    def status(self):
        return 'rolled_back' if self.rolled_back_at is not None else 'applied'

    __table_args__ = (
        db.Index(
            'uq_course_transfer_active_level', level_id, unique=True,
            postgresql_where=rolled_back_at.is_(None), sqlite_where=rolled_back_at.is_(None),
        ),
    )


class CourseTransferLearner(db.Model):
    __tablename__ = 'course_transfer_learners'

    batch_id = db.Column(db.Integer, db.ForeignKey('course_transfer_batches.id', ondelete='CASCADE'), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    # Keep historical IDs even if a module or lesson is subsequently deleted.
    entry_before_id = db.Column(db.Integer)
    entry_before_is_pin = db.Column(db.Boolean, nullable=False)
    entry_after_id = db.Column(db.Integer, nullable=False)
    position_v1 = db.Column(db.JSON, nullable=False)
    notification_sent = db.Column(db.Boolean, nullable=False, default=False, server_default=false())
    # Active days, completed lessons, secured days. The final window also includes feedback.
    metrics_before = db.Column(db.JSON(none_as_null=True))
    metrics_after = db.Column(db.JSON(none_as_null=True))

    user = db.relationship('User')


class CourseTransferExemption(db.Model):
    """The learner was already beyond the replaced level at publication."""

    __tablename__ = 'course_transfer_exemptions'

    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    batch_id = db.Column(db.Integer, db.ForeignKey('course_transfer_batches.id', ondelete='CASCADE'), primary_key=True)
