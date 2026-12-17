"""Language prefixes in public URLs: one URL is one language.

Russian is served at the root; every other site locale lives under a path prefix on
the fully translated public pages. ``?lang=`` on those pages is a legacy spelling that
301s to the prefixed URL, and a browser preference only produces a suggestion banner.
"""
import uuid
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree

import pytest
from bs4 import BeautifulSoup

from app.auth.models import User

SITE = 'https://llt-english.com'
# URL prefix -> <html lang> of the rendered page.
PREFIXES = {'en': 'en', 'fr': 'fr-FR', 'es': 'es-ES', 'es-419': 'es-419', 'pt-br': 'pt-BR', 'pt-pt': 'pt-PT'}
PAGES = ['/', '/login', '/register', '/reset_password', '/privacy', '/support/mobile']
ALL_TAGS = {'ru', *PREFIXES.values(), 'x-default'}


def get(client, path: str, **kwargs):
    # Flask-Babel caches the selected locale on the application context, so each request gets its own.
    with client.application.app_context():
        return client.get(path, **kwargs)


def page(response) -> BeautifulSoup:
    return BeautifulSoup(response.data, 'html.parser')


def prefixed(prefix: str, path: str) -> str:
    return f'/{prefix}{path}'


@pytest.mark.parametrize('prefix', PREFIXES)
@pytest.mark.parametrize('path', PAGES)
def test_each_prefixed_page_renders_in_its_language(client, db_session, prefix: str, path: str) -> None:
    response = get(client, prefixed(prefix, path))
    assert response.status_code == 200
    document = page(response)
    assert document.html['lang'] == PREFIXES[prefix]
    assert document.select_one('link[rel=canonical]')['href'] == SITE + prefixed(prefix, path)
    alternates = {link['hreflang']: link['href'] for link in document.select('link[rel=alternate][hreflang]')}
    assert set(alternates) == ALL_TAGS
    assert alternates['ru'] == alternates['x-default'] == SITE + path
    for other_prefix, tag in PREFIXES.items():
        assert alternates[tag] == SITE + prefixed(other_prefix, path)
    # Canonical and alternates never carry the legacy query parameter.
    assert all('?' not in href for href in alternates.values())


@pytest.mark.parametrize('path', PAGES)
def test_root_is_russian_whatever_the_browser_prefers(client, db_session, path: str) -> None:
    response = get(client, path, headers={'Accept-Language': 'fr-FR,fr;q=0.9,en;q=0.8'})
    assert response.status_code == 200
    document = page(response)
    assert document.html['lang'] == 'ru'
    assert document.select_one('link[rel=canonical]')['href'] == SITE + path


def test_root_stays_russian_after_visiting_another_language(client, db_session) -> None:
    assert page(get(client, '/en/login')).html['lang'] == 'en'
    root = page(get(client, '/login'))
    assert root.html['lang'] == 'ru'
    # The earlier choice turns into a pointer, not into different content.
    assert root.select_one('[data-language-banner] a')['href'] == '/en/login'


def test_banner_suggests_the_browser_language_in_that_language(client, db_session) -> None:
    document = page(get(client, '/privacy', headers={'Accept-Language': 'pt-BR,pt;q=0.9'}))
    banner = document.select_one('[data-language-banner]')
    assert banner is not None and banner['lang'] == 'pt-BR'
    link = banner.select_one('a')
    assert link['href'] == '/pt-br/privacy'
    assert link.get_text(strip=True) == 'Esta página está disponível em português'
    assert banner.select_one('[data-language-banner-close]')['aria-label'] == 'Ocultar a sugestão de idioma'


def test_banner_keeps_the_query_of_the_page(client, db_session) -> None:
    document = page(get(client, '/login?next=/learn/', headers={'Accept-Language': 'en'}))
    link = urlsplit(document.select_one('[data-language-banner] a')['href'])
    assert link.path == '/en/login'
    assert parse_qs(link.query) == {'next': ['/learn/']}


@pytest.mark.parametrize('headers', [{}, {'Accept-Language': 'ru-RU,ru;q=0.9,en;q=0.5'}, {'Accept-Language': 'ja-JP'}])
def test_no_banner_without_another_supported_language(client, db_session, headers: dict) -> None:
    assert page(get(client, '/', headers=headers)).select_one('[data-language-banner]') is None


def test_no_banner_on_prefixed_pages_or_after_dismissal(client, db_session) -> None:
    headers = {'Accept-Language': 'fr'}
    assert page(get(client, '/en/', headers=headers)).select_one('[data-language-banner]') is None
    client.set_cookie('llt_lang_banner', 'off')
    assert page(get(client, '/', headers=headers)).select_one('[data-language-banner]') is None


