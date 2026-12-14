from pathlib import Path

from babel import support
from flask import Flask, g, has_request_context, request, session
from flask_babel import Babel, Domain, get_locale as babel_locale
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
    if getattr(current_user, 'is_authenticated', False):
        code = getattr(current_user, 'explanation_locale', None)
        return CATALOGS.get(code, 'ru') if isinstance(code, str) else 'ru'

    if code := language_code(request.args.get('lang', '')):
        session['lang'] = code
        return CATALOGS[code]
    code = language_code(session.get('lang') or '') or browser_language()
    return CATALOGS.get(code)


class RegionalDomain(Domain):
    def _catalogue(self, locale: str) -> support.Translations:
        translations = support.Translations()
        for index, directory in enumerate(self.translation_directories):
            domain = self.domain[0] if len(self.domain) == 1 else self.domain[index]
            path = Path(directory) / locale / 'LC_MESSAGES' / f'{domain}.mo'
            try:
                with path.open('rb') as stream:
                    catalogue = support.Translations(stream, domain)
            except FileNotFoundError:
                continue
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
            regional = self._catalogue(locale)
            regional.add_fallback(self._catalogue(base))
            self.cache[key] = regional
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
