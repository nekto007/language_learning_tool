from collections.abc import Iterator
from pathlib import Path

from babel import support
from flask import Flask, g, has_request_context, request, session
from flask_babel import Babel, Domain, get_babel, get_locale as babel_locale
from flask_login import current_user
from werkzeug.utils import cached_property

CATALOGS = {
    'ru': 'ru', 'en': 'en', 'fr-FR': 'fr', 'es-ES': 'es',
    'es-419': 'es_419', 'pt-BR': 'pt_BR', 'pt-PT': 'pt_PT',
}
_LANGUAGE_DEFAULTS = {'fr': 'fr-FR', 'es': 'es-ES', 'pt': 'pt-BR'}
_LANGUAGE_ALIASES = {code.lower(): code for code in CATALOGS} | _LANGUAGE_DEFAULTS
_REGIONAL_CATALOGS = {'es_419': 'es', 'pt_PT': 'pt_BR'}


def language_code(value: str) -> str | None:
    return _LANGUAGE_ALIASES.get(value.replace('_', '-').lower())


def browser_language() -> str | None:
    for tag, quality in request.accept_languages:
        if quality > 0 and (code := language_code(tag) or language_code(tag.split('-')[0])):
            return code
    return None


def get_locale() -> str | None:
    if not has_request_context():
        return None
    from app.utils.locale_urls import is_prefixable_page, url_locale

    authenticated = getattr(current_user, 'is_authenticated', False)
    # On translated public pages the URL decides: /en/login is English for everyone,
    # /login is Russian for every anonymous visitor (no Accept-Language or session switching).
    if locale := url_locale():
        if not authenticated:
            session['lang'] = next(code for code, catalog in CATALOGS.items() if catalog == locale)
        return locale
    if is_prefixable_page() and not authenticated:
        return 'ru'
    if authenticated:
        code = getattr(current_user, 'explanation_locale', None)
        return CATALOGS.get(code, 'ru') if isinstance(code, str) else 'ru'

    if code := language_code(request.args.get('lang', '')):
        session['lang'] = code
        return CATALOGS[code]
    code = language_code(session.get('lang') or '') or browser_language()
    return CATALOGS[code] if code else 'ru'


def has_message_catalogue(code: str) -> bool:
    """Check that the configured gettext domain can load this exact locale."""
    locale = CATALOGS.get(code)
    if locale is None:
        return False
    domain = get_babel().instance.domain_instance
    catalogues = (locale, _REGIONAL_CATALOGS[locale]) if locale in _REGIONAL_CATALOGS else (locale,)
    return all(domain.has_catalogue(catalogue) for catalogue in catalogues)


class RegionalDomain(Domain):
    def _installed_catalogues(self, locale: str) -> Iterator[support.Translations]:
        for index, directory in enumerate(self.translation_directories):
            domain = self.domain[0] if len(self.domain) == 1 else self.domain[index]
            path = Path(directory) / locale / 'LC_MESSAGES' / f'{domain}.mo'
            try:
                with path.open('rb') as stream:
                    yield support.Translations(stream, domain)
            except FileNotFoundError:
                continue

    def has_catalogue(self, locale: str) -> bool:
        from struct import error as InvalidCatalogue

        try:
            return next(self._installed_catalogues(locale), None) is not None
        except (OSError, EOFError, ValueError, InvalidCatalogue):
            return False

    def _catalogue(self, locale: str) -> support.Translations:
        translations = support.Translations()
        for catalogue in self._installed_catalogues(locale):
            translations.merge(catalogue)
            translations.plural = catalogue.plural
        return translations

    def get_translations(self) -> support.NullTranslations:
        locale = str(babel_locale())
        base = _REGIONAL_CATALOGS.get(locale)
        if base is None:
            return super().get_translations()
        key = (locale, self.domain[0])
        if key not in self.cache:
            # Load the exact catalogues. gettext's generic pt fallback must
            # not take priority over pt-BR when pt-PT lacks a string.
            messages = self._catalogue(base)
            regional = self._catalogue(locale)
            # The two variants share form indices. Select the form using the
            # regional rule even when its wording comes from the base catalog.
            messages.merge(regional)
            messages.plural = regional.plural
            self.cache[key] = messages
        return self.cache[key]


class LearnerBabel(Babel):
    @cached_property
    def domain_instance(self) -> RegionalDomain:
        return RegionalDomain(domain=self.domain)


def init_babel(app: Flask) -> None:
    LearnerBabel(app, locale_selector=get_locale)

    @app.before_request
    def before_request() -> None:
        g.locale = get_locale()
