"""Website localization contract for the novice learner journey."""

import gettext
import json
import re
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from babel.messages.pofile import read_po
from bs4 import BeautifulSoup
from flask import render_template, render_template_string, url_for
from flask_babel import Domain, force_locale
from jinja2 import Environment, nodes

from app.auth.account_deletion import AccountDeletionRequest
from app.auth.models import User
from app.curriculum.models import ExplanationLocale, Lessons
from app.landing.previews import PREVIEWS
from app.notifications.models import Notification
from tests.books.test_routes import published_book  # noqa: F401
from tests.test_dashboard_badges_showcase import words_module_access  # noqa: F401
from tests.test_lesson_ux import level_and_module, vocabulary_lesson  # noqa: F401


TRANSLATIONS = Path(__file__).resolve().parents[1] / 'app' / 'translations'
TEMPLATES = TRANSLATIONS.parent / 'templates'
CYRILLIC = re.compile(r'[А-Яа-яЁё]')
PLACEHOLDER = re.compile(r'%\([a-zA-Z_]\w*\)[#0\- +.0-9]*[disfg]|\{[a-zA-Z_]\w*\}')
SCRIPTS = 'script, style'
TRANSLATABLE_ATTRS = {
    'aria-label', 'aria-description', 'alt', 'title', 'placeholder',
    'data-desc', 'data-description', 'data-label', 'data-explanation',
}
# The selectors are deliberately restricted to authored content or its name.
ALLOWLIST = {
    '.legal-page[lang=ru] p': 'Published Russian legal text, including inline links.',
    '.land-wod__translation, .land-wod__example': 'Dictionary content maintained separately.',
    '.word-translation, .word-russian, .vocab-translation': 'Authored translations in vocabulary lessons.',
    '[data-course-content]': 'Authored lesson material.',
    '[data-web-language-switch] [lang=ru]': 'Language switcher names each language in its own language.',
}


def route(client, path: str, language: str = 'fr', *, method: str = 'GET', **kwargs):
    # Flask-Babel caches the selected locale on the application context.
    # A separate context mirrors each real HTTP request in the test fixture.
    with client.application.app_context():
        # Translated public pages answer ?lang= with a 301 to their language-prefixed URL.
        return client.open(path, method=method, query_string={'lang': language},
                           follow_redirects=method == 'GET', **kwargs)


def assert_french(response, *, status: int = 200, exclude: tuple[str, ...] = ()) -> BeautifulSoup:
    assert response.status_code == status
    document = BeautifulSoup(response.data, 'html.parser')
    assert document.html['lang'].startswith('fr')
    for bridge in document.find_all('script', string=re.compile(r'window\.I18N = Object\.assign')):
        body = re.sub(r'\\u([0-9a-f]{4})', lambda value: chr(int(value[1], 16)), bridge.string)
        assert not CYRILLIC.search(body), CYRILLIC.search(body).group()
    for selector in (*ALLOWLIST, *exclude, SCRIPTS):
        for node in document.select(selector):
            node.decompose()
    remaining = [text for text in document.stripped_strings if CYRILLIC.search(text)]
    for node in document.find_all():
        attrs = TRANSLATABLE_ATTRS | ({'content'} if node.name == 'meta' else set())
        remaining.extend(str(node[key]) for key in attrs & node.attrs.keys() if CYRILLIC.search(str(node[key])))
    assert not remaining, remaining
    return document


@pytest.mark.parametrize('locale', ['en', 'fr', 'es', 'pt_BR'])
def test_base_catalogs_match_russian_ids_and_placeholders(locale: str) -> None:
    def read(code: str):
        with (TRANSLATIONS / code / 'LC_MESSAGES/messages.po').open('rb') as source:
            return read_po(source, locale=code)

    russian, other = read('ru'), read(locale)
    for entry in russian:
        if not entry.id:
            continue
        counterpart = other.get(entry.id, entry.context)
        assert counterpart is not None, entry.id
        source = entry.id if isinstance(entry.id, tuple) else (entry.id,)
        target = counterpart.string if isinstance(counterpart.string, tuple) else (counterpart.string,)
        assert all(target), entry.id
        for form, translated in enumerate(target):
            assert Counter(PLACEHOLDER.findall(translated)) == Counter(
                PLACEHOLDER.findall(source[min(form, len(source) - 1)])
            ), (entry.id, translated)


def test_template_translation_calls_use_literal_messages() -> None:
    env = Environment(extensions=['jinja2.ext.do', 'jinja2.ext.loopcontrols', 'jinja2.ext.i18n'])
    literal_arguments = {'_': 1, 'gettext': 1, 'lazy_gettext': 1,
                         'ngettext': 2, 'pgettext': 2, 'npgettext': 3}
    # Exceptions must identify the call site and document why the source must be dynamic.
    allowed_dynamic_calls: dict[tuple[str, int, str], str] = {}
    seen = set()
    for template in sorted(TEMPLATES.rglob('*.html')):
        parsed = env.parse(template.read_text(encoding='utf-8'), name=str(template))
        for call in parsed.find_all(nodes.Call):
            if not isinstance(call.node, nodes.Name) or call.node.name not in literal_arguments:
                continue
            required = literal_arguments[call.node.name]
            if len(call.args) < required or any(
                not isinstance(arg, nodes.Const) or not isinstance(arg.value, str) for arg in call.args[:required]
            ):
                seen.add((template.relative_to(TEMPLATES).as_posix(), call.lineno, call.node.name))
    assert not (unexpected := seen - allowed_dynamic_calls.keys()), sorted(unexpected)
    assert not (obsolete := allowed_dynamic_calls.keys() - seen), sorted(obsolete)


