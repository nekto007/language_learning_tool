"""Public (logged-out) pages render without Russian interface text in every site locale.

Database content (grammar theory, dictionary entries, authored scenes) is Russian by
design and is represented in the fixtures by the DB_CONTENT token, which the check
ignores. Everything else on the page, including metadata, structured data, the
window.I18N bridge and the static scripts these pages load, must be translated.
"""

import html
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from app.achievements.models import StreakEvent
from app.admin.site_settings import set_site_setting
from app.auth.models import User
from app.grammar_lab.models import GrammarTopic
from app.words.models import CollectionWords, WordContrast
from app.words.routes import encode_word_slug
from tests.support_dates import study_today
from tests.test_certificates import _complete, level_with_lessons  # noqa: F401

CYRILLIC = re.compile(r'[А-Яа-яЁё]')
# Russian database content in fixtures (and the language switcher's own name for Russian); the translatable chrome around it is what is under test.
DB_CONTENT = 'ДБКОНТЕНТ'
DB_TOKEN = re.compile(DB_CONTENT + r'\w*|Русский')
# Language tags as the site's ?lang= switch and the <html lang> attribute spell them.
LOCALES = ['en', 'fr-FR', 'es-ES', 'pt-BR', 'es-419', 'pt-PT']
STATIC_JS = Path(__file__).resolve().parents[1] / 'app' / 'static' / 'js'


def remaining_cyrillic(markup: str) -> list[str]:
    """Every Cyrillic run left in the response, wherever it sits (text, attributes, JSON-LD, scripts)."""
    markup = re.sub(r'<!--.*?-->', '', markup, flags=re.DOTALL)
    markup = re.sub(r'\\u([0-9a-fA-F]{4})', lambda match: chr(int(match[1], 16)), markup)
    markup = DB_TOKEN.sub('', html.unescape(markup))
    return sorted(set(re.findall(r'[^<>]{0,30}[А-Яа-яЁё]+[^<>]{0,30}', markup)))


def fetch(client, path: str, locale: str, **kwargs):
    # Flask-Babel caches the selected locale on the application context, so each request gets its own.
    with client.application.app_context():
        separator = '&' if '?' in path else '?'
        # Translated pages answer ?lang= with a 301 to their language-prefixed URL.
        follow = kwargs.get('method', 'GET') == 'GET'
        return client.open(f'{path}{separator}lang={locale}', follow_redirects=follow, **kwargs)


def suffix() -> str:
    return uuid.uuid4().hex[:6]


@pytest.fixture
def public_user(db_session):
    token = suffix()
    user = User(username=f'pub_{token}', email=f'pub_{token}@test.com', active=True,
                email_unsubscribe_token=f'unsub-{token}-{uuid.uuid4().hex}')
    user.set_password('test')
    db_session.add(user)
    db_session.flush()
    today = study_today()
    for offset in range(5):
        db_session.add(StreakEvent(user_id=user.id, event_type='earned_daily', coins_delta=1,
                                   event_date=today - timedelta(days=offset)))
    db_session.commit()
    return user


@pytest.fixture
def grammar_pages(db_session):
    token = suffix()
    topics = [
        GrammarTopic(
            slug=f'i18n-topic-{n}-{token}', title=f'Present Simple {n} {token}',
            title_ru=f'{DB_CONTENT} {n}', level='A1', order=950 + n, estimated_time=15, difficulty=2,
            content={
                'introduction': f'{DB_CONTENT}',
                'sections': [{
                    'subtitle': f'{DB_CONTENT}', 'description': f'{DB_CONTENT}',
                    'table': [{'pronoun': 'I', 'form': 'work', 'example': 'I work.',
                               'translation': f'{DB_CONTENT}'}],
                }],
                'important_notes': [f'{DB_CONTENT}'],
                'common_mistakes': [{'wrong': 'He work', 'correct': 'He works',
                                     'explanation': f'{DB_CONTENT}'}],
                'summary': {'title': f'{DB_CONTENT}',
                            'table': [{'form': 'works', 'example': 'He works.'}]},
            },
        )
        for n in range(3)
    ]
    db_session.add_all(topics)
    db_session.commit()
    return topics


