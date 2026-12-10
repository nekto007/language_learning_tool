from datetime import UTC, datetime, timedelta

import pytest

from app.reminders.mailing_content import validate_content
from app.reminders.segments import select_recipients, validate_filters
from app.study.models import StudySession


def test_a_recent_login_is_not_learning(db_session, test_user):
    now = datetime.now(UTC)
    test_user.notify_email_reminders = True
    test_user.email_opted_out = False
    test_user.last_login = now.replace(tzinfo=None)
    test_user.created_at = (now - timedelta(days=14)).replace(tzinfo=None)
    db_session.flush()

    def selected(activity):
        _, recipients = select_recipients(validate_filters({'activity': activity}), 'email', now)
        return test_user.id in {user.id for user, _ in recipients}

    assert selected('never')
    db_session.add(StudySession(user_id=test_user.id, session_type='flashcards', words_studied=3,
                                end_time=(now - timedelta(hours=1)).replace(tzinfo=None)))
    db_session.flush()
    assert not selected('never')
    assert selected('started')


@pytest.mark.parametrize('text', ('{{ user.email }}', '{{ unknown }}', '{% include "foo" %}'))
def test_composer_rejects_non_whitelisted_template_syntax(app, text):
    with app.app_context(), pytest.raises(ValueError):
        validate_content({'subject': 'Тема', 'email': text}, ('email',))