def test_lesson_templates_pass_untranslated_labels_to_lesson_text() -> None:
    env = Environment(extensions=['jinja2.ext.do', 'jinja2.ext.loopcontrols', 'jinja2.ext.i18n'])
    for template in sorted(TEMPLATES.rglob('*.html')):
        tree = env.parse(template.read_text(encoding='utf-8'), name=str(template))
        for call in tree.find_all(nodes.Call):
            if isinstance(call.node, nodes.Name) and call.node.name == 'lesson_text':
                assert len(call.args) == 3 and all(
                    isinstance(arg, nodes.Const) and isinstance(arg.value, str) for arg in call.args[1:]
                ), f'{template.relative_to(TEMPLATES)}:{call.lineno}'


@pytest.mark.parametrize(('lesson_locale', 'heading'), [
    ('fr-FR', 'Forme les paires'),
    ('ru', 'Подберите соответствия'),
])
def test_collocation_instruction_uses_the_lesson_language(app, lesson_locale: str, heading: str) -> None:
    lesson = SimpleNamespace(id=1, title='Meet and greet', explanation_locale=lesson_locale)
    with app.test_request_context(), force_locale('fr'):
        html = render_template('curriculum/lessons/collocation_pairs.html', lesson=lesson, course_practice=True)
    page = BeautifulSoup(html, 'html.parser')
    assert page.select_one('.cp-instruction-title').get_text(strip=True) == heading


def test_image_catalogs_compile_from_sources_alone(tmp_path: Path) -> None:
    root = TRANSLATIONS.parents[1]
    requirements = root / 'requirements.txt'
    assert re.search(r'^babel(?:[=<>!~]|\s*$)', requirements.read_text(), re.IGNORECASE | re.MULTILINE)
    _, copy_app, after_copy = (root / 'Dockerfile').read_text().partition('COPY app app/')
    assert copy_app and re.search(r'^RUN\s+pybabel compile -d app/translations\s*$', after_copy, re.MULTILINE)
    sources = list(TRANSLATIONS.glob('*/LC_MESSAGES/messages.po'))
    assert len(sources) == 7
    for source in sources:
        target = tmp_path / source.relative_to(TRANSLATIONS)
        target.parent.mkdir(parents=True)
        shutil.copyfile(source, target)
    assert not list(tmp_path.rglob('*.mo'))
    subprocess.run([sys.executable, '-m', 'babel.messages.frontend', 'compile', '-d', str(tmp_path)], check=True)
    assert len(list(tmp_path.rglob('messages.mo'))) == 7
    with (tmp_path / 'fr/LC_MESSAGES/messages.mo').open('rb') as compiled:
        assert gettext.GNUTranslations(compiled).gettext('Язык интерфейса') == 'Langue de l’interface'


@pytest.mark.parametrize(('regional', 'base'), [('es_419', 'es'), ('pt_PT', 'pt_BR')])
def test_compiled_region_catalogs_are_sparse_with_base_fallback(regional: str, base: str) -> None:
    def read(code: str) -> gettext.GNUTranslations:
        with (TRANSLATIONS / code / 'LC_MESSAGES/messages.mo').open('rb') as compiled:
            return gettext.GNUTranslations(compiled)

    overlay, parent = read(regional), read(base)
    assert overlay.gettext('Настройки обучения') == 'Настройки обучения'
    assert all(translation != parent._catalog[key] for key, translation in overlay._catalog.items() if key)
    overlay.add_fallback(parent)
    assert overlay.gettext('Настройки обучения') == parent.gettext('Настройки обучения')


@pytest.mark.parametrize(('regional', 'base'), [('es_419', 'es'), ('pt_PT', 'pt_BR')])
def test_http_regional_locale_inherits_base_catalog(client, regional: str, base: str) -> None:
    def message(locale: str, msgid: str) -> str:
        with (TRANSLATIONS / locale / 'LC_MESSAGES/messages.mo').open('rb') as compiled:
            return gettext.GNUTranslations(compiled).gettext(msgid)

    document = BeautifulSoup(route(client, '/login', regional).data, 'html.parser')
    assert document.html['lang'] == regional.replace('_', '-')
    assert document.select_one('[data-web-language-switch] summary').get_text(strip=True).startswith(
        message(base, 'Язык интерфейса')
    )
    reset_link = document.select_one(f'a.auth-link[href^="/{regional.lower().replace("_", "-")}/reset_password"]')
    assert reset_link.get_text(strip=True) == message(regional, 'Забыли пароль?')
    assert message(regional, 'Забыли пароль?') != message(base, 'Забыли пароль?')


@pytest.mark.parametrize(('language', 'zero'), [('pt-PT', 'palavras'), ('pt-BR', 'palavra')])
def test_portuguese_inherited_plural_uses_the_selected_regions_rule(app, language: str, zero: str) -> None:
    with app.app_context(), app.test_request_context(f'/{language.lower()}/login'):
        rendered = render_template_string(
            '{% for number in [0, 1, 2] %}{{ ngettext("слово", "слов", number) }} {% endfor %}'
        )
    assert rendered.split() == [zero, 'palavra', 'palavras']


def test_public_switcher_preserves_the_login_destination(client) -> None:
    with client.application.app_context():
        response = client.get('/login', query_string={'lang': 'ru', 'next': '/learn/?from=course'},
                              follow_redirects=True)
    assert response.request.path == '/login'
    document = BeautifulSoup(response.data, 'html.parser')
    switcher = document.select_one('[data-web-language-switch]')
    assert switcher.select_one('[aria-current=true]')['lang'] == 'ru'
    assert len(switcher.select('a[hreflang]')) == 7
    link = switcher.select_one('a[hreflang=fr-FR]')['href']
    assert urlsplit(link).path == '/fr/login'
    assert parse_qs(urlsplit(link).query) == {'next': ['/learn/?from=course']}
    with client.application.app_context():
        assert_french(client.get(link))