@pytest.fixture
def dictionary(db_session):
    token = suffix()
    words = [
        CollectionWords(english_word=f'wordcheck{n} {token}', russian_word=f'{DB_CONTENT}{n}', item_type='word',
                        level='A1', ipa_transcription='wɜːd', frequency_band=1 + n % 3,
                        frequency_rank=10 + n, synonyms=['synonym'], antonyms=[])
        for n in range(8)
    ]
    db_session.add_all(words)
    db_session.flush()
    low, high = sorted((words[0].id, words[1].id))
    row = WordContrast(word_a_id=low, word_b_id=high, note_ru=f'<b>{DB_CONTENT}</b>')
    db_session.add(row)
    db_session.commit()
    return words, row


def contrast_path(row: WordContrast) -> str:
    return f'/contrast/{encode_word_slug(row.word_a.english_word)}/{encode_word_slug(row.word_b.english_word)}'


def clothing_scene(topic: str) -> dict:
    return {
        'title': f'{DB_CONTENT} {topic}', 'task': f'{DB_CONTENT} task', 'opening': 'Can I help you?',
        'hint': 'May I try it?', 'clarification': 'Sorry?', 'offer': 'Do you want it?',
        'color_reply': 'Blue.', 'other_color_reply': 'Red.', 'accept_label': 'Take it',
        'accept_reply': 'Great.', 'try_reply': 'Try it.', 'decline_label': 'Leave it',
        'decline_reply': 'Fine.', 'accepted': ['May I move up in size?', 'Another size, please.'],
    }


@pytest.fixture
def clothing(db_session):
    from app.landing.rehearsal_content import _KEY

    set_site_setting(_KEY, json.dumps({'jacket': clothing_scene('jacket'), 'shoes': clothing_scene('shoes')}))
    db_session.commit()


def public_paths(public_user, grammar_pages, dictionary, level_with_lessons) -> dict[str, str]:  # noqa: F811
    words, contrast = dictionary
    level, _, lessons = level_with_lessons
    return {
        'grammar_index': '/grammar-lab/',
        'grammar_topics': '/grammar-lab/topics',
        'grammar_level': '/grammar-lab/topics/a1',
        'grammar_empty_level': '/grammar-lab/topics/c1',
        'grammar_topic': f'/grammar-lab/topic/{grammar_pages[0].slug}',
        'dictionary': '/dictionary',
        'dictionary_letter': '/dictionary/letter/w',
        'dictionary_level': '/dictionary/level/a1',
        'dictionary_search': '/dictionary?q=wordcheck',
        'dictionary_empty': '/dictionary?q=nothing-matches-this',
        'word': f'/dictionary/{encode_word_slug(words[0].english_word)}',
        'contrast': contrast_path(contrast),
        'streak': f'/streak/{public_user.username}',
        'profile': f'/u/{public_user.username}',
        'certificate': f'/u/{public_user.username}/certificate/{level.code}',
        'unsubscribe_confirm': f'/unsubscribe?token={public_user.email_unsubscribe_token}',
        'unsubscribe_error': '/unsubscribe',
        'unsubscribe_done': '/unsubscribe?token=unknown-token',
        'clothing': '/rehearsal/clothing/',
        'privacy': '/privacy',
        'support': '/support/mobile',
    }


@pytest.mark.parametrize('locale', LOCALES)
def test_public_pages_have_no_russian_interface_text(
    client, db_session, public_user, grammar_pages, dictionary, level_with_lessons, clothing, locale: str,  # noqa: F811
) -> None:
    _complete(db_session, public_user.id, level_with_lessons[2])
    failures: dict[str, list[str]] = {}
    for name, path in public_paths(public_user, grammar_pages, dictionary, level_with_lessons).items():
        response = fetch(client, path, locale)
        assert response.status_code in (200, 400), (name, response.status_code)
        document = BeautifulSoup(response.data, 'html.parser')
        assert document.html['lang'] == locale, name
        if leftovers := remaining_cyrillic(response.get_data(as_text=True)):
            failures[name] = leftovers
    assert not failures, failures


def test_unsubscribe_post_page_is_translated(client, db_session, public_user) -> None:
    for locale in ('en', 'fr-FR'):
        user = User.query.get(public_user.id)
        user.email_unsubscribe_token = f'again-{locale}-{uuid.uuid4().hex}'
        user.email_opted_out = False
        db_session.commit()
        response = fetch(client, '/unsubscribe', locale, method='POST',
                         data={'token': user.email_unsubscribe_token})
        assert response.status_code == 200
        assert not remaining_cyrillic(response.get_data(as_text=True))
        assert public_user.email in response.get_data(as_text=True)


