"""Tests for authored Writing completion policy independent of transport."""

import pytest

from app.curriculum.writing_policy import (
    MAX_CONSTRUCTION_GROUPS,
    MAX_EXCLUSIONS_PER_GROUP,
    MAX_REPORTED_PROBLEMS,
    MAX_VARIANTS_PER_GROUP,
    WritingPolicy,
    construction_problems,
)


@pytest.mark.parametrize(('template', 'answer'), [
    ('Unless ___, I would ___.', 'Unless I find a ticket, I would ___.'),
    ('Last [time], I had ___ [symptom].', 'Last week, I had a dry cough [symptom].'),
    ('By the time ___, [had + V3].', 'By the time it rained, [had + V3].'),
    ("We should have ... Without [X], [Y] would have ... [Z] might have ...",
     'We should have acted sooner. Without a warning, the team would have ... I might have hesitated.'),
])
def test_partial_author_template_is_detected(template: str, answer: str) -> None:
    policy = WritingPolicy.from_content({'template': template}, words_required=False)
    assert not policy.evaluate(answer, [])['completed']
    assert policy.evaluate(answer, [])['template_unfinished']
    assert policy.evaluate('On a walk ... I saw A___B [word], and read a quote “___”.', [])['completed']


def test_only_explicit_groups_gate_and_can_not_is_negative() -> None:
    content = {'mode': 'guided', 'target_phrases': ['I can'], 'min_checklist': 4,
               'required_constructions': [
                   {'label': 'Positive', 'variants': ['I can']},
                   {'label': 'Negative', 'variants': ["I can't", 'I cannot']},
               ]}
    assert WritingPolicy.from_content(content, words_required=False).evaluate('We went for a walk.', [])['completed']
    policy = WritingPolicy.from_content({**content, 'writing_mode': 'constructions'}, words_required=False)
    assert policy.evaluate("I can not run.", [])['missing_constructions'] == ['Positive']
    assert policy.evaluate("I can run.", [])['missing_constructions'] == ['Negative']
    assert policy.evaluate("I CAN run. I can’t sing.", [])['completed']
    assert policy.evaluate("I can run. I cannot sing.", [])['completed']


def _policy(*groups: dict) -> WritingPolicy:
    policy = WritingPolicy.from_content(
        {'writing_mode': 'constructions', 'required_constructions': list(groups)}, words_required=False)
    assert policy.constructions
    return policy


def _found(variants: list[str], text: str, **extra) -> bool:
    return _policy({'label': 'G', 'variants': variants, **extra}).construction_status(text)[0]['satisfied']


# WRITING_POLICY_CHANGES_RU.md, item 1: a hyphen inside a word reads as a space.
@pytest.mark.parametrize(('variant', 'text', 'expected'), [
    ('eight hour shift', 'we work an eight-hour shift every Saturday', True),
    ('twenty four learners completed', 'Twenty-four learners completed the course.', True),
    ('six hour', 'a six-hour battery', True),
    ('eight hour shift', 'a three-hour shift', False),
    ('eight hour shift', 'eight – hour shift', False),
    ('eight hour shift', 'eight — hour shift', False),
    ('eight hour shift', 'eight - hour shift', False),
    # A variant may be written with the hyphen; it matches both spellings.
    ('eight-hour shift', 'we work an eight-hour shift', True),
    ('eight-hour shift', 'we work an eight hour shift', True),
    # A hyphenated compound still does not end a variant in the middle (as before).
    ('well', 'a well-known face', False),
])
def test_hyphen_inside_a_word_is_a_space(variant: str, text: str, expected: bool) -> None:
    assert _found([variant], text) is expected


def test_hyphenated_variant_no_longer_drops_the_group() -> None:
    content = {'writing_mode': 'constructions', 'required_constructions': [
        {'label': 'Figure', 'variants': ['eight-hour shift', 'three saturdays in a row']},
        {'label': 'Other', 'variants': ['i wish']},
    ]}
    policy = WritingPolicy.from_content(content, words_required=False)
    assert policy.construction_labels == ('Figure', 'Other')


