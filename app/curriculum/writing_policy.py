"""Shared requirements for a new course writing submission."""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from bisect import bisect_right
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
# Bounds on authored construction groups, well above the largest real lesson
# (B2: 7 groups, 1 122 variants in one group, 2 027 in a lesson, 99 characters
# in a variant). They keep validation and the compiled patterns small.
MAX_CONSTRUCTION_GROUPS = 30
MAX_VARIANTS_PER_GROUP = 2_000
MAX_VARIANTS_PER_LESSON = 4_000
MAX_EXCLUSIONS_PER_GROUP = 100
MAX_EXCLUSIONS_PER_LESSON = 300
MAX_VARIANT_LENGTH = 150
MAX_REPORTED_PROBLEMS = 20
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
# A variant states a clock time when its final number follows one of these.
_TIME_PREPOSITIONS = frozenset({
    'at', 'by', 'until', 'till', 'til', 'from', 'before', 'after', 'around', 'about', 'since', 'past',
})
# Minutes after an hour: ``8:30``/``8.45`` (``:00`` is the hour itself), ``eight thirty``, ``eight o five``.
# A number word after the hour is a quantity, not minutes, when a counted noun
# follows it directly: «at eight five days a week», «at nine twenty people
# arrived». The nouns are an explicit list, not "any word ending in -s": a
# verb after the time («at eight thirty works for me») must keep the minutes
# reading. The list is the nouns that follow numbers most often in the
# authored corpus (minutes, years, hours, people, weeks, days, pounds,
# sentences, cards, words, euros, tickets, learners, students, degrees…) with
# their singular forms, plus ``per`` and ``a``/``an`` + a period.
# Residual limit: a counted noun outside the list, or an adjective before the
# noun («at nine twenty new students»), is still read as minutes.
_COUNTED_NOUNS = (
    # time
    'second', 'seconds', 'minute', 'minutes', 'min', 'mins', 'hour', 'hours', 'day', 'days', 'night', 'nights',
    'week', 'weeks', 'weekend', 'weekends', 'month', 'months', 'year', 'years', 'time', 'times',
    # people
    'people', 'person', 'persons', 'child', 'children', 'kid', 'kids', 'man', 'men', 'woman', 'women',
    'student', 'students', 'learner', 'learners', 'pupil', 'pupils', 'adult', 'adults', 'friend', 'friends',
    'member', 'members', 'guest', 'guests', 'visitor', 'visitors', 'volunteer', 'volunteers',
    'neighbour', 'neighbours', 'neighbor', 'neighbors', 'player', 'players', 'team', 'teams', 'group', 'groups',
    # money
    'euro', 'euros', 'dollar', 'dollars', 'pound', 'pounds', 'rouble', 'roubles', 'ruble', 'rubles',
    'cent', 'cents', 'pence',
    # measures
    'km', 'kilometre', 'kilometres', 'kilometer', 'kilometers', 'metre', 'metres', 'meter', 'meters',
    'mile', 'miles', 'kilo', 'kilos', 'kg', 'gram', 'grams', 'cm', 'centimetre', 'centimetres',
    'litre', 'litres', 'liter', 'liters', 'degree', 'degrees', 'percent',
    # things counted in the course
    'page', 'pages', 'book', 'books', 'question', 'questions', 'word', 'words', 'lesson', 'lessons',
    'item', 'items', 'sentence', 'sentences', 'card', 'cards', 'ticket', 'tickets', 'chair', 'chairs',
    'box', 'boxes', 'bottle', 'bottles', 'point', 'points', 'photo', 'photos', 'seat', 'seats',
    'table', 'tables', 'cup', 'cups', 'bag', 'bags', 'piece', 'pieces', 'line', 'lines', 'star', 'stars',
)
_COUNTED = (r"[ -](?:" + '|'.join(_COUNTED_NOUNS) + r"|per"
            r"|(?:a|an) (?:day|week|month|year|fortnight))(?![a-z0-9'])")