def test_browser_locale_and_switch_choice_only_suggest_a_version(client) -> None:
    # One URL is one language: the root stays Russian and points to the visitor's language instead.
    headers = {'Accept-Language': 'fr-FR,fr;q=0.9,en;q=0.4'}
    with client.application.app_context():
        document = BeautifulSoup(client.get('/login', headers=headers).data, 'html.parser')
    assert document.html['lang'] == 'ru'
    hint = document.select_one('[data-language-banner] a')
    assert hint['href'] == '/fr/login' and hint['hreflang'] == 'fr-FR'
    switch = document.select_one('[data-web-language-switch] a[hreflang=es-ES]')['href']
    assert switch == '/es/login'
    with client.application.app_context():
        selected = BeautifulSoup(client.get(switch, headers=headers).data, 'html.parser')
    assert selected.html['lang'] == 'es-ES'
    assert selected.select_one('[data-language-banner]') is None
    with client.application.app_context():
        persisted = BeautifulSoup(client.get('/login', headers=headers).data, 'html.parser')
    assert persisted.html['lang'] == 'ru'
    assert persisted.select_one('[data-language-banner] a')['href'] == '/es/login'


@pytest.mark.parametrize(('available', 'override', 'account_locale'), [
    (True, None, 'fr-FR'),
    (True, 'ru', 'ru'),
    (False, None, 'ru'),
])
def test_signup_prefers_guest_language_when_available(
    app, db_session, monkeypatch, available: bool, override: str | None, account_locale: str,
) -> None:
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    db_session.flush()
    monkeypatch.setattr('app.curriculum.explanation_settings.starter_readiness', lambda code: (24, available))
    client = app.test_client()
    headers = {'Accept-Language': 'ru'}
    with app.app_context():
        login = BeautifulSoup(client.get('/login', headers=headers).data, 'html.parser')
    switch = login.select_one('[data-web-language-switch] a[hreflang=fr-FR]')['href']
    with app.app_context():
        assert client.get(switch, headers=headers).status_code == 200
    with app.app_context():
        root_signup = BeautifulSoup(client.get('/register', headers=headers).data, 'html.parser')
    # The root page is Russian, but the guest's chosen language still preselects the explanations.
    assert root_signup.html['lang'] == 'ru'
    root_selected = root_signup.select_one('select[name=explanation_locale] option[selected]')
    assert (root_selected['value'] if root_selected else 'ru') == ('fr-FR' if available else 'ru')
    with app.app_context():
        response = client.get('/fr/register', headers=headers)
    assert response.status_code == 200
    page = BeautifulSoup(response.data, 'html.parser')
    assert page.html['lang'] == 'fr-FR'
    selected = page.select_one('select[name=explanation_locale] option[selected]')
    assert (selected['value'] if selected else 'ru') == ('fr-FR' if available else 'ru')

    data = {
        'username': 'locale_learner', 'email': 'new-locale-learner@example.com',
        'password': 'Vivid-8-writer', 'password2': 'Vivid-8-writer',
    }
    if selected or override:
        data['explanation_locale'] = override or selected['value']
    with app.app_context():
        registered = client.post('/fr/register', data=data, headers=headers)
    assert registered.status_code == 302
    assert User.query.filter_by(email=data['email']).one().explanation_locale == account_locale
    with app.app_context():
        profile = client.get('/profile', headers=headers)
    assert profile.status_code == 200
    assert BeautifulSoup(profile.data, 'html.parser').html['lang'] == account_locale


@pytest.mark.parametrize(('preferred', 'html_lang'), [
    ('ru-RU', 'ru'), ('en-GB', 'en'), ('fr-FR', 'fr-FR'), ('es-ES', 'es-ES'),
    ('es-419', 'es-419'), ('pt-BR', 'pt-BR'), ('pt-PT', 'pt-PT'),
])
def test_guest_browser_can_negotiate_each_supported_language(client, preferred: str, html_lang: str) -> None:
    headers = {'Accept-Language': f'ja-JP,{preferred};q=0.9,en;q=0.4'}
    with client.application.app_context():
        response = client.get('/login', headers=headers)
    assert response.status_code == 200
    document = BeautifulSoup(response.data, 'html.parser')
    assert document.html['lang'] == 'ru'
    hint = document.select_one('[data-language-banner] a')
    if html_lang == 'ru':
        assert hint is None
        return
    assert hint['hreflang'] == html_lang
    with client.application.app_context():
        localized = client.get(hint['href'], headers=headers)
    assert BeautifulSoup(localized.data, 'html.parser').html['lang'] == html_lang


@pytest.mark.parametrize('path', ['/', '/register', '/login', '/reset_password', '/privacy', '/support/mobile', '/placement'])
def test_french_public_pages(client, db_session, path: str) -> None:
    document = assert_french(route(client, path))
    assert document.select_one('meta[property="og:locale"]')['content'] == 'fr_FR'
    if path != '/placement':
        alternates = {a['hreflang']: a['href'] for a in document.select('link[hreflang]')}
        assert set(alternates) == {'ru', 'en', 'fr-FR', 'es-ES', 'es-419', 'pt-BR', 'pt-PT', 'x-default'}
        assert alternates['fr-FR'] == 'https://llt-english.com/fr' + path
        assert alternates['ru'] == alternates['x-default'] == 'https://llt-english.com' + path
        assert document.select_one('link[rel=canonical]')['href'] == alternates['fr-FR']


def test_french_placement_bridge_contains_all_skill_labels(client, db_session) -> None:
    response = route(client, '/placement')
    assert response.status_code == 200
    page = BeautifulSoup(response.data, 'html.parser')
    script = page.find('script', string=re.compile(r'placement_skill_labels'))
    assert script is not None
    labels = re.search(r'^\s*placement_skill_labels: (\{[^\n]+\}),$', script.string, re.MULTILINE)
    assert labels is not None
    assert json.loads(labels[1]) == {
        'grammar': 'Grammaire', 'vocabulary': 'Vocabulaire', 'reading': 'Lecture',
        'listening': 'Compréhension orale', 'writing': 'Expression écrite',
    }


