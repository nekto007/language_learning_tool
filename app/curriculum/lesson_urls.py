"""Translate saved course lesson links to the current web entry point."""

import re
from urllib.parse import parse_qsl, urlencode, urlsplit

_LEGACY_LESSON_PATH = re.compile(
    r'/curriculum/lesson/([0-9]+)(?:/(vocabulary|matching|card|grammar|quiz|text|'
    r'listening_quiz|listening-immersion|dictation|audio-fill-blank|translation|'
    r'sentence-correction|writing-prompt|sentence-completion|collocation-matching|'
    r'shadow-reading|pronunciation|idiom|final_test(?:/results)?))?/?'
)


def canonical_lesson_url(url: str) -> str:
    """Preserve query parameters and fragments on recognized local page URLs."""
    if not url.startswith('/') or url.startswith('//'):
        return url

    parts = urlsplit(url)
    if match := _LEGACY_LESSON_PATH.fullmatch(parts.path):
        query = parts.query
        if match[2] == 'final_test/results':
            query = 'lesson_result=1' + ('&' + query if query else '')
        lesson_id = match[1].lstrip('0') or '0'
        return parts._replace(path=f'/learn/{lesson_id}/', query=query).geturl()
    return url


def canonical_plan_url(url: str) -> str:
    """Normalize frozen lesson URLs and Grammar Lab’s return to the final."""
    if url.startswith('/grammar-lab/') and 'return_url=' in url:
        parts = urlsplit(url)
        params = parse_qsl(parts.query, keep_blank_values=True)
        updated = [(key, canonical_lesson_url(value) if key == 'return_url' else value)
                   for key, value in params]
        if updated != params:
            return parts._replace(query=urlencode(updated, safe='/')).geturl()
    return canonical_lesson_url(url)
