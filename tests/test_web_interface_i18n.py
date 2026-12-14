"""Website localization contract for the novice learner journey."""

import gettext
import re
from collections import Counter
from pathlib import Path

import pytest
from babel.messages.pofile import read_po
from bs4 import BeautifulSoup
from flask import url_for

from app.curriculum.models import ExplanationLocale, Lessons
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
}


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
