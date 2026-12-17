"""Admin «Премиум»: settings, grant, revoke — every mutation audit-logged."""
from datetime import datetime, timezone

from bs4 import BeautifulSoup

from app.admin.audit import AdminAuditLog
from app.admin.site_settings import get_site_setting
from app.premium.models import Entitlement
from app.premium.service import has_premium


def _actions(admin) -> list[str]:
    return [row.action for row in AdminAuditLog.query.filter_by(admin_id=admin.id).order_by(AdminAuditLog.id)]


def test_index_and_user_pages_render(admin_client, admin_user, learner):
    page = admin_client.get('/admin/premium')
    assert page.status_code == 200
    document = BeautifulSoup(page.data, 'html.parser')
    assert document.select_one('input[name=premium_enabled]') is not None
    assert document.select_one('a[href="/admin/premium"]') is not None  # sidebar and palette entry
    found = admin_client.get('/admin/premium', query_string={'q': learner.username[:7]})
    assert learner.username in found.get_data(as_text=True)
    assert admin_client.get(f'/admin/premium/users/{learner.id}').status_code == 200
    assert admin_client.get('/admin/premium/users/999999999').status_code == 404


def test_learner_cannot_open_admin_premium(app, client, learner):
    from tests.premium.conftest import login

    login(app, client, learner)
    assert client.get('/admin/premium').status_code in (302, 403)
    assert client.post(f'/admin/premium/users/{learner.id}/grant', data={'days': '30'}).status_code in (302, 403)
    assert Entitlement.query.filter_by(user_id=learner.id).count() == 0


def test_grant_and_revoke_are_audited(admin_client, admin_user, learner, db_session):
    response = admin_client.post(f'/admin/premium/users/{learner.id}/grant',
                                 data={'plan_code': 'days30', 'source': 'promo', 'external_ref': 'NPD-1',
                                       'notes': 'чек вне системы'})
    assert response.status_code == 302
    row = Entitlement.query.filter_by(user_id=learner.id).one()
    assert (row.source, row.plan_code, row.external_ref) == ('promo', 'days30', 'NPD-1')
    assert (row.ends_at - row.starts_at).days == 30
    assert has_premium(learner.id, at=datetime.now(timezone.utc))

    # The same receipt twice does not extend access and is not audited again.
    admin_client.post(f'/admin/premium/users/{learner.id}/grant',
                      data={'plan_code': 'days30', 'source': 'promo', 'external_ref': 'NPD-1'})
    assert Entitlement.query.filter_by(user_id=learner.id).count() == 1

    admin_client.post(f'/admin/premium/users/{learner.id}/grant',
                      data={'plan_code': 'admin', 'days': '7', 'source': 'admin_grant'})
    rows = Entitlement.query.filter_by(user_id=learner.id).order_by(Entitlement.starts_at).all()
    assert rows[1].starts_at == rows[0].ends_at  # extends from the current end

    for entitlement in rows:
        assert admin_client.post(f'/admin/premium/entitlements/{entitlement.id}/revoke').status_code == 302
    # Explicit ``at``: a fixture leaves a request context pushed, and the
    # per-request cache of that context would answer from before the revoke.
    assert not has_premium(learner.id, at=datetime.now(timezone.utc))
    assert _actions(admin_user) == ['premium.grant', 'premium.grant', 'premium.revoke', 'premium.revoke']
    audit = AdminAuditLog.query.filter_by(admin_id=admin_user.id, action='premium.grant').first()
    assert (audit.target_type, audit.target_id) == ('user', learner.id)


def test_invalid_grant_changes_nothing(admin_client, admin_user, learner):
    for data in ({'plan_code': 'admin', 'days': '0', 'source': 'admin_grant'},
                 {'plan_code': 'admin', 'days': '30', 'source': 'payment'},
                 {'plan_code': 'gold', 'days': '30', 'source': 'admin_grant'}):
        assert admin_client.post(f'/admin/premium/users/{learner.id}/grant', data=data).status_code == 302
    assert Entitlement.query.filter_by(user_id=learner.id).count() == 0
    assert 'premium.grant' not in _actions(admin_user)


def test_settings_save_validates_and_audits_each_change(admin_client, admin_user):
    response = admin_client.post('/admin/premium/settings', data={
        'premium_enabled': '1', 'premium_free_levels': 'a1, a0', 'premium_price_days30': '499',
        'premium_books_scope': 'all', 'premium_grammar_free_topics_per_day': '2',
        'premium_free_srs_new_per_day': '10', 'premium_free_srs_reviews_per_day': '0',
    })
    assert response.status_code == 302
    assert get_site_setting('premium_enabled') == 'true'
    assert get_site_setting('premium_free_levels') == 'A0,A1'
    assert get_site_setting('premium_price_days30') == '499'
    actions = set(_actions(admin_user))
    assert {'premium_settings.update.premium_enabled', 'premium_settings.update.premium_free_levels',
            'premium_settings.update.premium_price_days30', 'premium_settings.update.premium_books_scope',
            'premium_settings.update.premium_grammar_free_topics_per_day'} <= actions

    bad = admin_client.post('/admin/premium/settings', data={'premium_enabled': '1', 'premium_price_days30': 'abc'})
    assert bad.status_code == 302
    assert get_site_setting('premium_price_days30') == '499'


def test_general_settings_form_never_touches_premium(admin_client, admin_user):
    admin_client.post('/admin/premium/settings', data={'premium_enabled': '1', 'premium_free_levels': 'A0'})
    assert get_site_setting('premium_enabled') == 'true'
    general = admin_client.get('/admin/settings')
    assert b'premium_enabled' not in general.data
    admin_client.post('/admin/settings', data={'daily_race_enabled': '1', 'learner_failure_alert_mode': 'all'})
    assert get_site_setting('premium_enabled') == 'true'
