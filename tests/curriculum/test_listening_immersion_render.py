"""Tests for the dedicated listening_immersion lesson template (Task 5)."""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from tests.conftest import unique_level_code


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_listening_immersion_lesson(db_session, *, content=None) -> Lessons:
    if content is None:
        content = {
            "text": "Hello, how are you?\nI'm fine, thanks.",
            "audio": "lesson_audio.mp3",
            "translation": "Привет, как дела? Я в порядке, спасибо.",
            "title": "Greetings",
        }
    level = CEFRLevel(code=unique_level_code(), name="Level", description="d", order=1)
    db_session.add(level)
    db_session.commit()
    module = Module(
        level_id=level.id,
        number=1,
        title="Listening Module",
        description="d",
        raw_content={"module": {"id": 1}},
    )
    db_session.add(module)
    db_session.commit()
    lesson = Lessons(
        module_id=module.id,
        number=1,
        title="Listening Immersion",
        type="listening_immersion",
        content=content,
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
        / "app" / "templates" / "curriculum" / "lessons"
        / "listening_immersion.html"
    )
    return p.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Template structure
# ---------------------------------------------------------------------------

class TestListeningImmersionTemplate:
    def test_template_exists(self):
        tpl = _read_template()
        assert len(tpl) > 200

    def test_uses_lesson_shell(self):
        tpl = _read_template()
        assert "lesson-shell" in tpl
        assert "lesson-shell__header" in tpl
        assert "lesson-shell__body" in tpl
        assert "lesson-shell__actions" in tpl

    def test_audio_player_present(self):
        tpl = _read_template()
        assert 'id="listening-audio"' in tpl

    def test_audio_speed_controls_present(self):
        tpl = _read_template()
        assert 'id="audio-speed-controls"' in tpl

    def test_transcript_toggle_present(self):
        tpl = _read_template()
        assert 'id="transcript-toggle-btn"' in tpl
        assert 'id="transcript-content"' in tpl

    def test_self_assess_checkbox_present(self):
        tpl = _read_template()
        assert 'id="li-self-cb"' in tpl

    def test_submit_payload_includes_self_assessed(self):
        tpl = _read_template()
        assert "self_assessed: true" in tpl
        assert "lesson_type: 'listening_immersion'" in tpl

    def test_submit_endpoint(self):
        tpl = _read_template()
        assert "/curriculum/api/lesson/" in tpl
        assert "/submit" in tpl

    def test_uses_global_completion_helper(self):
        """Listening immersion uses the shared showLessonCompletion() helper
        from lesson_base_template instead of a custom result region — so the
        completion UI (icon, title, CTAs) is consistent with every other
        lesson type."""
        tpl = _read_template()
        assert "showLessonCompletion(" in tpl


# ---------------------------------------------------------------------------
# Route tests — GET
# ---------------------------------------------------------------------------

