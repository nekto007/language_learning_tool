"""Language prefixes in public URLs: one URL is one language.

Russian lives at the root and keeps its URLs. Every other site locale gets a
path prefix (``/en/login``, ``/pt-br/privacy``) on the public pages whose whole
body is translated. On those pages the URL alone decides the language: the
unprefixed URL is Russian for every anonymous visitor, ``?lang=`` is a legacy
spelling answered with a 301 to the prefixed URL, and a browser that prefers
another language gets a dismissible suggestion instead of different content.

Pages whose body is Russian database content (grammar lab, dictionary, word,
contrast, the course catalog) have no prefixed versions; a prefixed URL for
them answers with a 301 to the root page.
"""
from urllib.parse import urlencode

from flask import Flask, Response, has_request_context, redirect, request, session, url_for
from flask.typing import ResponseReturnValue
from flask_babel import force_locale, gettext
from flask_login import current_user
from werkzeug.routing import BaseConverter

URL_LANG = 'url_lang'
_REQUEST_ATTR = '_llt_url_lang'
BANNER_COOKIE = 'llt_lang_banner'

# Message-catalog locale -> URL prefix (lowercase, as it appears in the URL).
PREFIX_BY_LOCALE = {
    'en': 'en', 'fr': 'fr', 'es': 'es', 'es_419': 'es-419', 'pt_BR': 'pt-br', 'pt_PT': 'pt-pt',
}
LOCALE_BY_PREFIX = {prefix: locale for locale, prefix in PREFIX_BY_LOCALE.items()}

# Public pages translated in full. Keep in sync with the hreflang block of public_base.html,
# which reads this set through the ``locale_prefixed_endpoints`` template global.
PREFIXED_ENDPOINTS = frozenset({
    'landing.index', 'auth.login', 'auth.register', 'auth.reset_request',
    'legal.privacy', 'legal.mobile_support',
})
# Endpoints that also answer under a prefix without being pages of their own.
_ROUTED_ENDPOINTS = PREFIXED_ENDPOINTS | {'legal.privacy_trailing_slash'}


class UrlLanguageConverter(BaseConverter):
    # Longest alternatives first so ``es-419`` is never read as ``es``.
    regex = '(?:es-419|pt-br|pt-pt|en|fr|es)'


def url_prefix() -> str | None:
    """The language prefix of the current request's URL, or None at the root."""
    if not has_request_context():
        return None
    if hasattr(request, _REQUEST_ATTR):
        return getattr(request, _REQUEST_ATTR)
    # Before url_value_preprocessors run (a bare test_request_context, early hooks) the value is still a view arg.
    return (request.view_args or {}).get(URL_LANG)


def url_locale() -> str | None:
    """The catalog locale the current URL names, or None for an unprefixed URL."""
    prefix = url_prefix()
    return LOCALE_BY_PREFIX.get(prefix) if prefix else None


def is_prefixable_page() -> bool:
    return has_request_context() and request.endpoint in PREFIXED_ENDPOINTS


def prefix_for_locale(locale: str) -> str | None:
    return PREFIX_BY_LOCALE.get(str(locale))


def _view_values() -> dict:
    return {key: value for key, value in (request.view_args or {}).items() if key != URL_LANG}


def _query_without_lang() -> str:
    query = [(key, value) for key, value in request.args.items(multi=True) if key != 'lang']
    return f'?{urlencode(query)}' if query else ''


def localized_url(locale: str, endpoint: str | None = None, keep_query: bool = True) -> str:
    """URL of the current public page (or ``endpoint``) in ``locale``, prefixed unless Russian."""
    endpoint = endpoint or request.endpoint
    values = _view_values() if endpoint == request.endpoint else {}
    path = url_for(endpoint, **values, **{URL_LANG: prefix_for_locale(locale)})
    return path + (_query_without_lang() if keep_query else '')


