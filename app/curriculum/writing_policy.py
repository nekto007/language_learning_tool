"""Shared requirements for a new course writing submission."""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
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


# An hour a time variant may end with. Digits are any number.
_HOUR_WORDS = frozenset({
    'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten', 'eleven', 'twelve',
})
# Minutes after an hour: ``8:30``/``8.45`` (``:00`` is the hour itself), ``eight thirty``, ``eight o five``.
# A number word after the hour is a quantity, not minutes, when a counted noun
# follows it directly: «at eight five days a week», «at nine twenty people
# arrived». Structurally that is a plural (a word ending in -s that is not one
# of the common function words or adverbs ending in -s), one of the irregular
# plurals below, or ``per`` / ``a``/``an`` + a period.
_S_ENDING_NOT_PLURAL = (
    'is', 'was', 'has', 'as', 'his', 'hers', 'its', 'this', 'thus', 'us', 'yes', 'plus', 'less', 'unless',
    'always', 'sometimes', 'perhaps', 'besides', 'towards', 'afterwards', 'whereas', 'across', 'nevertheless',
    'regardless', 'nowadays', 'anyways',
)
_COUNTED = (r" (?:(?!(?:" + '|'.join(_S_ENDING_NOT_PLURAL) + r")(?![a-z0-9']))[a-z]+s"
            r"|people|children|men|women|per|(?:a|an) (?:day|week|month|year|fortnight))(?![a-z0-9'])")
_UNITS = r"(?:one|two|three|four|five|six|seven|eight|nine)"
_MINUTES_AFTER = (r"(?![:.](?!00(?![0-9]))[0-9]"
                  r"| (?:five|ten|fifteen)(?![a-z0-9'])(?!" + _COUNTED + r")"
                  # twenty / twenty five / twenty-five: the whole number is checked for a counted noun after it.
                  r"| (?:twenty|thirty|forty|fifty)[ -]" + _UNITS + r"(?![a-z0-9'])(?!" + _COUNTED + r")"
                  r"| (?:twenty|thirty|forty|fifty)(?![ -]" + _UNITS + r"(?![a-z0-9']))(?![a-z0-9'])(?!"
                  + _COUNTED + r")"
                  r"| oh? " + _UNITS + r"(?![a-z0-9']))")
# Inside one sentence a comma, semicolon or colon between words does not
# break a variant. It is folded into one marker rather than a space, so the
# guards that need words to be adjacent (minutes after an hour) still see the
# pause: «at eight, five minutes before» is not «eight five». A separator
# inside a number (8:30, 1,000) stays as written.
_CLAUSE_MARK = re.compile(r" ?(?:(?<![0-9])[,;:]|[,;:](?![0-9])) ?")
_PAUSE = '\x1f'
# Between two words of a variant: a space, a hyphen (eight-hour) or a pause.
_WORD_GAP = '(?: |-|\x1f+)'
# A sentence ends at . ! ? before a space or the end, except after a short
# abbreviation (Mr., Ms., a.m.), which would otherwise cut a sentence in two.
_SENTENCE_END = re.compile(
    r"(?<!\bmr)(?<!\bmrs)(?<!\bms)(?<!\bdr)(?<!\bst)(?<!\ba\.m)(?<!\bp\.m)(?<!\be\.g)(?<!\bi\.e)"
    r"[.!?]+(?= |$)"
)


def _phrase_words(variant: str) -> str:
    """The comparable word sequence of an authored variant, or '' when it is not one.

    A hyphen between two letters or digits is a space here, so
    ``eight-hour shift`` is the variant ``eight hour shift``.
    """
    normalized = re.sub(r"\bcan not\b", 'cannot', _normalized(variant))
    normalized = re.sub(r'(?<=[a-z0-9])-(?=[a-z0-9])', ' ', normalized)
    return normalized if re.fullmatch(r"[a-z0-9]+(?:[' ][a-z0-9]+)*", normalized) else ''


def _phrase(variant: str) -> str:
    words = _phrase_words(variant)
    if not words:
        return ''
    # A space of the variant also matches a hyphen (eight-hour) or a clause pause of the text.
    body = _WORD_GAP.join(map(_literal, words.split(' ')))
    last = words.rsplit(' ', 1)[-1]
    # A variant that ends with an hour does not match the same hour with minutes.
    minutes = _MINUTES_AFTER if last.isdigit() or last in _HOUR_WORDS else ''
    return r"(?:^|[^a-z0-9'])" + body + r"(?![a-z0-9']|-[a-z0-9])" + minutes


def _phrase_text(text: str) -> str:
    """The learner text as the construction patterns read it."""
    normal = re.sub(r"\bcan not\b", 'cannot', _normalized(text))
    # _normalized has collapsed the spaces; the pause marker is not whitespace to the patterns.
    return _CLAUSE_MARK.sub(_PAUSE, normal)


def _sentences(phrase_text: str) -> list[str]:
    return [part.strip() for part in _SENTENCE_END.split(phrase_text) if part.strip()]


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


