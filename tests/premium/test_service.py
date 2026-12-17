"""Entitlement service: grant extends, is idempotent, expires, handles time zones."""
from datetime import datetime, timedelta, timezone

import pytest

from app.premium.models import Entitlement
from app.premium.service import (
    active_premium_user_ids,
    grant,
    has_premium,
    premium_payload,
    premium_until,
    revoke,
)

NOW = datetime(2027, 1, 10, 12, 0, 0)


def test_no_entitlement_means_no_premium(learner):
    assert has_premium(learner.id, at=NOW) is False
    assert premium_until(learner.id, at=NOW) is None
    assert has_premium(None) is False


def test_grant_starts_now_and_lasts_the_given_days(db_session, learner):
    row, created = grant(learner.id, 30, 'admin_grant', notes='support case', now=NOW)
    db_session.commit()
    assert created is True
    assert (row.starts_at, row.ends_at) == (NOW, NOW + timedelta(days=30))
    assert has_premium(learner.id, at=NOW) is True
    assert has_premium(learner.id, at=NOW + timedelta(days=30)) is False
    assert has_premium(learner.id, at=NOW - timedelta(seconds=1)) is False
    assert premium_until(learner.id, at=NOW) == NOW + timedelta(days=30)


def test_grant_extends_from_the_current_end_not_from_now(db_session, learner):
    grant(learner.id, 30, 'payment', external_ref='pay-1', now=NOW)
    later = NOW + timedelta(days=10)
    second, _ = grant(learner.id, 90, 'payment', external_ref='pay-2', now=later)
    db_session.commit()
    assert second.starts_at == NOW + timedelta(days=30)
    assert premium_until(learner.id, at=later) == NOW + timedelta(days=120)


def test_grant_after_expiry_starts_again_from_now(db_session, learner):
    grant(learner.id, 30, 'payment', external_ref='pay-a', now=NOW)
    much_later = NOW + timedelta(days=100)
    row, _ = grant(learner.id, 30, 'payment', external_ref='pay-b', now=much_later)
    assert row.starts_at == much_later
    assert has_premium(learner.id, at=NOW + timedelta(days=50)) is False


def test_grant_is_idempotent_per_source_and_reference(db_session, learner):
    first, created = grant(learner.id, 30, 'payment', external_ref='robokassa-77', now=NOW)
    again, created_again = grant(learner.id, 30, 'payment', external_ref='robokassa-77',
                                 now=NOW + timedelta(days=1))
    db_session.commit()
    assert created is True and created_again is False
    assert again.id == first.id
    assert Entitlement.query.filter_by(user_id=learner.id).count() == 1
    assert premium_until(learner.id, at=NOW) == NOW + timedelta(days=30)


def test_same_reference_under_another_source_is_a_separate_grant(db_session, learner):
    grant(learner.id, 30, 'payment', external_ref='X1', now=NOW)
    _, created = grant(learner.id, 7, 'promo', external_ref='X1', now=NOW)
    assert created is True
    assert premium_until(learner.id, at=NOW) == NOW + timedelta(days=37)


def test_reference_of_another_user_is_refused(db_session, learner, second_user):
    grant(learner.id, 30, 'payment', external_ref='shared', now=NOW)
    with pytest.raises(ValueError):
        grant(second_user.id, 30, 'payment', external_ref='shared', now=NOW)


@pytest.mark.parametrize('days', [0, -1, 4000, True, '30'])
def test_grant_rejects_bad_days(learner, days):
    with pytest.raises(ValueError):
        grant(learner.id, days, 'admin_grant', now=NOW)


def test_grant_rejects_unknown_source(learner):
    with pytest.raises(ValueError):
        grant(learner.id, 30, 'gift', now=NOW)


def test_aware_datetimes_are_compared_in_utc(db_session, learner):
    moscow = timezone(timedelta(hours=3))
    grant(learner.id, 1, 'trial', now=datetime(2027, 1, 10, 15, 0, tzinfo=moscow))  # 12:00 UTC
    db_session.commit()
    assert has_premium(learner.id, at=datetime(2027, 1, 11, 11, 59, tzinfo=timezone.utc)) is True
    # 12:30 UTC on the 11th = 15:30 in Moscow: the day of access is over.
    assert has_premium(learner.id, at=datetime(2027, 1, 11, 15, 30, tzinfo=moscow)) is False
    assert premium_until(learner.id, at=datetime(2027, 1, 10, 13, 0)) == datetime(2027, 1, 11, 12, 0)


def test_revoke_ends_access_and_keeps_history(db_session, learner):
    row, _ = grant(learner.id, 30, 'admin_grant', now=NOW)
    revoke(row.id, now=NOW + timedelta(days=1))
    db_session.commit()
    assert has_premium(learner.id, at=NOW + timedelta(days=2)) is False
    assert db_session.get(Entitlement, row.id).revoked_at == NOW + timedelta(days=1)
    assert revoke(10**9) is None


def test_chain_with_a_gap_ends_at_the_gap(db_session, learner):
    grant(learner.id, 10, 'admin_grant', now=NOW)
    middle, _ = grant(learner.id, 10, 'admin_grant', now=NOW)
    grant(learner.id, 10, 'admin_grant', now=NOW)
    revoke(middle.id)
    db_session.commit()
    assert premium_until(learner.id, at=NOW) == NOW + timedelta(days=10)


def test_active_user_ids_and_payload(app, db_session, learner):
    real_now = datetime.now(timezone.utc).replace(tzinfo=None)
    grant(learner.id, 30, 'admin_grant')
    db_session.commit()
    assert learner.id in active_premium_user_ids()
    with app.test_request_context():
        payload = premium_payload(learner)
    assert payload['active'] is True
    assert payload['until'].endswith('Z')
    assert payload['features'] == []  # premium is off by default
    until = datetime.fromisoformat(payload['until'].replace('Z', ''))
    assert timedelta(days=29) < until - real_now <= timedelta(days=30, minutes=1)
