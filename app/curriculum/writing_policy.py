"""Shared requirements for a new course writing submission."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.web_i18n import N_


DEFAULT_CHECKLIST = (
    N_('Использовал(а) новые слова'),
    N_('Структура предложений правильная'),
    N_('Нет пропущенных артиклей'),
    N_('Нет ошибок во временах'),
)
_ENGLISH_CHECKLIST = (
    'I used new words',
    'I checked the sentence structure',
    'I checked for missing articles',
    'I checked the verb tenses',
)
MAX_WRITING_LENGTH = 20_000
_MODE = 'constructions'
_BLANK = re.compile(r'_{3,}|\[[^\[\]\n]+\]|\.{3}|…')
_JS_REGEX_SPECIAL = re.compile(r'([.*+?^${}()|\[\]\\])')


def _normalized(text: str) -> str:
    return ' '.join(text.lower().replace('’', "'").replace('‘', "'").replace('ʼ', "'").replace('…', '...').split())


def _literal(text: str) -> str:
    return _JS_REGEX_SPECIAL.sub(r'\\\1', _normalized(text))


def _left_anchor(text: str) -> str:
    boundary = r'(?:^|[^a-z0-9_])' if re.match(r'[a-z0-9_]', _normalized(text)) else ''
    return boundary + _literal(text)


def _right_anchor(text: str) -> str:
    boundary = r'(?![a-z0-9_])' if re.search(r'[a-z0-9_]$', _normalized(text)) else ''
    return _literal(text) + boundary


def _nonnegative(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _strings(value: object) -> tuple[str, ...]:
    return tuple(s for s in value if isinstance(s, str) and s.strip()) if isinstance(value, (list, tuple)) else ()


def _phrase(variant: str) -> str:
    normalized = re.sub(r"\bcan not\b", 'cannot', _normalized(variant))
    if not re.fullmatch(r"[a-z0-9]+(?:[' ][a-z0-9]+)*", normalized):
        return ''
    return r"(?:^|[^a-z0-9'])" + _literal(normalized) + r"(?![a-z0-9']|-[a-z0-9])"


def _template_patterns(template: object) -> tuple[str, ...]:
    if not isinstance(template, str):
        return ()
    blanks = list(_BLANK.finditer(template))
    edges = [0, *(pos for blank in blanks for pos in blank.span()), len(template)]
    literals = [template[start:end] for start, end in zip(edges[::2], edges[1::2], strict=True)]
    patterns = set()
    for i, blank in enumerate(blanks):
        left = ' '.join(re.split(r'[.!?\n]', literals[i])[-1].split()[-4:])
        right = ' '.join(re.split(r'[.!?\n]', literals[i + 1])[0].split()[:4])
        if not re.search(r'[a-zA-Z0-9]', left):
            left = ''
        if not re.search(r'[a-zA-Z0-9]', right):
            right = ''
        value = blank.group()
        mark = r'_{3,}' if value.startswith('_') else _literal(value)
        ellipsis = value in ('...', '…')
        if left and right and ellipsis:
            patterns.add(_left_anchor(left) + r' *' + mark + r' *' + _right_anchor(right))
        if left and (not ellipsis or len(left.split()) >= 3):
            patterns.add(_left_anchor(left) + r' *' + mark)
        if right and (not ellipsis or len(right.split()) >= 3):
            patterns.add(mark + r' *' + _right_anchor(right))
        if not left and not right and value.startswith('['):
            patterns.add(mark)
        if ellipsis and left and not right and len(left.split()) < 3:
            context = [part.strip() for part in literals[max(0, i - 4):i] if re.search(r'[a-zA-Z]', part)]
            if context and len(' '.join(context + [left]).split()) >= 4:
                context_pattern = r'.{0,180}?'.join([_left_anchor(context[0]), *map(_literal, context[1:] + [left])])
                patterns.add(context_pattern + r' *' + mark)
    return tuple(sorted(patterns))


def _construction_groups(content: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    rows = content.get('required_constructions')
    if content.get('writing_mode') != _MODE or not isinstance(rows, list) or not rows:
        return ()
    groups = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(label := row.get('label'), str) or not label.strip():
            return ()
        variants = _strings(row.get('variants'))
        if not variants or not all(patterns := tuple(map(_phrase, variants))):
            return ()
        groups.append({'label': label, 'variants': variants, 'patterns': patterns})
    return tuple(groups)


def writing_counts(text: str) -> tuple[int, int]:
    return len(text.split()), sum(bool(part.strip()) for part in re.split(r'[.!?]+', text))


@dataclass(frozen=True)
class WritingPolicy:
    min_words: int
    min_sentences: int
    checklist: tuple[str, ...]
    template_patterns: tuple[str, ...]
    constructions: tuple[dict[str, Any], ...]
    targets: tuple[str, ...]

    @classmethod
    def from_content(cls, content: dict[str, Any], *, words_required: bool, locale: str = 'ru') -> WritingPolicy:
        words = content.get('min_words')
        sentences = _nonnegative(content.get('min_sentences'))
        # A word-only task retains its authored minimum at every level.
        word_floor = _nonnegative(words) if words_required or not sentences else 0
        if words_required and words is None and not sentences:
            word_floor = 50
        return cls(
            min_words=word_floor,
            min_sentences=sentences,
            checklist=_strings(content.get('checklist')) or (_ENGLISH_CHECKLIST if locale != 'ru' else DEFAULT_CHECKLIST),
            template_patterns=_template_patterns(content.get('template')),
            constructions=_construction_groups(content),
            targets=_strings(content.get('target_phrases')),
        )

    @property
    def construction_labels(self) -> tuple[str, ...]:
        """Human-readable names of the required constructions, safe for clients."""
        return tuple(group['label'] for group in self.constructions)

    def construction_status(self, value: object) -> list[dict[str, Any]]:
        """Report each required construction as satisfied or not, by label only.

        The accepted variants and their patterns are the answer key; callers
        that answer a browser or an app get the labels and booleans, never the
        phrase lists.
        """
        text = value[:MAX_WRITING_LENGTH].strip() if isinstance(value, str) else ''
        phrase_text = re.sub(r"\bcan not\b", 'cannot', _normalized(text))
        return [
            {'label': group['label'],
             'satisfied': any(re.search(pattern, phrase_text) for pattern in group['patterns'])}
            for group in self.constructions
        ]

    def evaluate(self, value: object, checked_items: object) -> dict[str, Any]:
        text = value[:MAX_WRITING_LENGTH].strip() if isinstance(value, str) else ''
        words, sentences = writing_counts(text)
        normal = _normalized(text)
        phrase_text = re.sub(r"\bcan not\b", 'cannot', normal)
        unfinished = any(re.search(pattern, normal) for pattern in self.template_patterns)
        missing = [group['label'] for group in self.construction_status(text) if not group['satisfied']]
        matched = [target for target in self.targets
                   if (pattern := _phrase(target)) and re.search(pattern, phrase_text)]
        checked = sorted(set(_strings(checked_items)).intersection(self.checklist))
        return {
            'completed': bool(text and words >= self.min_words and sentences >= self.min_sentences
                              and not unfinished and not missing),
            'response_text': text,
            'word_count': words,
            'sentence_count': sentences,
            'meets_min_words': words >= self.min_words,
            'meets_min_sentences': sentences >= self.min_sentences,
            'template_unfinished': unfinished,
            'missing_constructions': missing,
            'checked_items': checked,
            'checked_count': len(checked),
            'checklist_min': 0,
            'checklist_completed': len(checked) == len(set(self.checklist)),
            'target_phrases_required': bool(self.constructions),
            'target_phrases_met': not missing,
            'matched_target_phrases': matched,
        }