def test_rehearsal_waiting_and_complete_views_are_translated(client, db_session, clothing) -> None:
    from app.landing import rehearsal

    with client.application.app_context():
        for locale in ('en', 'es-ES'):
            for finished in (1, 2):
                progress = {'owner': 'guest', 'edition': None,
                            'finished': [{'at': int(datetime.now(timezone.utc).timestamp()), 'hint': True,
                                          'misunderstood': False, 'asked_repeat': False, 'quick_choice': True,
                                          'outcome': 'accept', 'edition': None}] * finished}
                with client.application.test_request_context('/rehearsal/clothing/', query_string={'lang': locale}):
                    from flask import render_template

                    scene = clothing_scene('x')
                    page = render_template(
                        'rehearsal/clothing.html', scene=scene, seller='Hi', repeat='', entry='', state='x',
                        progress={**progress, 'stage': 'write', 'hint': False}, waiting=finished == 1,
                        complete=finished == 2, comparable=finished == 2, status=200)
                assert not remaining_cyrillic(page), (locale, finished)
    assert rehearsal  # module imported: routes registered


def test_streak_and_profile_meta_use_the_requested_language(client, public_user) -> None:
    streak = BeautifulSoup(fetch(client, f'/streak/{public_user.username}', 'en').data, 'html.parser')
    assert 'streak of 5 days' in streak.select_one('meta[name=description]')['content']
    assert '5-day streak' in streak.title.string
    profile = BeautifulSoup(fetch(client, f'/u/{public_user.username}', 'fr-FR').data, 'html.parser')
    assert 'niveau' in profile.select_one('meta[name=description]')['content']


def test_privacy_policy_translations_point_to_the_authoritative_russian_text(client) -> None:
    for locale in ('en', 'fr-FR', 'es-ES', 'pt-BR', 'es-419', 'pt-PT'):
        document = BeautifulSoup(fetch(client, '/privacy', locale).data, 'html.parser')
        notice = document.select_one('.legal-page__notice')
        assert notice is not None, locale
        assert notice.a['href'] == '/privacy', locale
        # The Google API disclosure is required verbatim in English on every version.
        assert document.select_one('.legal-page p[lang=en]') is not None
    russian = BeautifulSoup(fetch(client, '/privacy', 'ru').data, 'html.parser')
    assert russian.select_one('.legal-page__notice') is None
    assert 'Дата последнего обновления: 23 ноября 2026 г.' in russian.get_text()


def test_database_content_pages_advertise_no_language_alternates(
    client, public_user, grammar_pages, dictionary, level_with_lessons,  # noqa: F811
) -> None:
    paths = public_paths(public_user, grammar_pages, dictionary, level_with_lessons)
    for name in ('grammar_index', 'grammar_topics', 'grammar_topic', 'dictionary', 'word', 'contrast'):
        document = BeautifulSoup(fetch(client, paths[name], 'fr-FR').data, 'html.parser')
        assert {link['hreflang'] for link in document.select('link[rel=alternate][hreflang]')} <= {'ru'}, name
        assert '?lang=' not in document.select_one('link[rel=canonical]')['href'], name


@pytest.mark.parametrize('script', ['words/word-check.js', 'grammar/topic-detail.js', 'rehearsal.js'])
def test_scripts_of_public_pages_hold_no_interface_text(script: str) -> None:
    assert not CYRILLIC.findall((STATIC_JS / script).read_text(encoding='utf-8'))


TEMPLATES = Path(__file__).resolve().parents[1] / 'app' / 'templates'


@pytest.mark.parametrize('locale', ['ru', *LOCALES])
def test_paginated_dictionary_search_renders_in_every_locale(client, db_session, locale: str) -> None:
    token = f'pagecheck{suffix()}'
    db_session.add_all([
        CollectionWords(english_word=f'{token} {n}', russian_word=f'{DB_CONTENT}{n}', item_type='word',
                        level='A1', frequency_rank=1000 + n)
        for n in range(50)
    ])
    db_session.commit()
    for path in (f'/dictionary?q={token}', f'/dictionary?q={token}&page=2',
                 f'/dictionary/letter/p?level=a1&q={token}'):
        response = fetch(client, path, locale)
        assert response.status_code == 200, (path, locale)


def test_templates_never_assign_to_the_gettext_underscore() -> None:
    offenders = [
        f'{path.relative_to(TEMPLATES)}:{number}'
        for path in TEMPLATES.rglob('*.html')
        for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1)
        if re.search(r'\{%-?\s*set\s+_\s*=', line)
    ]
    assert not offenders, offenders