def test_french_authentication_errors(client) -> None:
    response = route(client, '/fr/login', method='POST', data={
        'username_or_email': 'unknown@example.com', 'password': 'well-formed-password',
    })
    assert_french(response, status=401)
    assert 'Invalid email or password' not in response.get_data(as_text=True)


def test_french_reset_confirmation(client, test_user) -> None:
    from app.auth.routes import get_reset_token

    with client.application.test_request_context():
        token = get_reset_token(test_user.id)
    document = assert_french(route(client, f'/reset_password/{token}'))
    assert not document.select('link[hreflang]')


@pytest.fixture
def french_learner(authenticated_client, test_user, db_session):
    if db_session.get(ExplanationLocale, 'ru') is None:
        db_session.add(ExplanationLocale(code='ru', name='Русский', enabled=True))
        db_session.flush()
    french = db_session.get(ExplanationLocale, 'fr-FR')
    if french is None:
        db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True, fallback_locale='ru'))
    else:
        french.enabled = True
    db_session.flush()
    test_user.explanation_locale = 'fr-FR'
    db_session.commit()
    return authenticated_client


def test_cabinet_switch_uses_the_account_setting(french_learner, test_user, db_session, monkeypatch) -> None:
    # Course publication readiness is covered by the learner-locale tests.
    monkeypatch.setattr('app.curriculum.explanation_settings.starter_readiness', lambda code: (24, code == 'fr-FR'))
    test_user.explanation_locale = 'ru'
    db_session.commit()
    headers = {'Accept-Language': 'en'}
    with french_learner.application.app_context():
        profile = BeautifulSoup(french_learner.get('/profile', headers=headers).data, 'html.parser')
    assert profile.html['lang'] == 'ru'
    link = urlsplit(profile.select_one('[data-web-language-settings]')['href'])
    with french_learner.application.app_context():
        response = french_learner.get(link.path, headers=headers)
    assert response.status_code == 200
    settings = BeautifulSoup(response.data, 'html.parser')
    target = settings.find(id=link.fragment).find_parent('section')
    form = target.select_one('form[method=post]')
    assert form.select_one('select[name=explanation_locale] option[value=fr-FR]')
    with french_learner.application.app_context():
        changed = french_learner.post(form['action'], data={'explanation_locale': 'fr-FR'}, headers=headers)
    assert changed.status_code == 302
    db_session.refresh(test_user)
    assert test_user.explanation_locale == 'fr-FR'
    assert not urlsplit(changed.location).query
    with french_learner.application.app_context():
        redirected = french_learner.get(changed.location, headers=headers)
    assert_french(redirected, exclude=('.acct-select [value=ru]',))


def test_language_settings_link_follows_pending_deletion(authenticated_client, test_user, db_session) -> None:
    app = authenticated_client.application

    def page(path: str) -> BeautifulSoup:
        with app.app_context():
            response = authenticated_client.get(path)
        assert response.status_code == 200
        return BeautifulSoup(response.data, 'html.parser')

    selector = '[data-web-language-settings]'
    for path in ('/account-deletion', '/privacy'):
        assert page(path).select_one(selector)

    requested_at = datetime(2026, 12, 14)
    deletion = AccountDeletionRequest(
        user_id=test_user.id,
        requested_at=requested_at,
        earliest_deletion_at=requested_at + timedelta(days=7),
        latest_deletion_at=requested_at + timedelta(days=30),
    )
    db_session.add(deletion)
    db_session.flush()
    with app.app_context():
        blocked = authenticated_client.get('/study/settings')
    assert blocked.status_code == 302
    assert urlsplit(blocked.location).path == '/account-deletion'
    for path in ('/account-deletion', '/privacy'):
        document = page(path)
        assert not document.select('[data-web-language-settings], [data-web-language-switch]')

    deletion.status = 'cancelled'
    db_session.flush()
    assert page('/account-deletion').select_one(selector)
    assert page('/study/settings').select_one(selector)


def test_english_exam_lockout_displays_failed_attempts(authenticated_client, vocabulary_lesson) -> None:
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node is needed to exercise the exam player.')
    with authenticated_client.application.app_context(), force_locale('en'):
        response = authenticated_client.get(f'/learn/{vocabulary_lesson.id}/')
    assert response.status_code == 200
    document = BeautifulSoup(response.data, 'html.parser')
    bridge = document.find('script', string=re.compile(r'final_exam_attempts_locked_until'))
    assert bridge is not None
    asset = TRANSLATIONS.parent / 'static/js/final-exam.js'
    runner = """
        const window = { addEventListener() {} };
        const document = { documentElement: { lang: 'en' } };
        eval(require('node:fs').readFileSync(0, 'utf8'));
        eval(require('node:fs').readFileSync(process.argv[1], 'utf8'));
        console.log(window.LLTFinalExam({}).limitMessage('2030-01-02T15:40:00Z'));
    """
    result = subprocess.run([node, '-e', runner, str(asset)], input=bridge.string,
                            text=True, capture_output=True, check=True)
    assert result.stdout.startswith('You have three failed attempts in the last 24 hours. You can try again at ')
    assert 'Jan' in result.stdout