# Item 2: , ; : inside a sentence do not break a variant; . ! ? still do.
@pytest.mark.parametrize(('variant', 'text', 'expected'), [
    ('charging the lamp overnight you',
     'After charging the lamp overnight, you can use the lamp for six hours.', True),
    ('pressing the button twice you', 'After pressing the button twice, you can read in brighter light.', True),
    ('turning the head you', 'Turning the head, you can move the beam to the left or right.', True),
    ('turning the head of the lamp you', 'Turning the head of the lamp, the beam moves to the left.', False),
    ('charged overnight the lamp', 'Charged overnight. You can use the lamp for six hours.', False),
    ('charged overnight the lamp', 'Charged overnight, the lamp works for six hours.', True),
    ('charged overnight the lamp', 'Charged overnight; the lamp works for six hours.', True),
    ('charged overnight the lamp', 'Charged overnight: the lamp works for six hours.', True),
    ('charged overnight the lamp', 'Charged overnight! The lamp works for six hours.', False),
    ('charged overnight the lamp', 'Charged overnight , ; the lamp works for six hours.', True),
    ('charged overnight the lamp', 'Charged-overnight, the lamp works.', True),
    # A pause keeps the word boundaries of a variant.
    ('overnight the lamp', 'Charged overnight,the lamps work.', False),
    ('charged overnight the lamp', 'Charged overnight? The lamp works for six hours.', False),
])
def test_clause_punctuation_does_not_break_a_variant(variant: str, text: str, expected: bool) -> None:
    assert _found([variant], text) is expected


# Item 3: a variant ending with an hour does not match the hour with minutes.
@pytest.mark.parametrize(('variant', 'text', 'expected'), [
    ('at eight', 'We met at eight every Sunday.', True),
    ('at 8', 'We met at 8 a.m.', True),
    ('at 8', 'We met at 8:00.', True),
    ('at 8', 'We met at 8:30.', False),
    ('at 8', 'We met at 8.45', False),
    ('at eight', 'We met at eight thirty.', False),
    ('at eight', 'We met at eight twenty five.', False),
    ('at eight', 'We met at eight forty-five.', False),
    ('at eight', 'We met at eight o five.', False),
    ('at eight', 'We met at eight-thirty.', False),
    ('at eight', "We met at eight o'clock.", True),
    ('at eight', 'We met at eight sharp.', True),
    ('at eight', 'We met at eight.', True),
    ('at eight', 'We met at eight, before work.', True),
    ('at 8', 'We met at 8am.', False),
    # A clause pause between the hour and the next word is not minutes.
    ('at eight', 'We met at eight, five minutes before the shop opened.', True),
    ('at seven', 'We met at seven; fifteen people came.', True),
    ('at seven', 'We met at seven: fifteen people came.', True),
    ('at seven', 'We met at seven , twenty of us.', True),
    ('at eight', 'We met at eight, o five was the room.', True),
    ('at 8', 'We met at 8, 30 people came.', True),
    ('at 8', 'We met at 8; 45 people came.', True),
    # A number of something after the hour is a quantity, not minutes.
    ('at eight', 'I start work at eight five days a week.', True),
    ('at eight', 'He came back at eight ten minutes later.', True),
    ('at nine', 'The doors opened at nine twenty people arrived.', True),
    ('at nine', 'The doors opened at nine twenty five people arrived.', True),
    ('at nine', 'The doors opened at nine twenty-five people arrived.', True),
    ('at six', 'We ran at six forty times a year.', True),
    ('at six', 'We ran at six fifteen per cent faster.', True),
    ('at six', 'We met at six five children came.', True),
    ('at 8', 'I start at 8 5 days a week.', True),
    ('at eight', 'I start at eight five euros a day.', True),
    ('at eight', 'I start at eight five-day weeks.', True),
    # A verb after the time is not a counted noun: «thirty works» keeps the minutes reading.
    ('at eight', 'Meeting at eight thirty works for me.', False),
    ('at eight', 'Meeting at eight thirty sounds good.', False),
    ('at eight', 'Meeting at eight thirty suits me.', False),
    ('at eight', 'Meeting at eight fifteen makes sense.', False),
    # Minutes followed by an ordinary word, an -s adverb or a function word are still minutes.
    ('at seven', 'We left at seven fifteen.', False),
    ('at seven', 'We left at seven fifteen in the morning.', False),
    ('at seven', 'We left at seven fifteen this morning.', False),
    ('at seven', 'We left at seven fifteen as usual.', False),
    ('at seven', 'We left at seven fifteen sometimes.', False),
    ('at eight', 'At eight thirty, we left.', False),
    ('at eight', 'At eight thirty people were waiting.', True),
    ('at eight', 'At eight twenty five we left.', False),
    ('at eight', 'At eight twenty-five we left.', False),
    # …while directly adjacent minutes still reject.
    ('at seven', 'We met at seven fifteen; people came.', False),
    ('at 8', 'We met at 8:30, before work.', False),
    # Only a variant that ends with the hour is affected.
    ('eight o clock', 'We met at eight o clock five days a week.', True),
])
def test_hour_variant_does_not_match_minutes(variant: str, text: str, expected: bool) -> None:
    assert _found([variant], text) is expected