class TestListeningImmersionRoute:
    def test_get_returns_200(self, app, db_session, test_user, client):
        lesson = _make_listening_immersion_lesson(db_session)
        _login(client, test_user)
        resp = client.get(f"/learn/{lesson.id}/")
        assert resp.status_code == 200

    def test_get_includes_audio_url(self, app, db_session, test_user, client, monkeypatch):
        from app.curriculum.listening_playback import Recording
        monkeypatch.setattr("app.curriculum.routes.listening_playback.recording_for",
                            lambda _: Recording("/static/audio/lesson_audio.mp3", 60000, "audio"))
        lesson = _make_listening_immersion_lesson(db_session)
        _login(client, test_user)
        resp = client.get(f"/learn/{lesson.id}/")
        body = resp.get_data(as_text=True)
        assert "lesson_audio.mp3" in body

    def test_get_includes_translation(self, app, db_session, test_user, client):
        lesson = _make_listening_immersion_lesson(db_session)
        _login(client, test_user)
        resp = client.get(f"/learn/{lesson.id}/")
        body = resp.get_data(as_text=True)
        assert "Привет" in body or "Я в порядке" in body

    def test_lesson_detail_redirects_to_learn(
        self, app, db_session, test_user, client
    ):
        lesson = _make_listening_immersion_lesson(db_session)
        _login(client, test_user)
        resp = client.get(f"/curriculum/lesson/{lesson.id}", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.location.split("?")[0] == f"/learn/{lesson.id}/"

    def test_get_creates_progress(self, app, db_session, test_user, client):
        lesson = _make_listening_immersion_lesson(db_session)
        _login(client, test_user)
        client.get(f"/learn/{lesson.id}/")
        progress = LessonProgress.query.filter_by(
            user_id=test_user.id, lesson_id=lesson.id
        ).first()
        assert progress is not None
        assert progress.status == "in_progress"

    def test_unauthenticated_redirects(self, app, db_session, client):
        lesson = _make_listening_immersion_lesson(db_session)
        resp = client.get(f"/learn/{lesson.id}/")
        assert resp.status_code in (302, 401, 403)


# ---------------------------------------------------------------------------
# Submit tests
# ---------------------------------------------------------------------------

class TestListeningImmersionSubmit:
    @pytest.fixture
    def playback(self, db_session, test_user, client, monkeypatch):
        from app.curriculum import listening_playback as engine
        from app.curriculum.routes import listening_playback as routes

        lesson = _make_listening_immersion_lesson(db_session)
        _login(client, test_user)
        recording = engine.Recording('/static/audio/lesson_audio.mp3', 60000, 'fixed-audio')
        monkeypatch.setattr(engine, 'recording_for', lambda _: recording)
        monkeypatch.setattr(routes, 'recording_for', lambda _: recording)
        self.clock = 1000000
        monkeypatch.setattr(engine, '_now_ms', lambda: self.clock)
        self.endpoint = f'/curriculum/api/lesson/{lesson.id}/listening-playback'
        self.submit = f'/curriculum/api/lesson/{lesson.id}/submit'
        self.client = client
        response = client.post(self.endpoint, json={'action': 'open'})
        assert response.status_code == 200
        self.stream = response.json['stream']
        return lesson

    def save(self, sequence: int, elapsed: int, ranges: list, stream: str | None = None):
        return self.client.post(self.endpoint, json={
            'action': 'save', 'stream': stream or self.stream, 'sequence': sequence,
            'elapsed_ms': elapsed, 'ranges': ranges, 'position_ms': 58000, 'mode': 'translation',
        })

    def finish(self):
        return self.client.post(self.submit, json={'playback_stream': self.stream})

    def test_seek_repeats_and_incomplete_coverage_do_not_complete(self, playback):
        assert self.client.post(self.submit, json={'self_assessed': True}).status_code == 409
        assert self.save(1, 0, []).json['covered_ms'] == 0
        self.clock += 35000
        assert self.save(2, 30000, [[0, 3000]] * 10).json['covered_ms'] == 3000
        assert self.finish().status_code == 409

    def test_full_at_1_5x_grants_xp_once_and_replay_starts_fresh(self, playback, test_user):
        from app.curriculum.models import DailyStudyMinutes, ListeningAttempt

        self.clock += 40000
        assert self.save(1, 40000, [[0, 60000]]).json['ready'] is True
        first = self.finish()
        assert first.status_code == 200 and first.json['completed'] is True
        result = first.json['listening_playback']
        assert result['covered_ms'] == 60000 and result['played_ms'] == 40000
        assert result['course_xp'] > 0 and result['listening_xp'] > 0
        assert self.finish().json['listening_playback'] == result
        attempts = ListeningAttempt.query.filter_by(user_id=test_user.id, lesson_id=playback.id)
        assert attempts.count() == 1 and attempts.one().score is None
        assert attempts.one().playback_ms == 40000
        assert DailyStudyMinutes.query.filter_by(user_id=test_user.id).count() == 0

        opened = self.client.post(self.endpoint, json={'action': 'open', 'replay': True})
        assert opened.json['covered_ms'] == 0
        previous = self.stream
        self.stream = opened.json['stream']
        assert previous != self.stream
        self.clock += 60000
        self.save(1, 60000, [[0, 60000]])
        second = self.finish().json['listening_playback']
        assert second['course_xp'] == second['listening_xp'] == 0
        assert attempts.count() == 2

    def test_removed_course_progress_invalidates_finished_playback(self, playback, test_user, db_session):
        self.clock += 40000
        assert self.save(1, 40000, [[0, 60000]]).json['ready'] is True
        assert self.finish().json['completed'] is True
        progress = LessonProgress.query.filter_by(user_id=test_user.id, lesson_id=playback.id).one()
        db_session.delete(progress)
        db_session.commit()

        assert self.finish().json['error'] == 'playback_changed'
        reopened = self.client.post(self.endpoint, json={'action': 'open'}).json
        assert reopened['ready'] is False
        assert reopened['covered_ms'] == 0
        assert reopened['stream'] != self.stream

    def test_resume_restores_position_mode_and_unique_coverage(self, playback):
        self.clock += 20000
        assert self.save(1, 20000, [[0, 15000]]).json['covered_ms'] == 15000
        reopened = self.client.post(self.endpoint, json={'action':'open'})
        assert reopened.json['position_ms'] == 58000
        assert reopened.json['mode'] == 'translation'
        assert reopened.json['played_ms'] == 20000
        assert self.save(2, 20000, []).status_code == 409
        self.stream = reopened.json['stream']
        self.clock += 30000
        result = self.save(1, 30000, [[15000,60000]])
        assert result.json['ready'] is True and result.json['played_ms'] == 50000

    def test_server_rejects_bad_ranges_and_client_clock_jump(self, playback):
        assert self.save(1, 0, [[0, 60000]]).status_code == 400
        assert self.save(1, 40000, [[0, 60000]]).status_code == 400
        self.clock += 1000
        assert self.save(1, 1000, [[-7, 1000]]).status_code == 400
        assert self.save(1, 1000, [[0, 1000]]).json['covered_ms'] == 1000


# ---------------------------------------------------------------------------
# text_lesson no longer accepts listening_immersion
# ---------------------------------------------------------------------------

class TestTextLessonNoLongerHandlesListeningImmersion:
    def test_text_route_rejects_listening_immersion(
        self, app, db_session, test_user, client
    ):
        lesson = _make_listening_immersion_lesson(db_session)
        _login(client, test_user)
        # Directly hitting the legacy text route with a listening_immersion lesson
        # should now abort 400 (or redirect — anyway not a 200 render).
        resp = client.get(f"/curriculum/lesson/{lesson.id}/text")
        assert resp.status_code in (400, 302, 404)