@pytest.mark.parametrize(('locale', 'title', 'draft', 'back'), [
    ('en', 'Drafts from previous versions', 'Draft', 'Back to decks'),
    ('fr', 'Brouillons des versions précédentes', 'Brouillon', 'Retour aux paquets de cartes'),
    ('es', 'Borradores de versiones anteriores', 'Borrador', 'Volver a los mazos'),
    ('pt_BR', 'Rascunhos de versões anteriores', 'Rascunho', 'Voltar aos baralhos'),
])
def test_lesson_players_localize_draft_archive_and_deck_return(
    authenticated_client, vocabulary_lesson, locale: str, title: str, draft: str, back: str,
) -> None:
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node is needed to exercise the lesson players.')
    with authenticated_client.application.app_context(), force_locale(locale):
        response = authenticated_client.get(f'/learn/{vocabulary_lesson.id}/')
    assert response.status_code == 200
    document = BeautifulSoup(response.data, 'html.parser')
    bridge = document.find('script', string=re.compile(r'final_exam_attempts_locked_until'))
    assert bridge is not None
    assets = TRANSLATIONS.parent / 'static/js'
    runner = """
        const fs = require('node:fs');
        const node = (tag, text, css) => ({
            tag, text, css, children: [],
            append(...items) { this.children.push(...items); },
            setAttribute() {},
            classList: { add() {} },
        });
        let deckReturn;
        const window = {
            addEventListener() {},
            LessonCompletion: { setActions(_, destination, back) { deckReturn = back; } },
        };
        globalThis.window = window;
        const document = { documentElement: { lang: process.argv[1] }, createTextNode: text => node('#text', text) };
        eval(fs.readFileSync(0, 'utf8'));
        eval(fs.readFileSync(process.argv[2], 'utf8'));
        const screen = node('main');
        const exam = window.LLTFinalExam({ root: {dataset: {}}, screen, node, button: label => node('button', label) });
        const rows = [{ prompt: 'Earlier question', answer: 'Earlier answer' }];
        exam.intro({ exam: { question_count: 1, passing_score: 70 } }, {archives: [rows, rows]});
        const archive = screen.children[0].children.find(el => el.css?.includes('exam-draft-archive'));
        const archiveLabels = archive.children.map(el => el.tag === 'summary' ? el.text : el.children[0].text);

        const Session = eval(fs.readFileSync(process.argv[3], 'utf8') + '\\nFlashcardSession');
        const session = Object.create(Session.prototype);
        session.config = { backUrl: '/study/', onCompleteUrl: '/study/my-decks/7/edit' };
        session._setCardResultActions({}, false);
        console.log(JSON.stringify({ archiveLabels, deckReturn }));
    """
    completed = subprocess.run(
        [node, '-e', runner, document.html['lang'], str(assets / 'final-exam.js'), str(assets / 'flashcard-session.js')],
        input=bridge.string, text=True, capture_output=True, check=True,
    )
    labels = json.loads(completed.stdout)
    assert labels['archiveLabels'] == [title, f'{draft} 1', f'{draft} 2']
    assert labels['deckReturn'] == {'href': '/study/', 'label': back}


@pytest.fixture
def render_final_exam(authenticated_client, vocabulary_lesson) -> Callable[[str, str], str]:
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node is needed to exercise the exam player.')
    runner = """
        const fs = require('node:fs');
        const node = (tag, text, css) => ({
            tag, text, css, children: [], dataset: {}, classList: {add() {}},
            append(...items) { this.children.push(...items); },
            replaceChildren(...items) { this.children = items; },
            setAttribute() {}, addEventListener() {},
            after(...items) { this.following = items; },
            querySelector() { return null; },
        });
        const document = {documentElement: {lang: process.argv[1]}, createTextNode: text => node('#text', text)};
        const window = {addEventListener() {}, LessonCompletion: {presentScore() {}, showReceipt() {}}};
        eval(fs.readFileSync(0, 'utf8'));
        eval(fs.readFileSync(process.argv[2], 'utf8'));

        function clonePanel() {
            const panel = node('section');
            const summary = node('div');
            summary.querySelector = () => node('p');
            const sections = {
                'h2': node('h2'), '[data-result-summary]': summary,
                '[data-result-review]': node('div'), '[data-result-xp]': node('div'),
            };
            panel.querySelector = selector => sections[selector];
            return panel;
        }
        const root = {dataset: {}, querySelector: () => ({content: {firstElementChild: {cloneNode: clonePanel}}})};
        const screen = node('main');
        const exam = window.LLTFinalExam({
            root, screen, node, button: label => node('button', label),
            controls: () => node('div'), presentActions() {},
        });
        const receipt = {passed: true, score: 100, correct_count: 5, total_count: 5,
            passing_score: 80, xp_awarded: 5, feedback: []};
    """

    def run(locale: str, scenario: str) -> str:
        with authenticated_client.application.app_context(), force_locale(locale):
            response = authenticated_client.get(f'/learn/{vocabulary_lesson.id}/')
        assert response.status_code == 200
        page = BeautifulSoup(response.data, 'html.parser')
        bridge = page.find('script', string=re.compile(r'final_exam_attempts_locked_until'))
        assert bridge is not None
        completed = subprocess.run(
            [node, '-e', runner + scenario, page.html['lang'], str(TRANSLATIONS.parent / 'static/js/final-exam.js')],
            input=bridge.string, text=True, capture_output=True, check=True,
        )
        return completed.stdout

    return run


@pytest.mark.parametrize(('locale', 'label'), [
    ('en', 'Passing score'),
    ('es', 'Puntuación para aprobar'),
])
def test_final_exam_identifies_passing_score_on_both_screens(render_final_exam, locale: str, label: str) -> None:
    scenario = """
        exam.intro({exam: {question_count: 5, passing_score: 80}}, {});
        const meters = screen.children[0].children.find(el => el.css === 'exam-meters');
        exam.result(receipt);
        const summary = screen.children[1].querySelector('[data-result-summary]');
        console.log(JSON.stringify({
            intro: meters.children[1].children.map(el => el.text),
            threshold: summary.children.find(el => el.css === 'exam-muted').text,
        }));
    """
    screen_copy = json.loads(render_final_exam(locale, scenario))
    percent, intro_label = screen_copy['intro']
    assert intro_label == label
    assert re.fullmatch(r'80\s*%', percent)
    assert re.fullmatch(re.escape(label) + r': 80\s*%\.', screen_copy['threshold'])


