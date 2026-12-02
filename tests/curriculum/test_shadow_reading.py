"""Tests for the shadow reading lesson type.

Task 54: Shadow reading exercise type — validator, template, route, XP mapping.
"""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.curriculum.validators import LessonContentValidator
from app.daily_plan.linear.xp import LESSON_TYPE_TO_SOURCE
from tests.conftest import unique_level_code


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_shadow_reading_lesson(db_session) -> Lessons:
    level = CEFRLevel(
        code=unique_level_code(), name="Level", description="d", order=1
    )
    db_session.add(level)
    db_session.commit()
    module = Module(
        level_id=level.id,
        number=1,
        title="Test Module",
        description="d",
        raw_content={"module": {"id": 1}},
    )
    db_session.add(module)
    db_session.commit()
    lesson = Lessons(
        module_id=module.id,
        number=1,
        title="Shadow Reading Test",
        type="shadow_reading",
        content={
            "audio_url": "/static/audio/test.mp3",
            "text": "The quick brown fox jumps over the lazy dog.",
            "translation": "Быстрая коричневая лиса прыгает через ленивую собаку.",
        },
    )
    db_session.add(lesson)
    db_session.commit()
    return lesson


def _login(client, user):
    with client.session_transaction() as sess:
        sess["_user_id"] = user.get_id()
        sess["_fresh"] = True


def _read_template() -> str:
    p = (
        Path(__file__).parent.parent.parent
        / "app"
        / "templates"
        / "curriculum"
        / "lessons"
        / "shadow_reading.html"
    )
    return p.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Validator tests
# ---------------------------------------------------------------------------

class TestShadowReadingValidator:
    def test_valid_payload_passes(self):
        ok, err, data = LessonContentValidator.validate(
            'shadow_reading',
            {
                'audio_url': '/audio/test.mp3',
                'text': 'Hello world.',
                'translation': 'Привет мир.',
            },
        )
        assert ok is True
        assert err is None

    def test_missing_audio_url_fails(self):
        with pytest.raises(Exception):
            LessonContentValidator.validate(
                'shadow_reading',
                {'text': 'Hello.', 'translation': 'Привет.'},
            )

    def test_missing_text_fails(self):
        with pytest.raises(Exception):
            LessonContentValidator.validate(
                'shadow_reading',
                {'audio_url': '/audio/a.mp3', 'translation': 'Привет.'},
            )

    def test_missing_translation_fails(self):
        with pytest.raises(Exception):
            LessonContentValidator.validate(
                'shadow_reading',
                {'audio_url': '/audio/a.mp3', 'text': 'Hello.'},
            )

    def test_extra_fields_allowed(self):
        ok, _, _ = LessonContentValidator.validate(
            'shadow_reading',
            {
                'audio_url': '/audio/a.mp3',
                'text': 'Hello.',
                'translation': 'Привет.',
                'some_extra_field': 'ignored',
            },
        )
        assert ok is True


# ---------------------------------------------------------------------------
# XP mapping test
# ---------------------------------------------------------------------------

class TestShadowReadingXPMapping:
    def test_shadow_reading_maps_to_linear_curriculum_use(self):
        assert LESSON_TYPE_TO_SOURCE.get('shadow_reading') == 'linear_curriculum_use'

    def test_linear_curriculum_use_in_linear_xp(self):
        from app.achievements.xp_service import LINEAR_XP
        assert 'linear_curriculum_use' in LINEAR_XP
        assert LINEAR_XP['linear_curriculum_use'] == 25


# ---------------------------------------------------------------------------
# Template tests
# ---------------------------------------------------------------------------