def test_no_banner_on_database_content_pages(client, db_session) -> None:
    document = page(get(client, '/dictionary', headers={'Accept-Language': 'en'}))
    assert document.select_one('[data-language-banner]') is None


@pytest.mark.parametrize(('source', 'target'), [
    ('/login?lang=en', '/en/login'),
    ('/?lang=fr', '/fr/'),
    ('/privacy?lang=pt-BR', '/pt-br/privacy'),
    ('/support/mobile?lang=es_419', '/es-419/support/mobile'),
    ('/register?lang=pt-PT&level=A1&entry=preview', '/pt-pt/register?level=A1&entry=preview'),
    ('/reset_password?lang=es', '/es/reset_password'),
    ('/?lang=ru', '/'),
    ('/en/login?lang=ru', '/login'),
    ('/en/login?lang=fr', '/fr/login'),
    ('/fr/privacy?lang=nonsense', '/fr/privacy'),
    ('/?lang=ru&utm_source=linkedin&utm_medium=social&utm_campaign=first_week',
     '/?utm_source=linkedin&utm_medium=social&utm_campaign=first_week'),
])
def test_legacy_lang_query_moves_permanently(client, db_session, source: str, target: str) -> None:
    response = get(client, source)
    assert response.status_code == 301
    assert response.location == target


def test_legacy_lang_query_keeps_a_safe_next_and_never_leaves_the_host(client, db_session) -> None:
    response = get(client, '/login?lang=en&next=https://evil.example/x')
    assert response.status_code == 301
    location = urlsplit(response.location)
    assert not location.netloc and location.path == '/en/login'
    assert parse_qs(location.query) == {'next': ['https://evil.example/x']}


def test_explicit_russian_choice_is_remembered_for_the_banner(client, db_session) -> None:
    headers = {'Accept-Language': 'en'}
    assert get(client, '/?lang=ru', headers=headers).status_code == 301
    assert page(get(client, '/', headers=headers)).select_one('[data-language-banner]') is None


def test_language_switcher_links_to_prefixed_urls(client, db_session) -> None:
    document = page(get(client, '/es/login?next=/learn/'))
    links = {a['hreflang']: urlsplit(a['href']) for a in document.select('[data-web-language-switch] a[hreflang]')}
    assert {tag: link.path for tag, link in links.items()} == {
        'ru': '/login', **{tag: f'/{prefix}/login' for prefix, tag in PREFIXES.items()},
    }
    # Russian lives at the root, so the explicit switch to it carries ?lang=ru to be remembered.
    assert parse_qs(links.pop('ru').query) == {'next': ['/learn/'], 'lang': ['ru']}
    assert all(parse_qs(link.query) == {'next': ['/learn/']} for link in links.values())
    assert document.select_one('[data-web-language-switch] [aria-current=true]')['hreflang'] == 'es-ES'


def test_switching_to_russian_is_remembered_for_registration(client, db_session, monkeypatch) -> None:
    from app.curriculum.models import ExplanationLocale

    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    db_session.flush()
    monkeypatch.setattr('app.curriculum.explanation_settings.starter_readiness', lambda code: (24, True))
    guest = client.application.test_client()
    french = page(get(guest, '/fr/register'))
    assert french.select_one('[name=explanation_locale] [selected]')['value'] == 'fr-FR'
    switch = french.select_one('[data-web-language-switch] a[hreflang=ru]')['href']
    redirected = get(guest, switch)
    assert redirected.status_code == 301 and urlsplit(redirected.location).path == '/register'
    russian = page(get(guest, '/register'))
    assert russian.html['lang'] == 'ru'
    selected = russian.select_one('[name=explanation_locale] [selected]')
    assert (selected['value'] if selected else 'ru') == 'ru'


def test_links_inside_a_prefixed_page_stay_in_its_language(client, db_session) -> None:
    document = page(get(client, '/fr/'))
    hrefs = {a['href'] for a in document.select('a[href]')}
    assert '/fr/login' in hrefs and '/fr/privacy' in hrefs
    assert not {href for href in hrefs if href.startswith(('/login', '/register', '/privacy'))}
    # Pages with Russian database content have no French version; their links stay at the root.
    assert '/grammar-lab/' in hrefs and '/dictionary' in hrefs
    login = page(get(client, '/fr/login'))
    assert login.select_one('form[method=POST]')['action'].startswith('/fr/login')
    assert login.select_one('a.auth-link[href^="/fr/reset_password"]') is not None