@pytest.mark.parametrize(('locale', 'passed', 'failed'), [
    ('en', 'Passed', 'Not passed yet'),
    ('fr', 'Réussi', 'Pas encore réussi'),
])
def test_final_exam_history_localizes_each_outcome(render_final_exam, locale: str, passed: str, failed: str) -> None:
    scenario = """
        exam.history({best_score: 100, last_score: 20, attempts: [
            {attempt_number: 1, passed: true, score: 100, correct_count: 5, total_count: 5},
            {attempt_number: 2, passed: false, score: 20, correct_count: 1, total_count: 5},
        ]});
        const rows = screen.children[0].children.filter(element => element.tag === 'article');
        console.log(JSON.stringify(rows.map(row => row.children[1].text)));
    """
    passed_row, failed_row = json.loads(render_final_exam(locale, scenario))
    assert passed_row.endswith(' · ' + passed)
    assert failed_row.endswith(' · ' + failed)


def test_final_exam_localizes_level_and_course_completion(render_final_exam) -> None:
    scenario = """
        for (const [kind, level] of [['level', 'A2'], ['course', 'C1'], ['module', 'B1']]) {
            exam.result({...receipt, navigation: {
                kind, level, title: 'Русский заголовок', description: 'Русское описание',
            }});
        }
        console.log(JSON.stringify(screen.children.map(panel => {
            const title = panel.querySelector('h2');
            return [title.textContent, title.following[0].text, panel.dataset.examMilestone ?? null];
        })));
    """
    assert json.loads(render_final_exam('en', scenario)) == [
        ['Level A2 completed!', 'You finished all the lessons in level A2.', 'level'],
        ['LLT course completed!', 'You finished all the lessons in the LLT English course.', 'course'],
        ['Final test passed!', 'You reached the required score.', None],
    ]


@pytest.mark.parametrize('path', ['/dashboard', '/profile', '/study/settings', '/change-password', '/feedback'])
def test_french_cabinet_pages(french_learner, words_module_access, vocabulary_lesson, path: str) -> None:
    assert_french(route(french_learner, path), exclude=(
        '.acct-select [value=ru]',  # The language preference displays the language's native name.
    ))


def test_french_onboarding(french_learner, test_user, db_session) -> None:
    test_user.onboarding_completed = False
    db_session.commit()
    assert_french(route(french_learner, '/onboarding'))


def test_french_feedback_thread(french_learner, test_user, db_session) -> None:
    from app.feedback.models import Feedback

    feedback = Feedback(user_id=test_user.id, category='question', message='Can I repeat a lesson?')
    db_session.add(feedback)
    db_session.flush()
    page = assert_french(route(french_learner, f'/feedback/{feedback.id}'))
    assert page.select_one('.acct-card h2').get_text(strip=True) == 'Question'
    assert page.select_one('.acct-card .acct-badge').get_text(strip=True) == 'Nouveau'


def test_french_feedback_api_error_preserves_code(french_learner) -> None:
    response = route(french_learner, '/api/feedback', method='POST', json={'category': 'question'})
    assert response.status_code == 400
    assert response.json['error'] == 'empty_message'
    assert response.json['message'] != 'message is required'
    assert not CYRILLIC.search(response.json['message'])


LESSON_CONTENT = {
    'vocabulary': {'words': [{'english': 'hello', 'russian': 'привет'}]},
    'card': {'words': [{'english': 'hello', 'russian': 'привет'}]},
    'pronunciation': {'words': [{'word': 'hello', 'english': 'hello', 'ipa': 'həˈləʊ'}]},
    'listening_quiz': {'exercises': [
        {'question': 'Which word do you hear?', 'options': ['Hi', 'Bye'], 'correct_answer': 'Hi'},
    ]},
    'reading': {'text': 'Hi, Anna!', 'questions': [
        {'question': 'Who is there?', 'options': ['Anna', 'Tom'], 'correct_answer': 'Anna'},
    ]},
    'dialogue_completion_quiz': {'exercises': [
        {'question': 'Hi! My name ___ Anna.', 'options': ['is', 'am'], 'correct_answer': 'is'},
    ]},
    'writing_prompt': {'prompt': 'Introduce yourself.', 'mode': 'free'},
    'final_test': {'questions': [
        {'question': 'Choose the answer.', 'type': 'multiple_choice', 'options': ['is', 'am'], 'correct_answer': 'is'},
    ]},
}


@pytest.mark.parametrize(('kind', 'content'), LESSON_CONTENT.items())
def test_french_a0_lesson_shell(authenticated_client, level_and_module, db_session, kind: str, content: dict) -> None:
    level, module = level_and_module
    level.code = 'A0'
    lesson = Lessons(title='First steps', type=kind, number=1, module_id=module.id, content=content)
    db_session.add(lesson)
    db_session.commit()
    with authenticated_client.application.test_request_context():
        path = url_for('learn.lesson_by_id', lesson_id=lesson.id)
    # Exercise the interface shell independently of publication of localized course content.
    with authenticated_client.application.app_context(), force_locale('fr'):
        response = authenticated_client.get(path)
    assert_french(response)
    assert 'First steps' in response.get_data(as_text=True)


