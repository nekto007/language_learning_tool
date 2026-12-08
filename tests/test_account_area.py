"""Web account navigation and settings across module entitlements."""
from urllib.parse import urlsplit

import pytest
from bs4 import BeautifulSoup
from flask import Flask, url_for
from flask.testing import FlaskClient
from sqlalchemy.orm import Session

from app.auth.models import User
from app.feedback.models import Feedback
from app.modules.models import SystemModule, UserModule


@pytest.fixture
def account_learner(app: Flask, client: FlaskClient, db_session: Session) -> User:
    learner = User(
        username='account_learner', email='account_learner@example.invalid',
        active=True, onboarding_completed=True, timezone='UTC',
    )
    learner.set_password('Local account test 42.')
    db_session.add(learner)
    db_session.flush()
    with client.session_transaction() as session:
        session['_user_id'] = learner.get_id()
        session['_fresh'] = True
    return learner


def _study_access(db_session: Session, learner: User, enabled: bool) -> None:
    module = db_session.query(SystemModule).filter_by(code='study').first()
    if module is None:
        module = SystemModule(code='study', name='Study', is_active=True, is_default=False)
        db_session.add(module)
        db_session.flush()
    db_session.add(UserModule(user_id=learner.id, module_id=module.id, is_enabled=enabled))
    db_session.flush()


@pytest.mark.parametrize('study', [True, False])
def test_account_links_and_settings_access(
    app: Flask, client: FlaskClient, db_session: Session, account_learner: User, study: bool,
) -> None:
    _study_access(db_session, account_learner, study)
    profile = client.get('/profile')
    assert profile.status_code == 200
    html = BeautifulSoup(profile.data, 'html.parser')
    expected = ['profile', 'settings', 'modules', 'referrals', 'feedback']
    if study:
        expected.insert(2, 'stats')
    menu = html.select_one('[aria-labelledby="userDropdown"]')
    assert menu is not None
    assert menu.select_one('li:first-child a') is None
    assert account_learner.email in menu.select_one('li:first-child').get_text()
    assert menu.select_one('li:last-child form[method=post] input[name=csrf_token]')
    for scope in (menu, html.select_one('.acct-nav')):
        links = scope.select('a[data-account-section]')
        assert [link['data-account-section'] for link in links] == expected
        for link in links:
            page = client.get(link['href'])
            assert page.status_code == 200, link['href']
            shown = BeautifulSoup(page.data, 'html.parser')
            assert len(shown.select('main h1')) == 1
            active = shown.select('.acct-nav [aria-current=page]')
            assert [item['data-account-section'] for item in active] == [link['data-account-section']]
            assert shown.select_one('.acct-nav [aria-current=page]').get_text(strip=True) == shown.select_one('main h1').get_text(strip=True)
            assert not shown.select('.acct-shell [style], .acct-shell style')
    with app.test_request_context():
        deletion_path = url_for('auth.account_deletion')
    assert html.select_one(f'.acct-content a[href="{deletion_path}"]')
    assert not html.select_one('[name=daily_goal_minutes]')
    assert bool(html.select_one('.acct-rank a[href="/study/stats"]')) == study
    settings = BeautifulSoup(client.get('/study/settings').data, 'html.parser')
    assert bool(settings.select_one('#account-study-form')) == study
    assert settings.select_one('#telegram-section')
    if not study:
        assert client.get('/study/stats').status_code == 403
        assert client.post('/study/settings', data={'new_words_per_day': 12}).status_code == 403


def test_account_detail_sections(
    app: Flask, client: FlaskClient, db_session: Session, account_learner: User,
) -> None:
    report = Feedback(user_id=account_learner.id, category='question', message='Test account thread.')
    db_session.add(report)
    db_session.flush()
    with app.test_request_context():
        paths = {
            'auth.change_password': url_for('auth.change_password'),
            'auth.account_deletion': url_for('auth.account_deletion'),
            'feedback.thread_view': url_for('feedback.thread_view', feedback_id=report.id),
        }
    for endpoint, path in paths.items():
        page = client.get(path)
        assert page.status_code == 200
        html = BeautifulSoup(page.data, 'html.parser')
        assert len(html.select('main h1')) == 1
        assert not html.select('.acct-shell [style], .acct-shell style')
        section = 'feedback' if endpoint == 'feedback.thread_view' else 'profile'
        active = html.select_one('.acct-nav [aria-current=page]')
        assert active['data-account-section'] == section
        assert html.select_one('.acct-back')['href'] == active['href']