def test_login_and_register_work_under_a_prefix(client, db_session, test_user) -> None:
    with client.application.app_context():
        rejected = client.post('/en/login', data={'username_or_email': test_user.email, 'password': 'wrong-password'})
    assert rejected.status_code == 401
    assert page(rejected).html['lang'] == 'en'
    with client.application.app_context():
        accepted = client.post('/en/login', data={'username_or_email': test_user.email, 'password': 'testpass123'})
    assert accepted.status_code == 302
    assert not urlsplit(accepted.location).path.startswith('/en/')

    guest = client.application.test_client()
    token = uuid.uuid4().hex[:8]
    data = {'username': f'prefix_{token}', 'email': f'prefix_{token}@example.com',
            'password': 'Vivid-8-writer', 'password2': 'Vivid-8-writer'}
    with client.application.app_context():
        form = page(guest.get('/fr/register'))
        registered = guest.post(form.select_one('form[method=POST]')['action'], data=data)
    assert urlsplit(form.select_one('form[method=POST]')['action']).path == '/fr/register'
    assert registered.status_code == 302
    assert User.query.filter_by(email=data['email']).count() == 1


def test_signed_in_visitor_sees_the_url_language_on_prefixed_pages(authenticated_client, test_user, db_session) -> None:
    english = get(authenticated_client, '/en/privacy')
    root = get(authenticated_client, '/privacy')
    assert page(english).html['lang'] == 'en'
    # Signed-in navigation follows the account language: links leave the prefix behind.
    assert page(english).select_one('.public-footer a[href$="privacy"]')['href'] == '/privacy'
    # At the root the account's own language applies, as everywhere in the cabinet.
    assert page(root).html['lang'] == 'ru'
    with authenticated_client.application.app_context():
        assert authenticated_client.get('/en/login').status_code == 302


@pytest.mark.parametrize(('source', 'target'), [
    ('/en/dictionary', '/dictionary'),
    ('/fr/grammar-lab/topics?level=a1', '/grammar-lab/topics?level=a1'),
    ('/pt-br/courses/', '/courses/'),
    ('/es-419/dictionary/level/a1', '/dictionary/level/a1'),
    ('/en/streak/somebody', '/streak/somebody'),
])
def test_database_content_pages_have_no_prefixed_version(client, db_session, source: str, target: str) -> None:
    response = get(client, source)
    assert response.status_code == 301
    assert response.location == target


def test_prefix_redirect_never_leaves_the_host(client, db_session) -> None:
    for source in ('/en//evil.example/x', '/en/%2F%2Fevil.example', '/en/\\evil.example'):
        response = get(client, source)
        assert response.status_code in (301, 308, 404), source
        if response.status_code in (301, 308):
            location = response.location
            assert urlsplit(location).netloc in ('', 'localhost') and not location.startswith('//'), (source, location)


def test_database_content_pages_advertise_no_prefixed_alternates(client, db_session) -> None:
    for path in ('/dictionary', '/grammar-lab/topics', '/courses/'):
        document = page(get(client, path))
        assert not document.select('link[rel=alternate][hreflang]:not([hreflang=ru])'), path


def test_unknown_or_uppercase_prefixes_are_not_languages(client, db_session) -> None:
    assert get(client, '/de/login').status_code == 404
    assert get(client, '/EN/login').status_code == 404


def test_sitemap_lists_every_language_version_with_alternates(client, db_session) -> None:
    response = get(client, '/sitemap.xml')
    assert response.status_code == 200
    namespaces = {'s': 'http://www.sitemaps.org/schemas/sitemap/0.9', 'x': 'http://www.w3.org/1999/xhtml'}
    root = ElementTree.fromstring(response.data)
    entries = {url.findtext('s:loc', namespaces=namespaces): url for url in root.findall('s:url', namespaces)}
    origin = next(loc[:-1] for loc in entries if urlsplit(loc).path == '/')
    for path in ('/', '/privacy'):
        versions = {origin + path, *(origin + prefixed(prefix, path) for prefix in PREFIXES)}
        assert versions <= set(entries), path
        for loc in versions:
            links = {link.get('hreflang'): link.get('href')
                     for link in entries[loc].findall('x:link', namespaces)}
            assert set(links) == ALL_TAGS, loc
            assert links['ru'] == links['x-default'] == origin + path
            assert links['pt-BR'] == origin + prefixed('pt-br', path)
    assert not [loc for loc in entries if '/dictionary' in loc and loc.split('/')[3] in PREFIXES]


def test_robots_keep_prefixed_sign_in_pages_out(client) -> None:
    text = get(client, '/robots.txt').get_data(as_text=True)
    assert 'Disallow: /en/login?' in text and 'Disallow: /pt-br/register?' in text