def test_english_writing_checks_russian_fallback_items(authenticated_client, test_user, level_and_module, db_session) -> None:
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node is needed to exercise the writing checklist.')
    _, module = level_and_module
    checklist = [
        'Есть приветствие (Hello / Hi)',
        'Указано имя (My name is …)',
        'Указан возраст (I am … years old)',
        'Указана страна или город (I am from …)',
        'Указано, что вам нравится (I like …)',
    ]
    lesson = Lessons(title='Writing exercise', type='writing_prompt', number=1, module_id=module.id,
                     content={'prompt': 'Introduce yourself.', 'mode': 'free', 'checklist': checklist})
    db_session.add(lesson)
    if db_session.get(ExplanationLocale, 'en') is None:
        db_session.add(ExplanationLocale(code='en', name='English', enabled=True))
    db_session.flush()
    test_user.explanation_locale = 'en'
    db_session.commit()
    with authenticated_client.application.app_context():
        response = authenticated_client.get(f'/learn/{lesson.id}/')
    assert response.status_code == 200
    page = BeautifulSoup(response.data, 'html.parser')
    assert page.html['lang'] == 'en'
    assert 'I said hello' in page.select_one('#checklist').get_text()
    assert [el['value'] for el in page.select('.writing-prompt-checkbox')] == checklist
    script = page.find('script', string=re.compile(r'function _autoCheckChecklist'))
    assert script is not None
    auto_check = script.string.split('function _autoCheckChecklist', 1)[1]
    auto_check = 'function _autoCheckChecklist' + auto_check.split('function updateWritingProgress', 1)[0]
    runner = """
        const fields = JSON.parse(process.argv[1]).map((value, i) => ({
            value, checked: false, dataset: {}, getAttribute: () => i,
        }));
        const badges = fields.map(() => ({hidden: true}));
        const document = {
            querySelectorAll: () => fields,
            querySelector: selector => badges[Number(selector.match(/"([0-9]+)"/)[1])],
        };
        eval(require('node:fs').readFileSync(0, 'utf8') + `
            _autoCheckChecklist('Hello!');
            console.log(JSON.stringify(fields.map(field => field.checked)));
            _autoCheckChecklist('My name is Ada. 30 years old. From Paris. I like chess.');
            console.log(JSON.stringify(fields.map(field => field.checked)));
        `);
    """
    completed = subprocess.run(
        [node, '-e', runner, json.dumps(checklist)], input=auto_check,
        text=True, capture_output=True, check=True,
    )
    assert [json.loads(line) for line in completed.stdout.splitlines()] == [
        [True, False, False, False, False], [False, True, True, True, True],
    ]


@pytest.mark.parametrize('locale', ['ru', 'fr'])
def test_writing_renders_authored_checklist_literally(authenticated_client, level_and_module, db_session, locale: str) -> None:
    _, module = level_and_module
    checklist = ['Use 100% of the vocabulary.', 'Write %(x)s as text.', 'Include the literal %s.',
                 'Самопроверка', '<b>Keep markup literal</b>']
    lesson = Lessons(title='Writing exercise', type='writing_prompt', number=1, module_id=module.id,
                     content={'prompt': 'Introduce yourself.', 'mode': 'free', 'checklist': checklist})
    db_session.add(lesson)
    db_session.flush()
    with authenticated_client.application.app_context(), force_locale(locale):
        response = authenticated_client.get(f'/learn/{lesson.id}/')
    assert response.status_code == 200
    page = BeautifulSoup(response.data, 'html.parser')
    assert page.html['lang'] == {'ru': 'ru', 'fr': 'fr-FR'}[locale]
    assert [el.get_text(strip=True) for el in page.select('#checklist label > span')] == checklist
    assert [el['value'] for el in page.select('#checklist input')] == checklist


@pytest.mark.parametrize(('locale', 'streak', 'label'), [
    ('en', 1, 'day in a row'),
    ('en', 21, 'days in a row'),
    ('ru', 21, 'день подряд'),
    ('ru', 22, 'дня подряд'),
])
def test_day_secured_banner_uses_the_rendered_locales_plural_rule(app, locale: str, streak: int, label: str) -> None:
    with app.test_request_context(), force_locale(locale):
        html = render_template(
            'partials/_day_secured_banner.html',
            day_secured_banner={'streak': streak, 'today_xp': 10, 'slots_done': 1, 'slots_total': 1},
        )
    stats = BeautifulSoup(html, 'html.parser').select('.linear-plan__day-secured-banner-stat')
    assert stats[1].select_one('.linear-plan__day-secured-banner-stat-value').get_text(strip=True) == str(streak)
    caption = stats[1].select_one('.linear-plan__day-secured-banner-stat-label')
    assert ' '.join(caption.get_text().split()) == label


def test_french_notification_keeps_authored_text_and_formats_known_title(french_learner, test_user, db_session) -> None:
    user_text = '100% · %(x)s · %s'
    db_session.add_all([
        Notification(user_id=test_user.id, type='referral', title=f'{user_text} присоединился!'),
        Notification(user_id=test_user.id, type='feedback', title='Ответ на ваше обращение', message=user_text),
        Notification(user_id=test_user.id, type='feedback', title=user_text, message='Новое слово'),
    ])
    db_session.flush()
    with french_learner.application.app_context():
        response = french_learner.get('/api/notifications/list')
    assert response.status_code == 200
    titles = {row['title']: row['message'] for row in response.json['notifications']}
    assert f'{user_text} vient de nous rejoindre !' in titles
    assert titles['Réponse à ta demande'] == user_text
    assert titles[user_text] == 'Новое слово'