def test_shared_account_settings_save_without_study(
    client: FlaskClient, db_session: Session, account_learner: User,
) -> None:
    _study_access(db_session, account_learner, False)
    updates = (
        {'section': 'settings', 'timezone': 'Europe/London'},
        {'section': 'notifications', 'notify_email_reminders': 'on', 'notify_in_app_streaks': 'on'},
    )
    for fields in updates:
        result = client.post('/profile', data={**fields, 'return_to': 'settings'})
        assert result.status_code == 302
        assert urlsplit(result.location).path == '/study/settings'
        landing = client.get(result.location)
        assert landing.status_code == 200
        assert 'сохранен' in landing.get_data(as_text=True).lower()
    db_session.refresh(account_learner)
    assert account_learner.timezone == 'Europe/London'
    assert account_learner.notify_email_reminders is True
    assert account_learner.notify_in_app_streaks is True
    assert account_learner.notify_in_app_achievements is False

    safe_return = client.post('/profile', data={
        'section': 'settings', 'timezone': 'UTC', 'return_to': 'https://other.invalid/',
    })
    assert urlsplit(safe_return.location).path == '/profile'


def test_password_error_is_associated_with_its_field(client: FlaskClient, account_learner: User) -> None:
    response = client.post('/change-password', data={
        'current_password': 'wrong password', 'new_password': 'New valid password 43.',
        'confirm_password': 'New valid password 43.',
    })
    assert response.status_code == 200
    html = BeautifulSoup(response.data, 'html.parser')
    field = html.select_one('#current_password[aria-invalid=true]')
    message = html.find(id=field['aria-describedby'])
    assert message['role'] == 'alert'
    assert 'Текущий пароль неверен.' in message.get_text()


def test_study_settings_labels_and_srs_explanation(
    client: FlaskClient, db_session: Session, account_learner: User,
) -> None:
    _study_access(db_session, account_learner, True)
    response = client.get('/study/settings')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    for english_label in (
        'New Words Per Day', 'Reviews Per Day', 'Daily Reading Goal', 'Show Translations',
        'Show Examples', 'Play Audio', 'Show Hint After (seconds)', 'Save Settings',
    ):
        assert english_label not in html
    form = BeautifulSoup(html, 'html.parser').select_one('#account-study-form')
    for label in (
        'Новых слов в день', 'Повторений в день', 'Норма чтения', 'Показывать переводы',
        'Показывать примеры', 'Воспроизводить аудио', 'Подсказка через, секунд',
    ):
        assert label in form.get_text()
    assert form.select_one('[type=submit]')['value'] == 'Сохранить'
    assert 'методе интервального повторения' not in html
    assert 'Telegram-бот' in html


def test_stats_sessions_use_account_ui_and_localized_types(
    client: FlaskClient, db_session: Session, account_learner: User,
) -> None:
    from app.study.models import StudySession

    _study_access(db_session, account_learner, True)
    labels = {
        'cards': 'Карточки',
        'cards_linear_plan': 'Повторение по плану',
        'course_cards': 'Карточки курса',
        'quiz': 'Викторина',
        'quiz_linear_plan': 'Викторина по плану',
        'quiz_word_set': 'Викторина по набору',
        'matching': 'Подбор пар',
        'grammar': 'Грамматика',
        'archived_type': 'Учебная сессия',
    }
    db_session.add_all(
        StudySession(user_id=account_learner.id, session_type=kind, words_studied=3)
        for kind in labels
    )
    db_session.flush()

    response = client.get('/study/stats')
    assert response.status_code == 200
    html = BeautifulSoup(response.data, 'html.parser')
    account = html.select_one('.acct-content')
    assert account.select_one('.acct-card #stats-summary')
    assert account.select_one('#stats-srs-method')
    assert not account.select_one('#tg-banner, .stats-card__icon')
    assert 'Назад к изучению' not in html.select_one('.acct-header').get_text()
    table = account.select_one('[role=region][aria-labelledby=stats-sessions-title][tabindex="0"]')
    assert {node.get_text(strip=True) for node in table.select('tbody .acct-badge')} == set(labels.values())
    assert 'Изучено слов' in table.get_text()
    assert 'Продолжительность' in table.get_text()


def test_referrals_copy_and_footer_label(client: FlaskClient, account_learner: User) -> None:
    response = client.get('/referrals')
    assert response.status_code == 200
    html = BeautifulSoup(response.data, 'html.parser')
    assert html.select_one('#copy-referral-link').get_text(strip=True) == 'Копировать'
    assert not html.select_one('.acct-content .share-buttons [data-platform=copy]')
    menu = html.select_one('.acct-menu [data-account-section=feedback]')
    footer = html.select_one(f'.cabinet-footer__link[href="{menu["href"]}"]')
    assert footer.get_text(strip=True) == menu.get_text(strip=True) == 'Обращения'