def language_suggestion() -> dict | None:
    """A pointer to the prefixed version when an anonymous visitor on a Russian root page prefers another language."""
    from app.utils.i18n import CATALOGS, browser_language, has_message_catalogue, language_code
    from app.web_i18n import WEB_LANGUAGES

    if not is_prefixable_page() or url_prefix() is not None:
        return None
    if getattr(current_user, 'is_authenticated', False) or request.cookies.get(BANNER_COOKIE) == 'off':
        return None
    code = language_code(session.get('lang') or '') or browser_language()
    if code is None or prefix_for_locale(CATALOGS[code]) is None or not has_message_catalogue(code):
        return None
    locale = CATALOGS[code]
    with force_locale(locale):
        text = gettext('Эта страница есть на вашем языке')
        close = gettext('Скрыть подсказку о языке')
    return {'url': localized_url(locale), 'text': text, 'close': close, 'lang': WEB_LANGUAGES[locale][0]}


def _drop_prefix(rest: str) -> ResponseReturnValue:
    """Pages without a translated version live only at the root."""
    target = '/' + rest.lstrip('/\\')
    query = request.query_string.decode('latin-1')
    return redirect(target + (f'?{query}' if query else ''), code=301)


def _redirect_lang_query() -> ResponseReturnValue | None:
    """``?lang=xx`` on a prefixable page is a legacy URL: send it to the URL that names the language."""
    from app.utils.i18n import CATALOGS, language_code

    if request.method not in ('GET', 'HEAD') or request.endpoint not in _ROUTED_ENDPOINTS:
        return None
    if 'lang' not in request.args:
        return None
    code = language_code(request.args.get('lang', ''))
    if code is None:
        prefix = url_prefix()
    else:
        prefix = prefix_for_locale(CATALOGS[code])
        if not getattr(current_user, 'is_authenticated', False):
            # An explicit choice, Russian included: registration and the language banner read it.
            session['lang'] = code
    path = url_for(request.endpoint, **_view_values(), **{URL_LANG: prefix})
    return redirect(path + _query_without_lang(), code=301)


def init_locale_urls(app: Flask) -> None:
    """Add prefixed rules for the translated public pages. Call after every blueprint is registered."""
    app.url_map.converters['url_lang'] = UrlLanguageConverter
    for rule in list(app.url_map.iter_rules()):
        if rule.endpoint in _ROUTED_ENDPOINTS:
            app.add_url_rule(
                f'/<url_lang:{URL_LANG}>{rule.rule}', endpoint=rule.endpoint, methods=rule.methods,
                strict_slashes=rule.strict_slashes, defaults=rule.defaults,
            )
    app.add_url_rule(f'/<url_lang:{URL_LANG}>/<path:rest>', endpoint='locale_drop_prefix',
                     view_func=_drop_prefix, methods=['GET'])

    @app.url_value_preprocessor
    def _pop_url_language(endpoint: str | None, values: dict | None) -> None:
        # Stored on the request, not on g: g outlives a request inside a pushed app context.
        setattr(request, _REQUEST_ATTR, (values or {}).pop(URL_LANG, None))

    @app.url_defaults
    def _keep_url_language(endpoint: str, values: dict) -> None:
        if endpoint not in _ROUTED_ENDPOINTS:
            return
        if URL_LANG in values:
            if values[URL_LANG] not in LOCALE_BY_PREFIX:
                values.pop(URL_LANG)
            return
        # Signed-in visitors navigate in their account language, so their links stay unprefixed
        # (after a successful sign-in on /en/login the redirect goes to the cabinet, not to /en/).
        if (prefix := url_prefix()) and not getattr(current_user, 'is_authenticated', False):
            values[URL_LANG] = prefix

    @app.after_request
    def _vary_root_pages(response: Response) -> Response:
        # The content of a root page never changes with the browser language, but its banner does.
        if url_prefix() is None and is_prefixable_page():
            response.vary.add('Accept-Language')
        return response

    app.before_request(_redirect_lang_query)
    app.jinja_env.globals.update(
        language_suggestion=language_suggestion,
        localized_url=localized_url,
        url_locale=url_locale,
        locale_prefixed_endpoints=PREFIXED_ENDPOINTS,
    )