_UNIT_WORDS = ('one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine')
_TEEN_WORDS = ('ten', 'eleven', 'twelve', 'thirteen', 'fourteen', 'fifteen', 'sixteen', 'seventeen', 'eighteen',
               'nineteen')
_TENS_WORDS = ('twenty', 'thirty', 'forty', 'fifty')
_UNITS = '(?:' + '|'.join(_UNIT_WORDS) + ')'


def _minute_word_patterns() -> list[str]:
    """Every spelling of the minutes 1–59 as a pattern, derived rather than listed.

    1–9 only after ``o``/``oh`` (eight oh five): English does not read a clock
    time as «eight five», and a bare unit after the hour is usually a count
    («at eight one of us left»). Then 10–19, a ten alone (twenty) and a ten
    with a unit, spaced or hyphenated (twenty six, twenty-six). A ten alone
    must not be the first word of a compound, so «twenty five people» is
    judged as twenty five, not as twenty.
    """
    patterns = [rf"oh? {unit}" for unit in _UNIT_WORDS]
    patterns += list(_TEEN_WORDS)
    for tens in _TENS_WORDS:
        patterns.append(rf"{tens}(?![ -]{_UNITS}(?![a-z0-9']))")
        patterns.append(rf"{tens}[ -]{_UNITS}")
    return patterns