# Item 4: exclude_variants cancel a variant found in the same sentence.
@pytest.mark.parametrize(('variants', 'excludes', 'text', 'expected'), [
    (['saturday shifts last eight hours'], ['eight hours a month', 'eight hours a week'],
     'Saturday shifts last eight hours a month.', False),
    (['saturday shifts last eight hours'], ['eight hours a month', 'eight hours a week'],
     'Saturday shifts last eight hours. We work eight hours a month on paperwork.', True),
    (["it's time we changed"], ['changed nothing', 'changed no'], 'It’s time we changed nothing about it.', False),
    (["it's time we changed"], ['changed nothing', 'changed no'], "It's time we changed the rota.", True),
    (['press the button twice'], ['do not press', "don't press"], 'Do not press the button twice.', False),
    (['press the button twice'], ['do not press', "don't press"], 'Don’t press the button twice.', False),
    (['press the button twice'], ['do not press', "don't press"],
     'Do not press it hard. Press the button twice to switch it on.', True),
    (['keep the cable supplied with'], ['do not keep', "don't keep"],
     'Do not keep the cable supplied with the lamp in a drawer.', False),
    (['six hours'], ['six hours less'], 'It works six hours less than promised.', False),
    (['six hours'], ['six hours less'], 'It works for six hours.', True),
    (['education changes'], ['the education changes'], 'The education changes lives.', False),
    (['education changes'], ['the education changes'], 'Education changes lives.', True),
    # The full stop of an abbreviation does not end the sentence.
    (['press the button twice'], ['do not press'], 'Do not, Mr. Lee, press the button twice.', True),
    (['press the button twice'], ['do not'], 'Do not, Mr. Lee, press the button twice.', False),
])
def test_exclude_variants_reject_in_the_same_sentence(variants, excludes, text, expected) -> None:
    assert _found(variants, text, exclude_variants=excludes) is expected


# Item 5: groups with one same_sentence tag must be found in one sentence.
def test_same_sentence_links_groups() -> None:
    policy = _policy(
        {'label': 'Wish', 'variants': ['i wish the staff would', 'i wish they would'], 'same_sentence': 'request'},
        {'label': 'Verb', 'variants': ['staff would wash', 'they would wash'], 'same_sentence': 'request'},
        {'label': 'Figure', 'variants': ['eight hours']},
    )

    def status(text: str) -> list[bool]:
        return [row['satisfied'] for row in policy.construction_status(text)]

    assert status('I wish the staff would wash the kennels. Shifts last eight hours.') == [True, True, True]
    assert status('I wish the staff would help. They would wash them. Eight hours.') == [False, False, True]
    assert status('I wish they would listen. We would wash the kennels.') == [False, False, False]
    result = policy.evaluate('I wish the staff would help. The staff would wash them. Eight hours.', [])
    assert result['missing_constructions'] == ['Wish', 'Verb']