def construction_problems(content: dict[str, Any]) -> tuple[tuple[dict[str, Any], ...], list[str]]:
    """Read ``required_constructions`` into groups, or say what is wrong with them.

    A group has a ``label`` and accepted ``variants``. Two optional fields:

    * ``exclude_variants`` — phrasings that cancel a variant found in the same
      sentence (``do not press`` next to ``press the button twice``). Written
      under the same rules as ``variants``.
    * ``same_sentence`` — a tag; groups with the same tag count only when all
      of them are found in one sentence (``wish + person + would`` together
      with ``person + would + verb``).
    """
    rows = content.get('required_constructions')
    if content.get('writing_mode') != _MODE or not isinstance(rows, list) or not rows:
        return (), []
    groups = []
    problems = []
    for index, row in enumerate(rows):
        where = f'required_constructions[{index}]'
        if not isinstance(row, dict) or not isinstance(label := row.get('label'), str) or not label.strip():
            problems.append(f'{where}: нужна непустая подпись label')
            continue
        variants = _strings(row.get('variants'))
        patterns = tuple(map(_phrase, variants))
        if not variants:
            problems.append(f'{where}: нужен хотя бы один вариант в variants')
        for variant, pattern in zip(variants, patterns, strict=True):
            if not pattern:
                problems.append(f'{where}: вариант {variant!r} — не последовательность английских слов')
        excludes = row.get('exclude_variants')
        exclude_variants: tuple[str, ...] = ()
        if excludes is not None:
            if not isinstance(excludes, list) or not excludes or not all(isinstance(x, str) for x in excludes):
                problems.append(f'{where}: exclude_variants должен быть непустым списком строк')
            else:
                exclude_variants = tuple(excludes)
        exclude_patterns = tuple(map(_phrase, exclude_variants))
        for excluded, pattern in zip(exclude_variants, exclude_patterns, strict=True):
            if not pattern:
                problems.append(f'{where}: исключение {excluded!r} — не последовательность английских слов')
                continue
            # An exclusion found inside an accepted variant would reject every text with that variant.
            for variant in variants:
                if (words := _phrase_words(variant)) and re.search(pattern, words):
                    problems.append(f'{where}: исключение {excluded!r} входит в допустимый вариант {variant!r}')
        link = row.get('same_sentence')
        if link is not None and (not isinstance(link, str) or not link.strip()):
            problems.append(f'{where}: same_sentence должен быть непустой строкой-меткой')
            link = None
        groups.append({'label': label, 'variants': variants, 'patterns': patterns,
                       'exclude_variants': exclude_variants, 'exclude_patterns': exclude_patterns,
                       'same_sentence': link.strip() if isinstance(link, str) else None})
    links = Counter(group['same_sentence'] for group in groups if group['same_sentence'])
    problems.extend(f'same_sentence {tag!r}: метка должна связывать хотя бы две группы'
                    for tag, count in links.items() if count < 2)
    return (() if problems else tuple(groups)), problems


def _construction_groups(content: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    return construction_problems(content)[0]


@lru_cache(maxsize=1024)
def _matcher(patterns: tuple[str, ...]) -> re.Pattern[str] | None:
    # One alternation per group: a B2 group has hundreds of variants, more
    # than the re module keeps compiled, so searching them one by one
    # recompiled every pattern on every check.
    return re.compile('|'.join(f'(?:{pattern})' for pattern in patterns)) if patterns else None


def _found(patterns: tuple[str, ...], text: str) -> bool:
    matcher = _matcher(patterns)
    return bool(matcher and matcher.search(text))


def _group_in_sentence(group: dict[str, Any], sentence: str) -> bool:
    return _found(group['patterns'], sentence) and not _found(group['exclude_patterns'], sentence)


def _constructions_satisfied(groups: tuple[dict[str, Any], ...], phrase_text: str) -> list[bool]:
    sentences: list[str] | None = None
    satisfied = []
    for group in groups:
        if not group['exclude_patterns'] and not group['same_sentence']:
            # No sentence scope: the whole text, exactly as before either field existed.
            satisfied.append(_found(group['patterns'], phrase_text))
            continue
        if not _found(group['patterns'], phrase_text):
            satisfied.append(False)
            continue
        if sentences is None:
            sentences = _sentences(phrase_text)
        if group['same_sentence']:
            linked = [other for other in groups if other['same_sentence'] == group['same_sentence']]
            satisfied.append(any(all(_group_in_sentence(other, sentence) for other in linked)
                                 for sentence in sentences))
        else:
            satisfied.append(any(_group_in_sentence(group, sentence) for sentence in sentences))
    return satisfied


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
        satisfied = _constructions_satisfied(self.constructions, _phrase_text(text))
        return [{'label': group['label'], 'satisfied': found}
                for group, found in zip(self.constructions, satisfied, strict=True)]

    def evaluate(self, value: object, checked_items: object) -> dict[str, Any]:
        text = value[:MAX_WRITING_LENGTH].strip() if isinstance(value, str) else ''
        words, sentences = writing_counts(text)
        normal = _normalized(text)
        phrase_text = _phrase_text(text)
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
