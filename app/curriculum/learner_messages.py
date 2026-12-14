"""Localized messages for course access and review failures."""

from collections.abc import Callable

from flask_babel import lazy_gettext

def _russian_messages(_: Callable[[str], object]) -> tuple[object, ...]:
    return (
        _('Этот урок пока недоступен на вашем языке.'),
        _('Уроки этого уровня ещё переводятся на ваш язык.'),
        _('Начните с A0. Тест определения уровня пока доступен только на русском.'),
        _('Начать A0'),
        _('Разбор временно недоступен.'),
        _('Продолжить на другом языке'),
    )


_CATALOG_MESSAGES = _russian_messages(lazy_gettext)


_MESSAGES = {
    # Access, onboarding, review failure, and language switch
    'ru': _russian_messages(str),
    'en': (
        'This lesson isn’t available in your language yet.',
        'Lessons at this level are still being translated into your language.',
        'Start at A0. The placement test is currently available only in Russian.',
        'Start A0', 'Feedback is temporarily unavailable.', 'Continue in another language',
    ),
    'fr': (
        'Cette leçon n’est pas encore disponible dans votre langue.',
        'Les leçons de ce niveau sont en cours de traduction dans votre langue.',
        'Commencez au niveau A0. Le test de niveau est actuellement disponible en russe uniquement.',
        'Commencer le niveau A0', 'Le retour sur votre réponse est temporairement indisponible.',
        'Continuer dans une autre langue',
    ),
    'es': (
        'Esta lección todavía no está disponible en tu idioma.',
        'Las lecciones de este nivel se están traduciendo a tu idioma.',
        'Empieza en A0. La prueba de nivel solo está disponible en ruso por ahora.',
        'Empezar A0', 'La revisión no está disponible en este momento.', 'Continuar en otro idioma',
    ),
    'pt-BR': (
        'Esta lição ainda não está disponível no seu idioma.',
        'As lições deste nível ainda estão sendo traduzidas para o seu idioma.',
        'Comece no A0. O teste de nível está disponível apenas em russo por enquanto.',
        'Começar o A0', 'O feedback está temporariamente indisponível.', 'Continuar em outro idioma',
    ),
    'pt-PT': (
        'Esta lição ainda não está disponível no seu idioma.',
        'As lições deste nível ainda estão a ser traduzidas para o seu idioma.',
        'Comece pelo A0. De momento, o teste de nível só está disponível em russo.',
        'Começar o A0', 'O feedback está temporariamente indisponível.', 'Continuar noutro idioma',
    ),
}

AI_LANGUAGES = {
    'ru': 'по-русски', 'en': 'на простом английском', 'fr-FR': 'на простом французском (Франция)',
    'es-ES': 'на простом испанском (Испания)', 'es-419': 'на простом испанском (Латинская Америка)',
    'pt-BR': 'на простом португальском (Бразилия)', 'pt-PT': 'на простом португальском (Португалия)',
}


def _message(locale: str, index: int) -> str:
    strings = _MESSAGES.get(locale) or _MESSAGES.get(locale.split('-')[0], _MESSAGES['en'])
    translated = str(_CATALOG_MESSAGES[index])
    return translated if translated != _MESSAGES['ru'][index] else str(strings[index])


def lesson_unavailable_message(locale: str) -> str:
    return _message(locale, 0)


def level_unavailable_message(locale: str) -> str:
    return _message(locale, 1)


def starter_message(locale: str) -> str:
    return _message(locale, 2)


def starter_action(locale: str) -> str:
    return _message(locale, 3)


def review_unavailable(locale: str) -> str:
    # Called by background jobs whose request language may be unrelated.
    strings = _MESSAGES.get(locale) or _MESSAGES.get(locale.split('-')[0], _MESSAGES['en'])
    return str(strings[4])


def switch_language_message(locale: str) -> str:
    return _message(locale, 5)
