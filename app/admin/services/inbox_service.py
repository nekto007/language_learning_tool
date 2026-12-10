"""One private snapshot for the admin inbox, navigation and overview."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from flask import current_app, g
from sqlalchemy import func, select

from app.admin.utils.cache import get_cache, set_cache
from app.auth.account_deletion import AccountDeletionRequest
from app.auth.models import User
from app.curriculum.answer_disputes import AnswerDispute
from app.curriculum.writing_review_models import WritingReview
from app.curriculum.writing_reviews import EDITABLE, owner_can_review
from app.feedback.models import Feedback
from app.monitoring.models import LearnerFailureEvent
from app.utils.db import db

INBOX_TTL_SECONDS = 30


@dataclass(frozen=True)
class InboxSection:
    key: str
    title: str
    unit: str
    endpoint: str
    icon: str
    query: tuple[tuple[str, str], ...] = ()


SECTIONS = (
    InboxSection('feedback', 'Обратная связь', 'Новые обращения', 'feedback_admin.feedback_index',
                 'fa-comment-dots', (('status', 'new'),)),
    InboxSection('failures', 'Сбои у учеников', 'События за последние 24 часа', 'learner_failure_admin.index',
                 'fa-triangle-exclamation', (('days', '1'),)),
    InboxSection('disputes', 'Спорные ответы', 'В очереди на проверку', 'answer_disputes_admin.index',
                 'fa-comments', (('queue', 'work'),)),
    InboxSection('writing', 'Разборы письменных работ', 'Ожидают ручной проверки', 'writing_reviews_admin.index',
                 'fa-pen'),
    InboxSection('deletions', 'Заявки на удаление', 'Готовы к решению', 'account_deletion_admin.index',
                 'fa-user-minus', (('status', 'pending'),)),
)


@dataclass(frozen=True)
class InboxSnapshot:
    sections: tuple[InboxSection, ...]
    counts: dict[str, int]

    @property
    def pending(self) -> int:
        return sum(count for key, count in self.counts.items() if key != 'failures')


def _sections(user: User) -> tuple[InboxSection, ...]:
    if not user.is_authenticated:
        return ()
    visible = set()
    if user.is_admin:
        visible.update(('feedback', 'failures', 'deletions'))
    if user.can_edit_content:
        visible.add('disputes')
    if owner_can_review(user):
        visible.add('writing')
    return tuple(section for section in SECTIONS if section.key in visible)


def _counts(sections: tuple[InboxSection, ...]) -> dict[str, int]:
    from app.admin.routes.answer_disputes import _QUEUES

    now = datetime.now(UTC).replace(tzinfo=None)
    deletion = AccountDeletionRequest
    queries = {
        'feedback': select(func.count(Feedback.id)).where(Feedback.status == 'new'),
        'failures': select(func.count(LearnerFailureEvent.id)).where(LearnerFailureEvent.created_at >= now - timedelta(days=1)),
        'disputes': select(func.count(AnswerDispute.id)).where(AnswerDispute.status.in_(_QUEUES['work'])),
        'writing': select(func.count(WritingReview.id)).where(WritingReview.status.in_(EDITABLE)),
        'deletions': select(func.count(deletion.id)).where(
            deletion.status == 'pending', deletion.user_id.is_not(None),
            deletion.requires_reconfirmation.is_(False), deletion.earliest_deletion_at <= now,
        ),
    }
    projected = select(*(queries[section.key].scalar_subquery().label(section.key) for section in sections))
    return dict(db.session.execute(projected).mappings().one())


def get_inbox_snapshot(user: User) -> InboxSnapshot:
    sections = _sections(user)
    if not sections:
        return InboxSnapshot((), {})
    role = ','.join(section.key for section in sections)
    key = f'admin_inbox:{id(current_app._get_current_object())}:{role}'
    per_request = g.setdefault('admin_inbox_snapshots', {})
    if key not in per_request:
        counts = get_cache(key, timeout=INBOX_TTL_SECONDS)
        if counts is None:
            counts = _counts(sections)
            set_cache(key, counts)
        per_request[key] = InboxSnapshot(sections, counts)
    return per_request[key]
