"""The web reference for authored grammar alongside guided practice."""

import html
import re
from pathlib import Path
from typing import Any

import bleach
from flask import current_app, url_for
from markupsafe import Markup

from app.utils.audio import parse_audio_filename


def grammar_theory_text(value: Any) -> Markup:
    if not value:
        return Markup('')
    return Markup(bleach.clean(
        html.unescape(str(value)),
        tags=('p', 'br', 'b', 'strong', 'i', 'em', 'u', 'ul', 'ol', 'li', 'blockquote', 'code', 'pre', 'sub', 'sup'),
        attributes={},
        strip=True,
    ))


def guided_grammar_theory(content: Any) -> dict[str, Any] | None:
    if not isinstance(content, dict) or not isinstance(legacy := content.get('legacy_content'), dict):
        return None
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
    return {**source, 'sections': sections}


def grammar_audio_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    filename = parse_audio_filename(value)
    if not filename or not re.fullmatch(r'[\w-][\w.-]*\.(?:mp3|ogg|wav|m4a|opus)', filename, re.IGNORECASE):
        return None
    if not (Path(current_app.static_folder) / 'audio' / filename).is_file():
        return None
    return url_for('static', filename=f'audio/{filename}')
