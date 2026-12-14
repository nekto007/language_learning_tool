"""Website localization contract for the novice learner journey."""

import gettext
import re
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from babel.messages.pofile import read_po
from bs4 import BeautifulSoup
from flask import url_for
from flask_babel import force_locale

from app.curriculum.models import ExplanationLocale, Lessons
from app.utils import i18n as locale_backend
from tests.test_dashboard_badges_showcase import words_module_access  # noqa: F401
from tests.test_lesson_ux import level_and_module, vocabulary_lesson  # noqa: F401


TRANSLATIONS = Path(__file__).resolve().parents[1] / 'app' / 'translations'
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
needs_learner_locale_backend = pytest.mark.skipif(
    not hasattr(locale_backend, 'CATALOGS'),
    reason='Exercises the locale selector and Flask-Babel domain from the learner-locales branch.',
)


def route(client, path: str, language: str = 'fr', *, method: str = 'GET', **kwargs):
    # Flask-Babel caches the selected locale on the application context.
    # A separate context mirrors each real HTTP request in the test fixture.
    with client.application.app_context():
        return client.open(path, method=method, query_string={'lang': language}, **kwargs)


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


@needs_learner_locale_backend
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
    reset_link = document.select_one('a.auth-link[href^="/reset_password"]')
    assert reset_link.get_text(strip=True) == message(regional, 'Забыли пароль?')
    assert message(regional, 'Забыли пароль?') != message(base, 'Забыли пароль?')


def test_public_switcher_preserves_the_login_destination(client) -> None:
    with client.application.app_context():
        response = client.get('/login', query_string={'lang': 'ru', 'next': '/learn/?from=course'})
    document = BeautifulSoup(response.data, 'html.parser')
    switcher = document.select_one('[data-web-language-switch]')
    assert switcher.select_one('[aria-current=true]')['lang'] == 'ru'
    assert len(switcher.select('a[hreflang]')) == 7
    link = switcher.select_one('a[hreflang=fr-FR]')['href']
    assert urlsplit(link).path == '/login'
    assert parse_qs(urlsplit(link).query) == {'lang': ['fr'], 'next': ['/learn/?from=course']}
    with client.application.app_context():
        assert_french(client.get(link))


@needs_learner_locale_backend
def test_browser_locale_and_switch_override_persist_without_query(client) -> None:
    headers = {'Accept-Language': 'fr-FR,fr;q=0.9,en;q=0.4'}
    with client.application.app_context():
        document = assert_french(client.get('/login', headers=headers))
    switch = document.select_one('[data-web-language-switch] a[hreflang=es-ES]')['href']
    with client.application.app_context():
        selected = BeautifulSoup(client.get(switch, headers=headers).data, 'html.parser')
    assert selected.html['lang'] == 'es-ES'
    with client.application.app_context():
        persisted = BeautifulSoup(client.get('/login', headers=headers).data, 'html.parser')
    assert persisted.html['lang'] == 'es-ES'


@pytest.mark.parametrize('path', ['/', '/register', '/login', '/reset_password', '/privacy', '/support/mobile', '/placement'])
def test_french_public_pages(client, path: str) -> None:
    document = assert_french(route(client, path))
    assert document.select_one('meta[property="og:locale"]')['content'] == 'fr_FR'
    if path != '/placement':
        alternates = {a['hreflang']: a['href'] for a in document.select('link[hreflang]')}
        assert set(alternates) == {'ru', 'en', 'fr-FR', 'es-ES', 'es-419', 'pt-BR', 'pt-PT', 'x-default'}
        assert alternates['fr-FR'].endswith('?lang=fr')
        assert document.select_one('link[rel=canonical]')['href'] == alternates['fr-FR']


def test_french_authentication_errors(client) -> None:
    response = route(client, '/login', method='POST', data={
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
    # The merged language track also uses this preference for authenticated
    # requests. The explicit query still exercises the standalone web selector.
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


def test_cabinet_switch_uses_the_account_setting(french_learner, test_user, db_session) -> None:
    profile = assert_french(route(french_learner, '/profile'))
    link = urlsplit(profile.select_one('[data-web-language-settings]')['href'])
    with french_learner.application.app_context():
        response = french_learner.get(link.path, query_string={'lang': 'fr'})
    settings = assert_french(response, exclude=('.acct-select [value=ru]',))
    target = settings.find(id=link.fragment).find_parent('section')
    form = target.select_one('form[method=post]')
    assert form.select_one('select[name=explanation_locale] option[selected]')['value'] == 'fr-FR'
    with french_learner.application.app_context():
        changed = french_learner.post(form['action'], data={'explanation_locale': 'ru'})
    assert changed.status_code == 302
    db_session.refresh(test_user)
    assert test_user.explanation_locale == 'ru'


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
    assert_french(route(french_learner, f'/feedback/{feedback.id}'))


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
def test_french_a0_lesson_shell(french_learner, level_and_module, db_session, kind: str, content: dict) -> None:
    level, module = level_and_module
    level.code = 'A0'
    lesson = Lessons(title='First steps', type=kind, number=1, module_id=module.id, content=content)
    db_session.add(lesson)
    db_session.commit()
    with french_learner.application.test_request_context():
        path = url_for('learn.lesson_by_id', lesson_id=lesson.id)
    response = route(french_learner, path)
    assert_french(response)
    assert 'First steps' in response.get_data(as_text=True)
