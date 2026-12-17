"""Final test render: shuffled options, shuffled matching column, section
dividers, verdict-only mid-test feedback, resume on the first unanswered
question (lesson audit 2026-09-05, A9 / B17 / D-1..D-3).

The source JSON lists the correct option first in 48–70 % of option questions
and the template rendered them in source order; the matching right column was
merely reversed; the flatten dropped section boundaries; the mid-test feedback
revealed answers and explanations (and printed «Ответ не указан» for
listening_choice with the answer at index 0 and for matching); a reload after
answering N rolled the learner back to N.
"""
from __future__ import annotations

import json

import pytest

from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.curriculum.routes.grammar_quiz_lessons import _shuffle_question_options
from tests.conftest import unique_level_code

@pytest.fixture(autouse=True)
def isolated_final_projection(monkeypatch):
    # Renderer/projection coverage; actual plan ordering is tested separately.
    monkeypatch.setattr('app.api.native_lessons._guard_plan', lambda *args: 'curriculum')


def _practice_document(client, lesson):
    response = client.get(f'/curriculum/api/lesson/{lesson.id}/practice')
    assert response.status_code == 200, response.json
    return response.json['lesson']


@pytest.fixture()
def _module(db_session):
    level = CEFRLevel(code=unique_level_code(), name='Level', description='d', order=1)
    db_session.add(level)
    db_session.commit()
    module = Module(level_id=level.id, number=1, title='FT Module', description='d',
                    raw_content={'module': {'id': 1}})
    db_session.add(module)
    db_session.commit()
    return module


def _login(client, user):
    with client.session_transaction() as sess:
        sess['_user_id'] = user.get_id()
        sess['_fresh'] = True


def _content() -> dict:
    mc = [
        {'type': 'multiple_choice', 'question': f'Q{i}', 'options': [f'ans{i}', f'b{i}', f'c{i}', f'd{i}'],
         'correct': f'ans{i}', 'explanation': 'because'}
        for i in range(6)
    ]
    lc = [
        {'type': 'listening_choice', 'question': f'L{i}', 'audio': '[sound:x.mp3]',
         'options': [f'heard{i}', f'x{i}', f'y{i}', f'z{i}'], 'correct': f'heard{i}'}
        for i in range(4)
    ]
    matching = {
        'type': 'matching', 'instruction': 'Соотнесите',
        'pairs': [{'left': 'cat', 'right': 'кот'}, {'left': 'dog', 'right': 'пёс'},
                  {'left': 'cow', 'right': 'корова'}, {'left': 'hen', 'right': 'курица'}],
    }
    return {
        'test_sections': [
            {'title': 'Раздел 1: Vocabulary', 'exercises': mc},
            {'title': 'Listening', 'exercises': lc},
            {'title': 'Раздел 3: Matching', 'exercises': [matching]},
        ],
        'passing_score': 75,
    }


def _make_lesson(db_session, module) -> Lessons:
    lesson = Lessons(module_id=module.id, number=1, title='Final', type='final_test', content=_content())
    db_session.add(lesson)
    db_session.commit()
    return lesson


class TestOptionsShuffled:

    def test_answer_is_not_always_first_and_text_is_kept(self, app, db_session, _module, test_user, client):
        lesson = _make_lesson(db_session, _module)
        _login(client, test_user)
        page = client.get(f'/curriculum/lesson/{lesson.id}/final_test', follow_redirects=True)
        assert 'guided-practice.js' in page.text and 'finalTestData' not in page.text
        questions = _practice_document(client, lesson)['questions']
        option_qs = [q for q in questions if q.get('input') == 'choice']
        assert len(option_qs) == 10
        for index, q in enumerate(option_qs):
            expected = f'ans{index}' if index < 6 else f'heard{index - 6}'
            assert expected in [option['label'] for option in q['options']]
            assert not {'correct', 'correct_answer', 'answer', 'explanation'} & q.keys()
        assert any(q['options'][0]['label'] != 'correct' for q in option_qs), 'options rendered in source order'

    def test_source_ids_and_shuffled_order_survive_reloading(self, app, db_session, _module, test_user, client):
        lesson = _make_lesson(db_session, _module)
        _login(client, test_user)
        seen = set()
        for _ in range(6):
            questions = _practice_document(client, lesson)['questions']
            seen.add(tuple(tuple((o['value'], o['label']) for o in q['options']) for q in questions))
        assert len(seen) == 1  # A restored draft retains stable transport IDs.

    def test_lesson_content_is_not_mutated(self, app, db_session, _module, test_user, client):
        lesson = _make_lesson(db_session, _module)
        _login(client, test_user)
        client.get(f'/curriculum/lesson/{lesson.id}/final_test')
        db_session.expire_all()
        stored = db_session.get(Lessons, lesson.id).content
        for section in stored['test_sections']:
            for q in section['exercises']:
                if q.get('options'):
                    assert q['options'][0] == q['correct'], 'shuffle leaked into lesson.content'
                assert 'right_order' not in q and 'section_label' not in q


class TestShuffleHelper:

    def test_positional_answers_are_remapped(self):
        for _ in range(20):
            q = {'options': ['a', 'b', 'c', 'd'], 'correct_index': 0, 'correct': '2'}
            _shuffle_question_options(q)
            assert q['options'][q['correct_index']] == 'a'
            assert q['options'][int(q['correct'])] == 'c'

    def test_text_and_boolean_answers_are_untouched(self):
        q = {'options': ['a', 'b', 'c'], 'correct': 'b'}
        _shuffle_question_options(q)
        assert q['correct'] == 'b' and sorted(q['options']) == ['a', 'b', 'c']
        tf = {'type': 'true_false', 'correct': True}
        _shuffle_question_options(tf)
        assert tf == {'type': 'true_false', 'correct': True}


