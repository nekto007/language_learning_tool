"""Tests for authored Writing completion policy independent of transport."""

import pytest

from app.curriculum.writing_policy import WritingPolicy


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