class TestShadowReadingTemplate:
    def test_template_exists(self):
        tpl = _read_template()
        assert len(tpl) > 100

    def test_template_has_three_phases(self):
        tpl = _read_template()
        assert 'phase-1' in tpl
        assert 'phase-2' in tpl
        assert 'phase-3' in tpl

    def test_audio_element_present(self):
        tpl = _read_template()
        assert '<audio' in tpl

    def test_self_assess_three_button_present(self):
        """Self-assessment is a 3-button radio group (Легко/Нормально/Сложно)
        rather than a binary checkbox — gives finer feedback for honor-system
        speaking practice."""
        tpl = _read_template()
        assert 'sr-assess-btn' in tpl
        assert 'data-rating="easy"' in tpl
        assert 'data-rating="ok"' in tpl
        assert 'data-rating="hard"' in tpl

    def test_submit_button_disabled_initially(self):
        tpl = _read_template()
        assert 'disabled' in tpl
        assert 'submitShadowReading()' in tpl

    def test_phase2_starts_locked(self):
        tpl = _read_template()
        # Phase cards now carry locked state via data-state, with phase 1
        # active and phases 2/3 locked.
        assert 'data-state="locked"' in tpl
        assert 'phase-2' in tpl

    def test_self_assess_required_before_submit(self):
        """Submit must be disabled until the learner picks a rating."""
        tpl = _read_template()
        # JS: submitBtn.disabled = !assessRating
        assert 'submitBtn.disabled = !assessRating' in tpl

    def test_template_shows_translation(self):
        tpl = _read_template()
        assert 'translation' in tpl

    def test_phase_transition_js_present(self):
        tpl = _read_template()
        assert 'goToPhase2()' in tpl
        assert 'goToPhase3()' in tpl

    def test_no_recording_js(self):
        tpl = _read_template()
        # No SpeechRecognition API called — honor system only
        assert 'SpeechRecognition' not in tpl
        assert 'mediaDevices' not in tpl

    # Task 62 additions
    def test_loop_toggle_button_present(self):
        tpl = _read_template()
        assert 'loop-toggle' in tpl
        assert 'toggleLoop()' in tpl

    def test_loop_localStorage_key_referenced(self):
        tpl = _read_template()
        assert 'shadow_loop_enabled' in tpl

    def test_retry_button_present(self):
        tpl = _read_template()
        assert 'retry-btn' in tpl
        assert 'retryAssess()' in tpl

    def test_retry_resets_self_assess_in_js(self):
        """retryAssess() must clear the chosen rating and re-disable submit."""
        tpl = _read_template()
        assert "assessRating = ''" in tpl
        assert 'sr-assess-btn--selected' in tpl  # class removed on retry

    def test_word_highlighting_guard_present(self):
        # initWordHighlighting must handle empty wordTimestamps gracefully
        tpl = _read_template()
        assert 'initWordHighlighting' in tpl
        assert 'wordTimestamps.length === 0' in tpl

    def test_word_timestamps_js_variable(self):
        tpl = _read_template()
        assert 'wordTimestamps' in tpl
        assert 'words | tojson' in tpl

    def test_word_spans_conditional_in_template(self):
        tpl = _read_template()
        assert 'shadow-word' in tpl
        assert 'data-start' in tpl
        assert 'data-end' in tpl

    def test_loop_modifies_phase_end_handlers(self):
        tpl = _read_template()
        # onPhase1End and onPhase2End must check loopEnabled
        assert 'loopEnabled' in tpl


# ---------------------------------------------------------------------------
# Route tests — GET
# ---------------------------------------------------------------------------