@pytest.mark.parametrize(('group', 'message'), [
    ({'exclude_variants': ['do-not, press']}, 'не последовательность английских слов'),
    ({'exclude_variants': []}, 'непустым списком строк'),
    ({'exclude_variants': 'do not press'}, 'непустым списком строк'),
    ({'exclude_variants': ['press the button']}, 'входит в допустимый вариант'),
    ({'same_sentence': ''}, 'непустой строкой'),
    ({'same_sentence': 'alone'}, 'хотя бы две группы'),
])
def test_bad_group_fields_are_rejected_with_a_reason(group: dict, message: str) -> None:
    from marshmallow import ValidationError

    from app.curriculum.validators import LessonContentValidator

    content = {'prompt': 'Write.', 'min_words': 10, 'writing_mode': 'constructions', 'required_constructions': [
        {'label': 'Twice', 'variants': ['press the button twice'], **group},
        {'label': 'Other', 'variants': ['i wish']},
    ]}
    assert not WritingPolicy.from_content(content, words_required=False).constructions
    with pytest.raises(ValidationError) as error:
        LessonContentValidator.validate('writing_prompt', content)
    assert message in str(error.value.messages)


# The minutes guard belongs to clock times only (a number after at/by/until/…).
@pytest.mark.parametrize(('variant', 'text', 'expected'), [
    ('i have one', 'I have one five-year-old daughter.', True),
    ('there are two', 'There are two twenty-year-old students.', True),
    ('there are two', 'There are two thirty people here.', True),
    ('we have 2', 'We have 2:30 left.', True),
    ('until eight', 'The shop is open until eight thirty.', False),
    ('by 8', 'Be there by 8:15.', False),
    ('until eight', 'The shop is open until eight five days a week.', True),
])
def test_minutes_guard_is_for_clock_times_only(variant: str, text: str, expected: bool) -> None:
    assert _found([variant], text) is expected


# A sentence may end inside closing quotes or brackets.
def test_sentence_ends_inside_closing_quotes() -> None:
    policy = _policy(
        {'label': 'Wish', 'variants': ['i wish they would'], 'same_sentence': 'request'},
        {'label': 'Verb', 'variants': ['they would wash'], 'same_sentence': 'request'},
    )

    def status(text: str) -> list[bool]:
        return [row['satisfied'] for row in policy.construction_status(text)]

    assert status('She said, "I wish they would help." They would wash the kennels.') == [False, False]
    assert status('She said, “I wish they would help.” They would wash the kennels.') == [False, False]
    assert status("She said, 'I wish they would help.' They would wash the kennels.") == [False, False]
    assert status('(I wish they would help.) They would wash the kennels.') == [False, False]
    assert status('She said, "I wish they would wash the kennels." Then she left.') == [True, True]
    assert status('She said, «I wish they would wash the kennels» and left.') == [True, True]


def test_exclusion_in_a_quoted_sentence_does_not_cancel_the_next() -> None:
    policy = _policy({'label': 'Twice', 'variants': ['press the button twice'], 'exclude_variants': ['do not']})
    assert policy.construction_status('He said, "Do not wait." Press the button twice.')[0]['satisfied']
    assert not policy.construction_status('"Do not press the button twice," he said.')[0]['satisfied']


_TEST_UNITS = ['one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine']
_TEST_TEENS = ['ten', 'eleven', 'twelve', 'thirteen', 'fourteen', 'fifteen', 'sixteen', 'seventeen', 'eighteen',
               'nineteen']
