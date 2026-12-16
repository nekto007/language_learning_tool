"""Ready email templates describe what they fill; message texts get the whole row."""
import os

from bs4 import BeautifulSoup

from app.reminders.routes import REMINDER_CAMPAIGNS


def test_ready_templates_carry_subject_and_button_and_texts_are_wide(admin_client) -> None:
    page = admin_client.get('/admin/mailings/')
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    soup = BeautifulSoup(html, 'html.parser')

    options = {o['value']: o for o in soup.select('[data-legacy-select] option') if o['value']}
    assert set(options) == set(REMINDER_CAMPAIGNS)
    for key, option in options.items():
        assert option['data-subject'] == REMINDER_CAMPAIGNS[key]['subject']
        assert option['data-cta'] == REMINDER_CAMPAIGNS[key]['cta']

    wide = {label.find(['input', 'textarea'])['name'] for label in soup.select('#composer label.mailings-wide')}
    assert wide == {'subject', 'email', 'telegram'}
    assert soup.select_one('[data-legacy-note]') is not None

    if os.environ.get('COMPOSER_PAGE_OUT'):
        with open(os.environ['COMPOSER_PAGE_OUT'], 'w', encoding='utf-8') as out:
            out.write(html)
