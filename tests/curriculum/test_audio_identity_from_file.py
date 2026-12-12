"""Playback checks identify a recording by the file actually served.

Audio is re-voiced on the server without a code release. A committed manifest
whose hash no longer matches used to make every such question unplayable.
"""
import hashlib
from pathlib import Path

import pytest
from flask import Flask

from app.curriculum import listening_playback, quiz_audio
from app.curriculum.mp3_duration import mp3_duration_ms

# MPEG-1 Layer III, 128 kbps, 44.1 kHz, no padding: 417-byte frames of 1152 samples.
_HEADER = bytes((0xFF, 0xFB, 0x90, 0x00))
_FRAME = _HEADER + bytes(413)


def _mp3(frames: int, *, info_frame: bool = False, id3: bool = False) -> bytes:
    body = b''
    if info_frame:
        body += _HEADER + bytes(32) + b'Info' + bytes(377)
    body += _FRAME * frames
    if id3:
        body = b'ID3\x04\x00\x00\x00\x00\x00\x0a' + bytes(10) + body
    return body


def _ms(frames: int) -> int:
    return round(frames * 1152 * 1000 / 44100)


def test_duration_counts_audio_frames_only(tmp_path: Path) -> None:
    plain = tmp_path / 'plain.mp3'
    plain.write_bytes(_mp3(40))
    tagged = tmp_path / 'tagged.mp3'
    tagged.write_bytes(_mp3(40, info_frame=True, id3=True))
    junk = tmp_path / 'junk.mp3'
    junk.write_bytes(b'not audio' * 50)

    assert mp3_duration_ms(plain) == _ms(40)
    # The Xing/Info header frame and the ID3 tag are not playable audio.
    assert mp3_duration_ms(tagged) == _ms(40)
    assert mp3_duration_ms(junk) is None


@pytest.fixture
def static_audio(app: Flask, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / 'audio').mkdir()
    monkeypatch.setattr(app, 'static_folder', str(tmp_path))
    listening_playback._file_identity.cache_clear()
    return tmp_path / 'audio'


def test_stale_manifest_is_replaced_by_the_served_file(app: Flask, static_audio: Path) -> None:
    clip = static_audio / 'clip.mp3'
    clip.write_bytes(_mp3(30))
    digest = hashlib.sha256(clip.read_bytes()).hexdigest()

    with app.test_request_context():
        exact = listening_playback.verified_recording('/static/audio/clip.mp3', 999, digest)
        stale = listening_playback.verified_recording('/static/audio/clip.mp3', 999, 'old-hash')
        unknown = listening_playback.verified_recording('/static/audio/clip.mp3')

    # A matching manifest is trusted as before; a stale or missing one is measured.
    assert exact == listening_playback.Recording('/static/audio/clip.mp3', 999, digest)
    assert stale == unknown == listening_playback.Recording('/static/audio/clip.mp3', _ms(30), digest)


def test_only_existing_mp3_files_under_static_audio_are_served(app: Flask, static_audio: Path) -> None:
    (static_audio.parent / 'secret.mp3').write_bytes(_mp3(5))
    (static_audio / 'broken.mp3').write_bytes(b'not audio')

    with app.test_request_context():
        assert listening_playback.verified_recording('/static/audio/../secret.mp3') is None
        assert listening_playback.verified_recording('/static/secret.mp3') is None
        assert listening_playback.verified_recording('/static/audio/missing.mp3') is None
        assert listening_playback.verified_recording('/static/audio/broken.mp3') is None
        assert listening_playback.verified_recording(None) is None


def test_quiz_question_with_audio_outside_the_overlay_is_playable(app: Flask, static_audio: Path) -> None:
    (static_audio / 'A1M1L6_ex1_support_v1.mp3').write_bytes(_mp3(26))

    with app.test_request_context():
        recording = quiz_audio.quiz_recording({'audio_url': '/static/audio/A1M1L6_ex1_support_v1.mp3'})
        missing = quiz_audio.quiz_recording({'audio_url': None})

    assert recording is not None and recording.duration == _ms(26)
    assert missing is None