_TEST_TENS = {2: 'twenty', 3: 'thirty', 4: 'forty', 5: 'fifty'}


def _minute_spellings() -> list[tuple[int, str]]:
    spellings = []
    for minute in range(1, 60):
        if minute < 10:
            unit = _TEST_UNITS[minute - 1]
            spellings += [(minute, f'o {unit}'), (minute, f'oh {unit}')]
        elif minute < 20:
            spellings.append((minute, _TEST_TEENS[minute - 10]))
        elif minute % 10 == 0:
            spellings.append((minute, _TEST_TENS[minute // 10]))
        else:
            tens, unit = _TEST_TENS[minute // 10], _TEST_UNITS[minute % 10 - 1]
            spellings += [(minute, f'{tens} {unit}'), (minute, f'{tens}-{unit}')]
    return spellings


@pytest.mark.parametrize(('minute', 'spelling'), _minute_spellings())
def test_every_minute_word_from_1_to_59(minute: int, spelling: str) -> None:
    assert not _found(['at eight'], f'We met at eight {spelling}.'), minute
    assert not _found(['at eight'], f'We met at eight {spelling} in the morning.'), minute
    assert not _found(['at eight'], f'We met at eight {spelling} works for me.'), minute
    assert _found(['at eight'], f'We met at eight {spelling} people came.'), minute
    assert _found(['at eight'], f'We met at eight, {spelling} of us.'), minute
    assert _found(['at eight'], f'We met at eight {spelling} days a week.'), minute
    # A variant with the minutes and an exclusion of the bare hour is consistent and imports.
    content = {'writing_mode': 'constructions', 'required_constructions': [
        {'label': 'Time', 'variants': [f'at eight {spelling}'], 'exclude_variants': ['at eight']}]}
    groups, problems = construction_problems(content)
    assert groups and not problems, (spelling, problems)
    assert _found([f'at eight {spelling}'], f'We met at eight {spelling}.')


@pytest.mark.parametrize('unit', _TEST_UNITS)
def test_a_bare_unit_after_the_hour_is_not_minutes(unit: str) -> None:
    """English reads 8:05 as «eight oh five»; «eight five» / «eight one of us» are counts."""
    assert _found(['at eight'], f'We met at eight {unit}.')
    assert _found(['at eight'], f'We met at eight {unit} of us left.')
    assert not _found(['at eight'], f'We met at eight oh {unit}.')
    assert not _found(['at eight'], f'We met at eight o {unit}.')


def test_minutes_variant_with_hour_exclusion_passes_the_validator() -> None:
    from app.curriculum.validators import LessonContentValidator

    LessonContentValidator.validate('writing_prompt', {
        'prompt': 'Write.', 'min_words': 10, 'writing_mode': 'constructions',
        'required_constructions': [{'label': 'Time', 'variants': ['at eight sixteen'], 'exclude_variants': ['at eight']}],
    })


@pytest.mark.parametrize('text', [
    'Meeting at eight thirty is good for me.',
    'Meeting at eight thirty works for me.',
    'Meeting at eight thirty sounds good.',
    'Meeting at eight thirty suits me.',
])
def test_a_verb_after_the_time_does_not_trip_an_hour_exclusion(text: str) -> None:
    policy = _policy({'label': 'Time', 'variants': ['at eight thirty'], 'exclude_variants': ['at eight']})
    assert policy.construction_status(text)[0]['satisfied']


def test_exclusion_inside_a_later_variant_is_named() -> None:
    _, problems = construction_problems({'writing_mode': 'constructions', 'required_constructions': [
        {'label': 'G', 'variants': ['press it', 'push it', 'press the button twice'],
         'exclude_variants': ['the button']},
    ]})
    assert problems == ["required_constructions[0]: исключение 'the button' входит в допустимый вариант "
                        "'press the button twice'"]


def _construction_content(variants, excludes=None, groups=1):
    row = {'label': 'G', 'variants': variants}
    if excludes is not None:
        row['exclude_variants'] = excludes
    return {'prompt': 'Write.', 'min_words': 10, 'writing_mode': 'constructions',
            'required_constructions': [dict(row, label=f'G{i}') for i in range(groups)]}


@pytest.mark.parametrize(('content', 'message'), [
    (_construction_content([f'word{i}' for i in range(MAX_VARIANTS_PER_GROUP + 1)]), 'вариантов'),
    (_construction_content(['press it'], [f'stop{i}' for i in range(MAX_EXCLUSIONS_PER_GROUP + 1)]), 'исключений'),
    (_construction_content(['press it'], [f'stop{i}' for i in range(90)], groups=4), 'на урок'),
    (_construction_content([f'word{i}' for i in range(1_500)], groups=3), 'на урок'),
    (_construction_content(['press it ' * 30]), 'длиннее'),
    (_construction_content(['press it'], groups=MAX_CONSTRUCTION_GROUPS + 1), 'групп'),
])
def test_oversized_groups_are_refused_quickly(content: dict, message: str) -> None:
    import time

    started = time.perf_counter()
    groups, problems = construction_problems(content)
    assert time.perf_counter() - started < 1.0
    assert not groups and any(message in problem for problem in problems)


def test_pathological_exclusions_are_cheap() -> None:
    """Thousands of repeated exclusions over a full group: deduplicated, then one search each."""
    import time

    variants = [f'press button number {i} twice' for i in range(MAX_VARIANTS_PER_GROUP)]
    content = _construction_content(variants, ['do not press'] * 4_000 + [f'never {i}' for i in range(99)])
    started = time.perf_counter()
    groups, problems = construction_problems(content)
    assert time.perf_counter() - started < 2.0
    assert groups and not problems
    assert len(groups[0]['exclude_variants']) == 100


def test_full_size_groups_check_a_long_text_quickly() -> None:
    """Variants sharing their first words cost one try per text position, not one per variant."""
    import time

    word = 'abcdefghij '
    rows = [{'label': f'G{g}', 'variants': [(word * 13 + f'x{g}y{i}')[:150].strip()
                                            for i in range(MAX_VARIANTS_PER_GROUP)],
             'exclude_variants': [f'zz{g} q{i} abcdefghij' for i in range(MAX_EXCLUSIONS_PER_GROUP)]}
            for g in range(2)]
    content = {'writing_mode': 'constructions', 'required_constructions': rows}
    started = time.perf_counter()
    policy = WritingPolicy.from_content(content, words_required=False)
    assert policy.constructions
    policy.construction_status(('abcdefghij ' * 1_800)[:19_990])
    assert time.perf_counter() - started < 3.0


@pytest.mark.parametrize('text', [
    'We met at eight. We met at eight thirty. I wish the staff would wash it.',
    'At 8:30, the staff would wash it; at eight-thirty we left.',
    "The staff wouldn't wash it. I can't fly. Twenty-four learners completed it.",
    'the staff would washed it, at eight five days a week',
    '',
])
def test_combined_matcher_equals_searching_each_variant(text: str) -> None:
    import re

    from app.curriculum.writing_policy import _found, _phrase, _phrase_text

    variants = ('at eight', 'at 8', 'the staff would wash', 'the staff would', 'staff', "i can't fly",
                'twenty four learners completed', 'at eight five', "staff wouldn't wash", 'wash it')
    for size in range(1, len(variants) + 1):
        subset = variants[:size]
        phrase_text = _phrase_text(text)
        assert _found(subset, phrase_text) == any(re.search(_phrase(v), phrase_text) for v in subset)
        for variant in subset:
            assert _found((variant,), phrase_text) == bool(re.search(_phrase(variant), phrase_text)), variant


def test_thirty_linked_groups_on_a_full_length_text_are_cheap() -> None:
    """A tag is evaluated once per check: one pass over the sentences, not one per linked group."""
    import time

    from app.curriculum.writing_policy import MAX_WRITING_LENGTH

    groups = [{'label': f'G{i}', 'variants': [f'word{i} here', f'term{i} there'], 'same_sentence': 'all',
               'exclude_variants': [f'not word{i}']} for i in range(MAX_CONSTRUCTION_GROUPS)]
    policy = _policy(*groups)
    sentence = ' '.join(f'word{i} here' for i in range(MAX_CONSTRUCTION_GROUPS)) + '. '
    text = (sentence * (MAX_WRITING_LENGTH // len(sentence) + 1))[:MAX_WRITING_LENGTH]
    policy.construction_status(text)  # compiles the matchers
    started = time.perf_counter()
    status = policy.construction_status(text)
    assert time.perf_counter() - started < 0.3
    assert all(row['satisfied'] for row in status)
    started = time.perf_counter()
    assert not any(row['satisfied'] for row in policy.construction_status(text.replace('word0 here', 'x')))
    assert time.perf_counter() - started < 0.3


def test_policy_refuses_a_text_longer_than_the_limit() -> None:
    from app.curriculum.writing_policy import MAX_WRITING_LENGTH, WritingTooLong

    policy = _policy({'label': 'G', 'variants': ['press it']})
    assert policy.evaluate('press it ' + 'x' * (MAX_WRITING_LENGTH - 9), [])['missing_constructions'] == []
    for call in (lambda text: policy.evaluate(text, []), policy.construction_status):
        with pytest.raises(WritingTooLong):
            call('press it ' + 'x' * MAX_WRITING_LENGTH)


@pytest.mark.parametrize(('locale', 'expected'), [
    ('ru', 'Текст слишком длинный: не больше 20000 символов.'),
    ('en', 'The text is too long: at most 20000 characters.'),
    ('fr', 'Le texte est trop long : 20000 caractères au maximum.'),
    ('es', 'El texto es demasiado largo: como máximo 20000 caracteres.'),
    ('es_419', 'El texto es demasiado largo: como máximo 20000 caracteres.'),
    ('pt_BR', 'O texto é longo demais: no máximo 20000 caracteres.'),
    ('pt_PT', 'O texto é demasiado longo: no máximo 20000 caracteres.'),
])
def test_text_too_long_message_is_translated(app, locale: str, expected: str) -> None:
    from flask_babel import force_locale, gettext

    with app.test_request_context('/'), force_locale(locale):
        assert gettext('Текст слишком длинный: не больше %(limit)s символов.', limit=20000) == expected


def test_reported_problems_are_capped() -> None:
    _, problems = construction_problems(_construction_content(['press, it'] * 1 + [f'bad, {i}' for i in range(60)]))
    assert len(problems) == MAX_REPORTED_PROBLEMS + 1
    assert problems[-1].startswith('…и ещё ошибок: ')


def test_valid_group_fields_pass_the_validator() -> None:
    from app.curriculum.validators import LessonContentValidator

    content = {'prompt': 'Write.', 'min_words': 10, 'writing_mode': 'constructions', 'required_constructions': [
        {'label': 'Twice', 'variants': ['press the button twice'], 'exclude_variants': ["don't press"],
         'same_sentence': 'step'},
        {'label': 'You', 'variants': ['you press'], 'same_sentence': 'step'},
    ]}
    LessonContentValidator.validate('writing_prompt', content)


def test_live_check_and_grading_agree() -> None:
    """The live hint returns construction_status; /submit and native grading use evaluate."""
    policy = _policy({'label': 'Figure', 'variants': ['eight hour shift'], 'exclude_variants': ['a month']})
    text = 'We work an eight-hour shift every Saturday.'
    assert policy.construction_status(text) == [{'label': 'Figure', 'satisfied': True}]
    assert policy.evaluate(text, [])['missing_constructions'] == []
    assert policy.evaluate('We work an eight-hour shift a month.', [])['missing_constructions'] == ['Figure']
