"""The web reference for authored grammar alongside guided practice."""

import html
import re
from pathlib import Path
from typing import Any

import bleach
from flask import current_app, url_for
from markupsafe import Markup

def grammar_theory_text(value: Any) -> Markup:
    if not value:
        return Markup('')
    return Markup(bleach.clean(
        html.unescape(str(value)),
        tags=('p', 'br', 'b', 'strong', 'i', 'em', 'u', 'ul', 'ol', 'li', 'blockquote', 'code', 'pre', 'sub', 'sup'),
        attributes={},
        strip=True,
    ))


def guided_grammar_theory(content: Any, *, authored=False) -> dict[str, Any] | None:
    if not isinstance(content, dict):
        return None
    legacy = content.get('legacy_content')
    if not isinstance(legacy, dict):
        if not authored:
            return None
        legacy = content
    source = legacy.get('grammar_explanation')
    if not isinstance(source, dict):
        source = {**legacy, 'introduction': legacy.get('description') or legacy.get('introduction')}
    sections = [row for row in source.get('sections') or [] if isinstance(row, dict)]
    step_titles = {step.get('title') for step in content.get('learning_steps') or [] if isinstance(step, dict)}
    authored_titles = {row.get('subtitle') for row in sections}
    sections.extend(
        row for row in content.get('sections') or []
        if isinstance(row, dict) and row.get('subtitle')
        and row['subtitle'] not in authored_titles | step_titles
    )
    theory = {**source, 'sections': sections}
    if authored and content.get('audio_url'):
        theory['audio_url'] = content['audio_url']
    return theory


def grammar_audio_url(value: Any) -> str | None:
    from app.api.native_content import media_url

    if not isinstance(value, str) or len(value) > 4096:
        return None
    src = media_url(value)
    if not src or not src.startswith('/static/audio/'):
        return None
    filename = src.removeprefix('/static/audio/')
    if not re.fullmatch(r'(?:[\w-]+/)*[\w-][\w.-]*\.(?:mp3|ogg|wav|m4a|opus)', filename, re.IGNORECASE):
        return None
    root = (Path(current_app.static_folder) / 'audio').resolve()
    path = (root / filename).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return None
    return url_for('static', filename=f'audio/{filename}')