class TestShadowReadingRoute:
    def test_get_returns_200(self, app, db_session, test_user, client):
        lesson = _make_shadow_reading_lesson(db_session)
        _login(client, test_user)
        resp = client.get(f"/learn/{lesson.id}/")
        assert resp.status_code == 200

    def test_get_creates_in_progress_record(self, app, db_session, test_user, client):
        lesson = _make_shadow_reading_lesson(db_session)
        _login(client, test_user)
        client.get(f"/learn/{lesson.id}/")
        progress = LessonProgress.query.filter_by(
            user_id=test_user.id, lesson_id=lesson.id
        ).first()
        assert progress is not None
        assert progress.status == "in_progress"

    def test_lesson_detail_redirects_to_learn(
        self, app, db_session, test_user, client
    ):
        lesson = _make_shadow_reading_lesson(db_session)
        _login(client, test_user)
        resp = client.get(f"/curriculum/lesson/{lesson.id}", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.location.split("?")[0] == f"/learn/{lesson.id}/"

    def test_wrong_type_redirects(
        self, app, db_session, test_user, client, test_lesson_vocabulary
    ):
        _login(client, test_user)
        resp = client.get(
            f"/curriculum/lesson/{test_lesson_vocabulary.id}/shadow-reading"
        )
        assert resp.status_code in (302, 400)


# ---------------------------------------------------------------------------
# Route tests — POST submit
# ---------------------------------------------------------------------------

class TestShadowReadingSubmit:
    def _submit(self, client, lesson_id: int, self_assessed: bool):
        return client.post(
            f"/curriculum/api/lesson/{lesson_id}/submit",
            json={"self_assessed": self_assessed, "lesson_type": "shadow_reading"},
            content_type="application/json",
        )

    def test_self_assessed_true_returns_completed(
        self, app, db_session, test_user, client
    ):
        lesson = _make_shadow_reading_lesson(db_session)
        _login(client, test_user)
        client.get(f"/learn/{lesson.id}/")
        resp = self._submit(client, lesson.id, True)
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["completed"] is True

    def test_self_assessed_false_not_completed(
        self, app, db_session, test_user, client
    ):
        lesson = _make_shadow_reading_lesson(db_session)
        _login(client, test_user)
        client.get(f"/learn/{lesson.id}/")
        resp = self._submit(client, lesson.id, False)
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["completed"] is False

    def test_self_assessed_true_marks_lesson_completed(
        self, app, db_session, test_user, client
    ):
        lesson = _make_shadow_reading_lesson(db_session)
        _login(client, test_user)
        client.get(f"/learn/{lesson.id}/")
        self._submit(client, lesson.id, True)
        progress = LessonProgress.query.filter_by(
            user_id=test_user.id, lesson_id=lesson.id
        ).first()
        assert progress is not None
        assert progress.status == "completed"

    def test_unauthenticated_submit_redirects(self, app, db_session, client):
        lesson = _make_shadow_reading_lesson(db_session)
        resp = client.post(
            f"/curriculum/api/lesson/{lesson.id}/submit",
            json={"self_assessed": True, "lesson_type": "shadow_reading"},
        )
        assert resp.status_code in (302, 401, 403)


@pytest.mark.parametrize('rating', ['easy', 'ok', 'hard'])
def test_verified_shadow_round(client, db_session, test_user, second_user, monkeypatch, rating):
    from app.curriculum import shadow_playback
    from app.curriculum.models import LessonAttempt

    lesson = _make_shadow_reading_lesson(db_session)
    _login(client, test_user)
    base = f'/curriculum/api/lesson/{lesson.id}'
    clock = [10_000]
    recording = shadow_playback.Recording('/static/audio/test.mp3', 8000, 'test-recording')
    monkeypatch.setattr(shadow_playback, 'recording_for', lambda _: recording)
    monkeypatch.setattr(shadow_playback, '_now_ms', lambda: clock[0])

    def post(action: str, stream: dict | None = None, status: int = 200, **details: object) -> dict:
        if stream is not None:
            details.update(attempt=stream['attempt'], stream=stream['stream'])
        response = client.post(base + '/shadow-playback', json={'action': action, **details})
        assert response.status_code == status, response.get_json()
        return response.get_json()

    direct = client.post(base + '/submit', json={'self_assessed': True})
    assert direct.status_code == 409
    assert direct.json['error'] == 'shadow_playback_required'
    first = post('open')
    assert post('move', first, status=409, target=2)['error'] == 'playback_incomplete'
    assert post('save', first, status=400, step=1, elapsed_ms=8000, position_ms=8000,
                sequence=1, full_plays=1, ranges=[[0, 8000]])['error'] == 'invalid_playback'
    clock[0] += 4000
    partial = post('save', first, step=1, elapsed_ms=4000, position_ms=4000, sequence=1,
                   full_plays=0, ranges=[[0, 4000]])
    assert not partial['phases'][0]['ready']
    second_tab = post('open')
    assert second_tab['phases'][0]['position_ms'] == 4000
    assert post('move', first, status=409, target=2)['error'] == 'playback_changed'

    with pytest.raises(ValueError, match='playback_changed'):
        shadow_playback.handle(lesson, second_user.id, {
            'action': 'move', 'target': 2, 'attempt': second_tab['attempt'], 'stream': second_tab['stream'],
        })

    clock[0] += 3900
    before_end = post('save', second_tab, step=1, elapsed_ms=3900, position_ms=7900, sequence=1,
                      full_plays=0, ranges=[[4000, 7900]])
    assert not before_end['phases'][0]['ready']
    assert post('move', second_tab, status=409, target=2)['error'] == 'playback_incomplete'
    clock[0] += 100
    post('save', second_tab, step=1, elapsed_ms=4000, position_ms=8000, sequence=2,
         full_plays=0, ranges=[[4000, 8000]])
    phase2 = post('move', second_tab, target=2)
    assert [phase['ready'] for phase in phase2['phases']] == [True, False]
    assert post('finish', phase2, status=409, rating=rating)['error'] == 'playback_incomplete'
    clock[0] += 8000
    post('save', phase2, step=2, elapsed_ms=8000, position_ms=8000, sequence=1,
         full_plays=1, ranges=[[0, 8000]])
    back = post('move', phase2, target=1)
    assert [phase['ready'] for phase in back['phases']] == [True, True]
    phase3 = post('move', post('move', back, target=2), target=3)

    result = post('finish', phase3, rating=rating)
    assert result['xp_awarded'] == 25
    assert result['played_ms'] == 16_000
    assert result['full_plays'] == 1
    assert 'score' not in result
    assert post('finish', phase3, rating=rating) == result
    assert LessonAttempt.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).count() == 1
    assert LessonProgress.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).one().last_score is None
    assert post('open', status=409)['error'] == 'playback_changed'
    reopened = post('open', replay=True)
    assert reopened['attempt'] != phase3['attempt']
    assert [phase['ready'] for phase in reopened['phases']] == [False, False]
