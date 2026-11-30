import pytest

from app.curriculum.reading_passage import quoted_passage_line


@pytest.mark.parametrize(
    'explanation',
    [
        'Emma says "I’m from Australia."',
        'Emma says «I\'m  from Australia».',
        'Emma says “I’m from Australia.”',
        "Emma says 'I'm from Australia.'",
        'Emma says ‘I’m from Australia.’',
    ],
)
def test_unique_authored_quote_matches_original_line(explanation: str) -> None:
    line = "Hello! I'm from Australia, and I study here."
    assert quoted_passage_line(explanation, [line, 'David lives in Canada.']) == line


def test_unquoted_reference_requires_a_complete_authored_sentence() -> None:
    line = "Hello! My name is Emma. I'm from Australia."
    assert quoted_passage_line('Эмма говорит I’m from Australia — это Австралия.', [line]) == line
    assert quoted_passage_line('Эмма говорит I’m from Australia — это Австралия.',
                               ["I'm from Australia, and I study here."]) is None
    assert quoted_passage_line('Эмма говорит I’m from Australia.',
                               [line, "I'm from Australia and I study here."]) is None


@pytest.mark.parametrize(
    ('explanation', 'lines'),
    [
        ('She is from Australia.', ["I’m from Australia."]),
        ('She says “from Australia”.', ["I’m from Australia."]),
        ('She says “I’m from Australia.”', ["I’m from Australia.", "I’m from Australia."]),
        ('She says “I’m from Australia.”', ["I’m from Australia. I’m from Australia."]),
        ('“I’m from Australia.” and “David lives in Canada.”', ["I’m from Australia.", "David lives in Canada."]),
        ('She says “I’m from Australia.”', ["I’m from", "Australia."]),
        ('She says “I’m from Australia.”', ["I’m from Australian territory."]),
        ('She says “I’m from Australia.”', ["I’m from Australia's north."]),
        ('She says “we say we”', ['We say we say we.']),
    ],
)
def test_evidence_requires_one_unambiguous_complete_quote(explanation: str, lines: list[str]) -> None:
    assert quoted_passage_line(explanation, lines) is None