# A minute word counts as minutes unless a counted noun follows the whole number.
_MINUTES_AFTER = (r"(?![:.](?!00(?![0-9]))[0-9]"
                  r"| (?:" + '|'.join(_minute_word_patterns()) + r")(?![a-z0-9'])(?!" + _COUNTED + r"))")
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
# Closing quotes and brackets may stand between the mark and the space:
# «She said, "I wish they would help." They…» is two sentences.
_SENTENCE_END = re.compile(
    r"(?<!\bmr)(?<!\bmrs)(?<!\bms)(?<!\bdr)(?<!\bst)(?<!\ba\.m)(?<!\bp\.m)(?<!\be\.g)(?<!\bi\.e)"
    r"[.!?]+[\"”'»)\]]*(?= |$)"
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
    return _LEFT_EDGE + body + _right_edge(words.split(' '))


_LEFT_EDGE = r"(?:^|[^a-z0-9'])"


def _right_edge(words: list[str]) -> str:
    *head, last = words
    # A clock time (at eight, until 8) does not match the same hour with minutes.
    # Other numbers (I have one, there are two) are counts and get no guard.
    clock = (last.isdigit() or last in _HOUR_WORDS) and bool(head) and head[-1] in _TIME_PREPOSITIONS
    return r"(?![a-z0-9']|-[a-z0-9])" + (_MINUTES_AFTER if clock else '')


@lru_cache(maxsize=1024)
def _variants_matcher(variants: tuple[str, ...]) -> re.Pattern[str] | None:
    """One pattern that finds any of the variants, equivalent to searching each ``_phrase``.

    The variants are merged into a word trie, so variants sharing their first
    words are tried once per text position rather than once per variant: a
    plain alternation of a B2 group's hundreds of variants costs text length ×
    variant count on every check.
    """
    trie: dict[str, Any] = {}
    for variant in variants:
        if not (words := _phrase_words(variant).split(' ')) or not words[0]:
            continue
        node = trie
        for word in words:
            node = node.setdefault(word, {})
        node.setdefault('', set()).add(_right_edge(words))

    def build_child(word: str, child: dict[str, Any]) -> str:
        ends = sorted(child.get('', ()))
        more = [_WORD_GAP + build_words(child)] if set(child) - {''} else []
        return _literal(word) + '(?:' + '|'.join([*ends, *more]) + ')'

    def build_words(node: dict[str, Any]) -> str:
        return '(?:' + '|'.join(build_child(word, child) for word, child in sorted(node.items()) if word) + ')'

    return re.compile(_LEFT_EDGE + build_words(trie)) if trie else None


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
    if len(rows) > MAX_CONSTRUCTION_GROUPS:
        return (), [f'required_constructions: не больше {MAX_CONSTRUCTION_GROUPS} групп (сейчас {len(rows)})']
    groups = []
    problems = []
    total_variants = total_exclusions = 0
    for index, row in enumerate(rows):
        where = f'required_constructions[{index}]'
        if not isinstance(row, dict) or not isinstance(label := row.get('label'), str) or not label.strip():
            problems.append(f'{where}: нужна непустая подпись label')
            continue
        variants = _unique(_strings(row.get('variants')))
        excludes = row.get('exclude_variants')
        exclude_variants: tuple[str, ...] = ()
        if excludes is not None:
            if not isinstance(excludes, list) or not excludes or not all(isinstance(x, str) for x in excludes):
                problems.append(f'{where}: exclude_variants должен быть непустым списком строк')
            else:
                exclude_variants = _unique(tuple(excludes))
        total_variants += len(variants)
        total_exclusions += len(exclude_variants)
        # Bounds come before any per-variant work, so an oversized upload is refused in linear time.
        if total_variants > MAX_VARIANTS_PER_LESSON or total_exclusions > MAX_EXCLUSIONS_PER_LESSON:
            problems.append(f'required_constructions: не больше {MAX_VARIANTS_PER_LESSON} вариантов и '
                            f'{MAX_EXCLUSIONS_PER_LESSON} исключений на урок')
            break
        if len(variants) > MAX_VARIANTS_PER_GROUP:
            problems.append(f'{where}: не больше {MAX_VARIANTS_PER_GROUP} вариантов (сейчас {len(variants)})')
            continue
        if len(exclude_variants) > MAX_EXCLUSIONS_PER_GROUP:
            problems.append(f'{where}: не больше {MAX_EXCLUSIONS_PER_GROUP} исключений '
                            f'(сейчас {len(exclude_variants)})')
            continue
        if too_long := next((text for text in (*variants, *exclude_variants)
                             if len(text) > MAX_VARIANT_LENGTH), None):
            problems.append(f'{where}: вариант длиннее {MAX_VARIANT_LENGTH} символов: {too_long[:40]!r}…')
            continue
        patterns = tuple(map(_phrase, variants))
        if not variants:
            problems.append(f'{where}: нужен хотя бы один вариант в variants')
        problems.extend(f'{where}: вариант {variant!r} — не последовательность английских слов'
                        for variant, pattern in zip(variants, patterns, strict=True) if not pattern)
        exclude_patterns = tuple(map(_phrase, exclude_variants))
        problems.extend(f'{where}: исключение {excluded!r} — не последовательность английских слов'
                        for excluded, pattern in zip(exclude_variants, exclude_patterns, strict=True)
                        if not pattern)
        # An exclusion found inside an accepted variant would reject every text with that variant.
        problems.extend(f'{where}: исключение {excluded!r} входит в допустимый вариант {variant!r}'
                        for excluded, variant in _exclusions_inside_variants(variants, exclude_variants))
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
    if len(problems) > MAX_REPORTED_PROBLEMS:
        problems = [*problems[:MAX_REPORTED_PROBLEMS], f'…и ещё ошибок: {len(problems) - MAX_REPORTED_PROBLEMS}']
    return (() if problems else tuple(groups)), problems


def _unique(values: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(values))


def _exclusions_inside_variants(variants: tuple[str, ...], excludes: tuple[str, ...]) -> list[tuple[str, str]]:
    """Pairs (exclusion, variant) where the exclusion occurs inside the variant.

    One pass of the exclusions' combined matcher over all variants joined by
    line breaks, instead of one search per (exclusion, variant) pair. A line
    break is a word boundary to the patterns, so a match never spans two
    variants; the hit's offset names its variant and its words name the
    exclusion. Overlapping hits are reported one at a time: the group is
    refused either way, and the next upload names the next one.
    """
    by_words = {words: excluded for excluded in excludes if (words := _phrase_words(excluded))}
    matcher = _variants_matcher(tuple(by_words.values()))
    if matcher is None:
        return []
    lines = [_phrase_words(variant) for variant in variants]
    text = '\n'.join(lines)
    starts = []
    offset = 0
    for line in lines:
        starts.append(offset)
        offset += len(line) + 1
    found = []
    reported = set()
    for hit in matcher.finditer(text):
        # The match may start with the boundary character before the phrase.
        lead = hit.group()[:1]
        boundary = bool(lead) and not re.match(r"[a-z0-9']", lead)
        excluded = by_words.get(hit.group()[boundary:])
        if excluded is not None and excluded not in reported:
            reported.add(excluded)
            found.append((excluded, variants[bisect_right(starts, hit.start() + boundary) - 1]))
    return found


def _construction_groups(content: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    return construction_problems(content)[0]


def _found(variants: tuple[str, ...], text: str) -> bool:
    matcher = _variants_matcher(variants)
    return bool(matcher and matcher.search(text))


def _group_in_sentence(group: dict[str, Any], sentence: str) -> bool:
    return _found(group['variants'], sentence) and not _found(group['exclude_variants'], sentence)


class WritingTooLong(ValueError):
    """A learner text longer than ``MAX_WRITING_LENGTH``; callers answer it with an error, not a verdict."""


def _checked_text(value: object) -> str:
    if not isinstance(value, str):
        return ''
    if len(value) > MAX_WRITING_LENGTH:
        raise WritingTooLong(f'writing text is longer than {MAX_WRITING_LENGTH} characters')
    return value.strip()


def _constructions_satisfied(groups: tuple[dict[str, Any], ...], phrase_text: str) -> list[bool]:
    """Each group's verdict, with every (group, sentence) pair searched at most once.

    Groups without exclusions or a ``same_sentence`` tag search the whole
    text, exactly as before either field existed. The others are searched per
    sentence once, and a tag is satisfied when one sentence holds all of its
    groups, so a tag shared by many groups costs no more than its groups do.
    """
    found = [_found(group['variants'], phrase_text) for group in groups]
    scoped = [index for index, group in enumerate(groups)
              if found[index] and (group['exclude_patterns'] or group['same_sentence'])]
    if not scoped:
        # Every sentence-scoped group is already absent from the whole text.
        return found
    tags: dict[str, list[int]] = {}
    for index, group in enumerate(groups):
        if group['same_sentence']:
            tags.setdefault(group['same_sentence'], []).append(index)
    # A tag whose groups are not all in the text cannot be satisfied by any sentence.
    possible = {tag for tag, members in tags.items() if all(found[index] for index in members)}
    scoped = [index for index in scoped
              if not groups[index]['same_sentence'] or groups[index]['same_sentence'] in possible]
    in_sentence: list[set[int]] = [
        {index for index in scoped if _group_in_sentence(groups[index], sentence)}
        for sentence in _sentences(phrase_text)
    ]
    covered = {tag for tag in possible if any(set(tags[tag]) <= present for present in in_sentence)}
    satisfied = []
    for index, group in enumerate(groups):
        if group['same_sentence']:
            satisfied.append(group['same_sentence'] in covered)
        elif group['exclude_patterns']:
            satisfied.append(any(index in present for present in in_sentence))
        else:
            satisfied.append(found[index])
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
        return self._status(_checked_text(value))

    def _status(self, text: str, phrase_text: str | None = None) -> list[dict[str, Any]]:
        satisfied = _constructions_satisfied(self.constructions, _phrase_text(text) if phrase_text is None
                                             else phrase_text)
        return [{'label': group['label'], 'satisfied': found}
                for group, found in zip(self.constructions, satisfied, strict=True)]

    def evaluate(self, value: object, checked_items: object) -> dict[str, Any]:
        text = _checked_text(value)
        words, sentences = writing_counts(text)
        normal = _normalized(text)
        phrase_text = _phrase_text(text)
        unfinished = any(re.search(pattern, normal) for pattern in self.template_patterns)
        missing = [group['label'] for group in self._status(text, phrase_text) if not group['satisfied']]
        matched = [target for target in self.targets
                   if _phrase(target) and _found((target,), phrase_text)]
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