class TestMatchingColumnShuffled:

    def test_right_column_preserves_a_stable_permutation_and_pair_labels(self, app, db_session, _module, test_user, client):
        lesson = _make_lesson(db_session, _module)
        _login(client, test_user)
        orders = set()
        for _ in range(8):
            question = _practice_document(client, lesson)['questions'][10]
            ids = [option['value'] for option in question['options']]
            assert len(set(ids)) == 4 and all(len(value) == 24 for value in ids)
            assert set(ids).isdisjoint(option['value'] for option in question['left_options'])
            assert {o['label'] for o in question['options']} == {'кот', 'пёс', 'корова', 'курица'}
            orders.add(tuple(ids))
        assert len(orders) == 1


class TestSectionDividers:

    def test_dividers_and_labels(self, app, db_session, _module, test_user, client):
        lesson = _make_lesson(db_session, _module)
        _login(client, test_user)
        sections = [q['section'] for q in _practice_document(client, lesson)['questions']]
        assert sections == ['Раздел 1: Vocabulary'] * 6 + ['Listening'] * 4 + ['Раздел 3: Matching']


class TestResumeAdversarial:

    def test_resume_drops_snapshot_verdicts_and_retains_editable_learner_input(
        self, app, db_session, _module, test_user, client
    ):
        from app.api.native_lessons import _digest, _signer

        lesson = _make_lesson(db_session, _module)

        def sign_origin(saved_answers: list[dict]) -> str:
            return _signer().dumps({
                'purpose': 'legacy_final_draft', 'user': test_user.id, 'lesson': lesson.id,
                'lesson_type': 'final_test', 'revision': _digest(lesson.content),
                'answers_digest': _digest(saved_answers),
            })

        answers = [
            {'value': 'ans0', 'text': 'ans0', 'correct': True},
            {'value': 'wrong', 'text': 'wrong', 'correct': False},
            {'value': 'ans2', 'text': 'ans2', 'correct': True},
        ]
        progress = LessonProgress(
            user_id=test_user.id,
            lesson_id=lesson.id,
            status='in_progress',
            data={
                'current_question': 0,
                'answers': answers,
                'correct_answers': 999,
                'total_questions': 11,
            },
        )
        db_session.add(progress)
        db_session.commit()
        _login(client, test_user)

        assert 'resume_answers' not in _practice_document(client, lesson)
        progress.data = {**progress.data, '_native_legacy_draft_origin': sign_origin(answers)}
        db_session.commit()

        document = _practice_document(client, lesson)
        expected = {qid: next(option['value'] for option in document['questions'][int(qid)]['options']
                              if option['label'] == answers[int(qid)]['value']) for qid in ('0', '2')}
        assert document['resume_answers'] == expected
        assert 'correct_answers' not in document and 'feedback' not in document
        all_answers = [{'value': q['options'][0]['label'], 'correct': True}
                       for q in document['questions'][:10]]
        all_answers.append({'value': 'display', 'correct': True, 'pairs': [
            {'left': 'cat', 'right': 'пёс', 'correct': True}, {'left': 'dog', 'right': 'кот', 'correct': True},
            {'left': 'cow', 'right': 'курица', 'correct': True}, {'left': 'hen', 'right': 'корова', 'correct': True}]})
        progress.data = {
            'current_question': 0,
            'answers': all_answers,
            'correct_answers': -50,
            'total_questions': 11,
            '_native_legacy_draft_origin': progress.data['_native_legacy_draft_origin'],
        }
        db_session.commit()

        assert 'resume_answers' not in _practice_document(client, lesson)
        progress.data = {**progress.data, '_native_legacy_draft_origin': sign_origin(all_answers)}
        db_session.commit()

        restored = _practice_document(client, lesson)
        assert len(restored['resume_answers']) == 11
        match = restored['questions'][10]
        left = {option['label']: option['value'] for option in match['left_options']}
        right = {option['label']: option['value'] for option in match['options']}
        assert json.loads(restored['resume_answers']['10']) == {
            left[pair['left']]: right[pair['right']] for pair in all_answers[10]['pairs']
        }
        assert 'correct_answers' not in restored and not restored['immediate_feedback']


class TestProgressEndpointCannotCompleteAFinalTest:
    """Review of item 2 (Codex): final_test was missing from _SERVER_GRADED_TYPES,
    so a bare POST to /api/lesson/<id>/progress closed the module test past the
    grader and the attempt limit."""

    def test_forged_completion_is_stripped(self, app, db_session, _module, test_user, client):
        lesson = _make_lesson(db_session, _module)
        _login(client, test_user)
        resp = client.post(f'/curriculum/api/lesson/{lesson.id}/progress',
                           json={'status': 'completed', 'score': 100})
        assert resp.status_code == 200
        db_session.expire_all()
        progress = LessonProgress.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).first()
        assert progress is not None
        assert progress.status != 'completed'
        assert not progress.score

    def test_in_progress_snapshot_is_still_saved(self, app, db_session, _module, test_user, client):
        """saveProgress() from the test page keeps working — only completion is gated."""
        lesson = _make_lesson(db_session, _module)
        _login(client, test_user)
        snapshot = {'current_question': 2, 'answers': [{'value': 'ans0', 'text': 'ans0', 'correct': True}],
                    'correct_answers': 1, 'total_questions': 11}
        resp = client.post(f'/curriculum/api/lesson/{lesson.id}/progress',
                           json={'status': 'in_progress', 'data': snapshot})
        assert resp.status_code == 200
        db_session.expire_all()
        progress = LessonProgress.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).first()
        assert progress.status == 'in_progress'
        assert progress.data['current_question'] == 2
        assert progress.data['answers'][0]['correct'] is True
