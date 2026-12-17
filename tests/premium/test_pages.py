"""/premium, /legal/offer, the account status and the additive ``premium`` payloads."""
import re

import pytest
from bs4 import BeautifulSoup

from app.premium.service import grant
from tests.premium.conftest import configure_premium, login
from tests.premium.test_gates import bearer

CYRILLIC = re.compile(r'[А-Яа-яЁё]')
LOCALES = ['en', 'fr-FR', 'es-ES', 'pt-BR', 'es-419', 'pt-PT']


def page(client, path='/premium', lang=None):
    with client.application.app_context():
        return client.get(path, query_string={'lang': lang} if lang else None)


def test_premium_page_when_premium_is_off(client, db_session):
    response = page(client)
    assert response.status_code == 200
    document = BeautifulSoup(response.data, 'html.parser')
    assert document.select_one('[data-premium-off]') is not None
    assert document.select_one('[data-premium-plans]') is None
    assert document.select_one('meta[name=robots]')['content'].startswith('noindex')


def test_plans_without_price_are_hidden(client, db_session):
    configure_premium(db_session, enabled='true', free_levels='A0,A1', price_days30='', price_days90='',
                      price_days365='')
    document = BeautifulSoup(page(client).data, 'html.parser')
    assert document.select_one('[data-premium-plans]') is None
    assert document.select_one('[data-premium-no-plans]') is not None
    assert document.select_one('[data-feature="curriculum"]') is not None


def test_priced_plans_render_with_disabled_buy_until_checkout_is_ready(client, db_session):
    configure_premium(db_session, enabled='true', free_levels='A0,A1', feature_books='true',
                      price_days30='499', price_days365='3990')
    document = BeautifulSoup(page(client).data, 'html.parser')
    plans = document.select('[data-plan]')
    assert [plan['data-plan'] for plan in plans] == ['days30', 'days365']
    assert '499' in plans[0].get_text() and '₽' in plans[0].get_text()
    for plan in plans:
        button = plan.select_one('.prem-plan__buy')
        assert button.has_attr('disabled')
        assert 'Оплата скоро появится' in plan.get_text()
    features = [item['data-feature'] for item in document.select('[data-feature]')]
    assert features == ['curriculum', 'books']


def test_checkout_needs_the_switch_and_a_published_offer(app, client, db_session, learner):
    configure_premium(db_session, enabled='true', free_levels='A0', price_days30='499',
                      checkout_enabled='true')
    login(app, client, learner)
    document = BeautifulSoup(page(client).data, 'html.parser')
    assert document.select_one('[data-plan] .prem-plan__buy').has_attr('disabled')  # no offer yet

    configure_premium(db_session, offer_text='Публичная оферта.\n\nПункт 1.')
    document = BeautifulSoup(page(client).data, 'html.parser')
    form = document.select_one('[data-plan="days30"]')
    assert not form.select_one('.prem-plan__buy').has_attr('disabled')
    assert form.select_one('input[name=consent][required]') is not None
    assert form.select_one('a[href^="/legal/offer"]') is not None

    response = client.post('/premium/checkout/days30', data={'consent': '1'})
    assert response.status_code == 302  # no provider is configured yet: back with a notice
    response = client.post('/premium/checkout/unknown', data={'consent': '1'})
    assert response.status_code == 302


def test_status_on_premium_page_and_profile(app, client, db_session, learner):
    login(app, client, learner)
    profile = BeautifulSoup(client.get('/profile').data, 'html.parser')
    assert profile.select_one('[data-premium-status]') is None  # deploy changes nothing visible

    grant(learner.id, 30, 'admin_grant')
    db_session.commit()
    profile = BeautifulSoup(client.get('/profile').data, 'html.parser')
    assert profile.select_one('[data-premium-status]')['data-premium-status'] == 'active'
    premium = BeautifulSoup(page(client).data, 'html.parser')
    assert premium.select_one('[data-premium-status]')['data-premium-status'] == 'active'


def test_offer_page_placeholder_and_text(client, db_session):
    document = BeautifulSoup(page(client, '/legal/offer').data, 'html.parser')
    assert document.select_one('[data-offer-missing]') is not None
    configure_premium(db_session, offer_text='ДБКОНТЕНТ первый абзац\nстрока\n\nДБКОНТЕНТ второй <b>абзац</b>')
    document = BeautifulSoup(page(client, '/legal/offer').data, 'html.parser')
    paragraphs = document.select('[data-offer-text] p')
    assert len(paragraphs) == 2
    assert paragraphs[1].find('b') is None  # stored text is escaped, never markup
    assert document.select_one('[data-offer-text]')['lang'] == 'ru'


@pytest.mark.parametrize('locale', LOCALES)
def test_new_public_pages_have_no_russian_interface_text(client, db_session, locale):
    configure_premium(db_session, enabled='true', free_levels='A0,A1', feature_grammar_lab_full='true',
                      feature_srs_unlimited='true', feature_certificates='true', feature_books='true',
                      price_days30='499', price_days90='1290', price_days365='3990',
                      offer_text='ДБКОНТЕНТ оферта')
    for path in ('/premium', '/legal/offer'):
        document = BeautifulSoup(page(client, path, locale).data, 'html.parser')
        for node in document.select('script, style, [data-offer-text], [data-web-language-switch] [lang=ru]'):
            node.decompose()
        leftovers = [text for text in document.stripped_strings if CYRILLIC.search(text)]
        attributes = [value for node in document.find_all() for key, value in node.attrs.items()
                      if key in ('content', 'aria-label', 'title', 'placeholder') and CYRILLIC.search(str(value))]
        assert not leftovers and not attributes, (path, locale, leftovers, attributes)


def test_paywall_is_translated(app, client, db_session, learner):
    configure_premium(db_session, enabled='true', feature_certificates='true')
    from flask_babel import force_locale
    from flask_login import login_user

    from app.premium.presentation import premium_required_response

    with app.test_request_context('/u/x/certificate/A1'), force_locale('fr'):
        login_user(learner)
        body, status = premium_required_response('certificates')
    assert status == 403
    document = BeautifulSoup(body, 'html.parser')
    paywall = document.select_one('[data-premium-paywall]')
    assert paywall['data-premium-paywall'] == 'certificates'
    assert not [text for text in paywall.stripped_strings if CYRILLIC.search(text)]


def test_native_payloads_gain_premium_additively(app, client, db_session, learner):
    response = client.get('/api/native/settings', headers=bearer(learner))
    assert response.status_code == 200
    body = response.get_json()
    assert body['success'] is True and 'explanation_locale' in body
    assert body['premium'] == {'active': False, 'until': None, 'features': []}

    grant(learner.id, 30, 'admin_grant')
    configure_premium(db_session, enabled='true', free_levels='A0,A1', feature_books='true')
    body = client.get('/api/native/settings', headers=bearer(learner)).get_json()
    assert body['premium']['active'] is True
    assert body['premium']['until'].endswith('Z')
    assert body['premium']['features'] == ['curriculum', 'books']

    login_response = client.post('/api/login', json={'username': learner.username, 'password': 'testpass123'})
    assert login_response.status_code == 200
    user = login_response.get_json()['user']
    assert {'id', 'username', 'is_admin'} <= set(user)
    assert user['premium']['active'] is True
