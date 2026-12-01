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
