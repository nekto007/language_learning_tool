"""Public values and validation for the account's web reader settings."""

OPTIONS = {
    'font': {'serif', 'sans'},
    'spacing': {'normal', 'relaxed', 'compact'},
    'width': {'normal', 'narrow', 'wide'},
    'theme': {'light', 'sepia', 'dark', None},
}
DEFAULTS = {'size': 18, 'font': 'sans', 'spacing': 'normal', 'width': 'normal',
            'theme': None, 'highlight_words': True}


def validate_reader_preferences(value: object) -> dict | None:
    if not isinstance(value, dict) or set(value) != DEFAULTS.keys():
        return None
    if type(value['size']) is not int or not 16 <= value['size'] <= 30:
        return None
    if type(value['highlight_words']) is not bool:
        return None
    for name, options in OPTIONS.items():
        candidate = value[name]
        if (candidate is not None and not isinstance(candidate, str)) or candidate not in options:
            return None
    return value


def reader_preferences_document(stored: dict | None) -> dict:
    return stored if stored is not None else {'version': 0, 'values': DEFAULTS}
