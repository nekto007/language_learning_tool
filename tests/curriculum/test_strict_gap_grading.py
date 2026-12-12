from types import SimpleNamespace

import pytest

from app.curriculum.grading import (
    grade_gap_answer, grade_sentence_completion, process_final_test_submission,
    process_grammar_submission, process_quiz_submission,
)
from app.grammar_lab.guided_learning import check_answer
from app.grammar_lab.services.grader import GrammarExerciseGrader


@pytest.mark.parametrize('given,key,accepted,typo', [
    ('  BEAUTIFUL!  ', 'beautiful', True, False),
    ('he isn’t', 'he is not', True, False),
    ('my mom', 'my mum', True, False),
    ('beautifull', 'beautiful', True, True),
    ('restaurnt', 'restaurant', True, True),
    ('our', 'your', False, False),
    ('its', "it's", False, False),
    ("it's", 'its', False, False),
    ('Kate', "Kate's", False, False),
    ('That', "That's", False, False),
    ('gos', 'goes', False, False),
    ('then', 'than', False, False),
    ('where', 'were', False, False),
    ('where', "we're", False, False),
    ('cat', 'cats', False, False),
    ('walk', 'walked', False, False),
    ('dont', "don't", False, False),
    ("the girls' books", "the girl's books", False, False),
    ('a beautifull day', 'a beautiful day', False, False),
])
def test_shared_gap_policy(given, key, accepted, typo):
    row = {'type': 'fill_blank', 'correct_answer': key}
    exercise = SimpleNamespace(id=1, exercise_type='fill_blank', content=row)
    q = {'id': '0', 'input': 'text', 'prompt': 'Complete'}
    results = [
        grade_gap_answer(given, [key]),
        grade_sentence_completion([given], [{'answer': key}])['item_results'][0],
        process_grammar_submission([row], {'0': given})['feedback']['0'],
        process_quiz_submission([row], {'0': given})['feedback']['0'],
        process_final_test_submission([row], {'0': given})['feedback']['0'],
        GrammarExerciseGrader().grade(exercise, given),
        check_answer(row, q, given),
    ]
    for result in results:
        correct = result.get('correct', result.get('is_correct', result.get('status') == 'correct'))
        assert (correct, result['typo'], result['expected']) == (accepted, typo, key)
        assert bool(result['diff']) == (typo or not accepted)


def test_alternative_and_closest_diff():
    row = {'type': 'fill_blank', 'correct_answer': 'pleasant', 'alternative_answers': ['beautiful']}
    assert process_quiz_submission([row], {'0': 'beautiful'})['correct_answers'] == 1
    result = grade_gap_answer('beautifull', ['pleasant', 'beautiful'])
    assert result['expected'] == 'pleasant'
    assert result['diff'] == [{'text': 'beautiful', 'kind': 'equal'}, {'text': 'l', 'kind': 'extra'}]
    assert grade_gap_answer('Kate', ["Kate's"])['diff'][-1] == {'text': "'s", 'kind': 'missing'}
    assert grade_gap_answer('hallo', ['hello'])['diff'][1] == {'text': 'a', 'kind': 'wrong'}


def test_dictionary_word_is_not_a_typo(db_session):
    from app.words.models import CollectionWords

    db_session.add(CollectionWords(english_word='plane'))
    db_session.flush()
    assert grade_gap_answer('plane', ['place'])['correct'] is False