# Russian catalog entries already maintained by the project now ship in Docker.
# Allow changes only to these exact rendered labels on these routes.
RU_DOCKER_COPY_CHANGES = {
    '/login': (
        ['Username or Email', 'Password', 'Remember Me'],
        ['Имя пользователя или электронная почта', 'Пароль', 'Запомнить меня'],
    ),
    '/register': (
        ['Username', 'Email', 'Password', 'Confirm Password'],
        ['Имя пользователя', 'Электронная почта', 'Пароль', 'Подтвердите пароль'],
    ),
    '/profile': (['Email'], ['Электронная почта']),
    '/books?optimized=false': (
        [
            'Level:', 'All', 'Details', 'Read', 'Sort:', 'Title', 'Author', 'Level', 'Words',
            '[placeholder] Search by title or author...',
        ],
        [
            'Слова', 'Уровень:', 'Все', 'Подробности', 'Читать', 'Сортировка:', 'Название', 'Автор',
            'Уровень', '[placeholder] Поиск по названию или автору...',
        ],
    ),
    '/books/{book_id}?optimized=false': (
        [
            'Books', 'Added on January 01, 2026', 'Add New Words to Queue', 'No cover available',
            'Book Statistics', 'Book Information', 'Author', 'Level', 'Total Words', 'Unique Words',
            '0% learned', 'Word Status Breakdown', 'New', 'Learning', 'Mastered', 'Actions', 'Read Book',
            'View All Words', 'View New Words', 'View Learning Words', 'Most Frequent Words', 'View All',
            'No words found for this book.',
        ],
        [
            'Книги', 'Добавлено January 01, 2026', 'Добавить новые слова в очередь', 'Обложка отсутствует',
            'Статистика книги', 'Информация о книге', 'Автор', 'Уровень', 'Всего слов', 'Уникальных слов',
            '0% изучено', 'Распределение по статусам', 'Новые', 'Изучаемые', 'Выученные', 'Действия',
            'Читать книгу', 'Просмотреть все слова', 'Просмотреть новые слова',
            'Просмотреть изучаемые слова', 'Самые частые слова', 'Просмотреть все',
            'Не найдено слов для этой книги.',
        ],
    ),
    '/books/{book_id}/words?optimized=false': (
        [
            'Export to Anki', 'Export to Anki', 'Words from Published Book - English Learning App', 'Books',
            'Words', 'Words from "Published Book"', 'Status', 'All Statuses', 'New', 'Learning', 'Mastered',
            'Sort By', 'Frequency', 'Word', 'Level', 'Descending', 'Ascending', 'Apply Filters',
            'No words found matching your criteria. Try adjusting your filters.', 'Deck Name', 'Card Format',
            'Basic (Front: English, Back: Russian)', 'Reversed (Both directions)',
            'Cloze Deletion (from example sentences)', 'Include pronunciation audio',
            'Include example sentences', 'No words selected for export.', 'Cancel', 'Export',
        ],
        [
            'Экспорт в Anki', 'Экспорт в Anki',
            'Слова из Published Book - Приложение для изучения английского', 'Слова', 'Книги',
            'Слова из "Published Book"', 'Статус', 'Все статусы', 'Новые', 'Изучаемые', 'Выученные',
            'Сортировать по', 'Частота', 'Слово', 'Уровень', 'По убыванию', 'По возрастанию',
            'Применить фильтры',
            'Не найдено слов, соответствующих вашим критериям. Попробуйте изменить фильтры.',
            'Название колоды', 'Формат карточек', 'Базовый (Лицевая: английский, Обратная: русский)',
            'Двусторонние (Оба направления)', 'С пропусками (из примеров предложений)',
            'Включить аудио произношения', 'Включить примеры предложений', 'Не выбрано слов для экспорта.',
            'Отменить', 'Экспорт',
        ],
    ),
}


def test_russian_catalog_keeps_russian_source_labels() -> None:
    with (TRANSLATIONS / 'ru/LC_MESSAGES/messages.mo').open('rb') as compiled:
        catalog = gettext.GNUTranslations(compiled)
    for label in ('Тип', 'Время', 'мин', 'минут', 'Что вы услышали?', 'Неправильно'):
        assert catalog.gettext(label) == label


@pytest.mark.parametrize(('path', 'signed_in'), [
    ('/', False),
    ('/login', False),
    ('/register', False),
    ('/reset_password', False),
    ('/privacy', False),
    ('/support/mobile', False),
    ('/placement', False),
    ('/dashboard', True),
    ('/profile', True),
    ('/study/settings', True),
    ('/change-password', True),
    ('/feedback', True),
    ('/learn/', True),
    ('/learn/{lesson_id}/', True),
    ('/books', True),
    ('/books?optimized=false', True),
    ('/books/{book_id}', True),
    ('/books/{book_id}?optimized=false', True),
    ('/books/{book_id}/words', True),
    ('/books/{book_id}/words?optimized=false', True),
])
def test_docker_russian_catalog_changes_only_approved_copy(
    app, request, words_module_access, vocabulary_lesson, published_book, tmp_path, monkeypatch,
    path: str, signed_in: bool,
) -> None:
    monkeypatch.setattr('app.landing.routes.pick_preview', lambda: PREVIEWS[0])
    published_book.created_at = datetime(2026, 1, 1)
    client = request.getfixturevalue('authenticated_client') if signed_in else app.test_client()
    url = path.format(lesson_id=vocabulary_lesson.id, book_id=published_book.id)

    def page_copy(domain: Domain | None = None) -> Counter[str]:
        with app.app_context(), force_locale('ru'):
            if domain is not None:
                domain.as_default()
            response = client.get(url)
        assert response.status_code == 200
        document = BeautifulSoup(response.data, 'html.parser')
        assert document.html['lang'] == 'ru'
        for element in document.select(SCRIPTS):
            element.decompose()
        copy = Counter(' '.join(value.split()) for value in document.stripped_strings)
        for element in document.find_all():
            for name in TRANSLATABLE_ATTRS & element.attrs.keys():
                copy[f'[{name}] {element[name]}'] += 1
        return copy

    without_catalog = page_copy(Domain(translation_directories=[str(tmp_path)]))
    with_catalog = page_copy()
    expected_removed, expected_added = RU_DOCKER_COPY_CHANGES.get(path, ((), ()))
    changes = without_catalog - with_catalog, with_catalog - without_catalog
    assert changes == (Counter(expected_removed), Counter(expected_added)), changes
    if path == '/books?optimized=false':
        assert with_catalog['0 слов'] == 1
    if path == '/books/{book_id}?optimized=false':
        assert with_catalog['100 слов'] == 3
