"""Listening Quiz playback verification for the current correction step."""

from functools import lru_cache
import json
from pathlib import Path
from time import time_ns

from app.api.native_lessons import NativeLessonError, _signer
from app.curriculum.listening_playback import Recording, merge_ranges, verified_recording

# Browser and file metadata can disagree by a fraction of an MPEG audio frame.
EDGE_MS = 60
MAX_RATE = 1.5


@lru_cache(maxsize=1)
def _metadata() -> dict:
    return json.loads(Path(__file__).with_name('listening_quiz_audio.json').read_text(encoding='utf-8'))


def quiz_recording(question: dict) -> Recording | None:
    url = question.get('audio_url')
    # The overlay is a shortcut; new or re-voiced files are measured on the server.
    return verified_recording(url, *_metadata().get(url, (None, None)))


def _identity(sealed: dict, question_id: str, step: int, recording: Recording) -> list:
    return [sealed['user'], sealed['lesson'], sealed['nonce'], question_id, step, recording.revision]


def start_receipt(sealed: dict, question: dict, step: int) -> str:
    recording = quiz_recording(question)
    if not recording:
        raise NativeLessonError('quiz_audio_unavailable', 409)
    return _signer().dumps({
        'quiz_audio': _identity(sealed, question['id'], step, recording),
        'started_ms': time_ns() // 1_000_000,
    })


def confirm_playback(sealed: dict, question: dict, step: int, proof: object) -> None:
    from itsdangerous import BadData

    recording = quiz_recording(question)
    if not recording:
        raise NativeLessonError('quiz_audio_unavailable', 409)
    error = NativeLessonError('quiz_audio_required', 409)
    if (not isinstance(proof, dict) or set(proof) != {'receipt', 'ranges'}
            or not isinstance(proof['receipt'], str) or not isinstance(proof['ranges'], list)):
        raise error
    try:
        receipt = _signer().loads(proof['receipt'], max_age=21600)
        ranges = merge_ranges(proof['ranges'], recording.duration + EDGE_MS)
    except (BadData, ValueError):
        raise error from None
    if (not isinstance(receipt, dict) or receipt.get('quiz_audio') != _identity(sealed, question['id'], step, recording)
            or type(receipt.get('started_ms')) is not int):
        raise error
    played = sum(min(end, recording.duration) - min(start, recording.duration) for start, end in ranges)
    elapsed = time_ns() // 1_000_000 - receipt['started_ms']
    if (recording.duration - played > EDGE_MS
            or elapsed * MAX_RATE + 150 < recording.duration):
        raise error
