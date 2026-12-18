"""Native, server-graded course lessons. The browser endpoints remain unchanged."""
import hashlib
import json
import logging
import re
from datetime import datetime, UTC
from html.parser import HTMLParser
from pathlib import Path
from uuid import uuid4
from functools import wraps
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.curriculum.models import LessonProgress, Lessons

from flask import Blueprint, Response, current_app, jsonify, request, send_file, url_for
from flask_login import current_user
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app import csrf, limiter
from app.api.decorators import api_bearer_required
from app.utils.rate_limit_helpers import get_authenticated_user_key

api_native_lessons = Blueprint('api_native_lessons', __name__)
logger = logging.getLogger(__name__)
MAX_QUESTIONS = 100
COURSE_SESSION_SECONDS = 6 * 60 * 60
PROFILE_LOCALE_CAPABILITY = 'native_lesson_profile_v1'
PROFILE_LOCALE_MODE = 'profile_v1'


class NativeLessonError(Exception):
    def __init__(self, code, status=400, **detail):
        self.code, self.status, self.detail = code, status, detail


class _PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.hidden = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.hidden += 1
        if not self.hidden and tag in ('br', 'p', 'div', 'li', 'tr', 'h2', 'h3'):
            self.parts.append('\n')
        if not self.hidden and tag in ('td', 'th'):
            self.parts.append(' · ')

    def handle_endtag(self, tag):
        if tag in ('script', 'style'):
            self.hidden = max(0, self.hidden - 1)
        if not self.hidden and tag in ('p', 'div', 'li', 'tr', 'h2', 'h3'):
            self.parts.append('\n')

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain(value):
    if not isinstance(value, (str, int, float, bool)):
        return ''
    parser = _PlainText()
    parser.feed(str(value))
    text = '\n'.join(filter(None, (re.sub(r'[ \t\r]+', ' ', s).strip(' ·') for s in ''.join(parser.parts).split('\n')))).strip()
    if len(text) > 20000:
        raise NativeLessonError('unsupported_lesson', 422)
    return text


def _content(lesson):
    content = lesson.content
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            content = None
    if not isinstance(content, dict):
        raise NativeLessonError('unsupported_lesson', 422)
    return content


def _digest(content):
    # The introductory lesson's copy edit leaves every gradable item intact.
    if (isinstance(content, dict)
            and content.get('external_key') == 'immersion:sentence_completion:A1:01:to_be'
            and content.get('instruction') == 'Дополните предложения словами и выражениями из модуля.'):
        content = {**content, 'instruction': 'Вставьте недостающую форму глагола BE: am, is или are.'}
    return hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def lesson_revision(lesson, content=None):
    from app.curriculum.localizations import lesson_locale

    content = _content(lesson) if content is None else content
    locale = lesson_locale(lesson)
    if locale != 'ru':
        return _digest([locale, lesson.title, lesson.description, content])
    return _digest(content)


def _version(progress):
    if progress is None:
        return 'none'
    return _digest({'activity': str(progress.last_activity), 'status': progress.status, 'data': progress.data})


def _signer():
    return URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt='native-course-v1')


def _session_type_matches(sealed: dict[str, object], lesson: 'Lessons') -> bool:
    # Keep pre-upgrade ordinary/correction sessions usable. A legacy untyped
    # document cannot prove it was opened as an independent, no-hints final.
    fallback = lesson.type if lesson.type != 'final_test' else None
    return sealed.get('lesson_type', fallback) == lesson.type


def project_questions(lesson, *, pronunciation_exercises: bool = False):
    from app.api.native_content import is_extended, project
    if is_extended(lesson):
        return project(lesson, pronunciation_exercises=pronunciation_exercises)
    content = _content(lesson)
    if lesson.type not in ('grammar', 'quiz'):
        raise NativeLessonError('unsupported_lesson', 422)
    if lesson.type == 'quiz' and any(content.get(k) for k in ('audio', 'audio_url', 'video', 'video_url', 'transcript')):
        raise NativeLessonError('unsupported_lesson', 422)
    raw = content.get('exercises' if lesson.type == 'grammar' else 'questions')
    if lesson.type == 'grammar' and (raw is None or raw == []) and _theory(content):
        return []
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_QUESTIONS:
        raise NativeLessonError('unsupported_lesson', 422)
    supported = ({'', 'multiple_choice', 'true_false', 'fill_blank', 'fill-blank', 'fill_in_blank', 'fill-in-blank', 'error_correction', 'reorder', 'translation', 'transformation'} if lesson.type == 'grammar' else {'multiple_choice', 'true_false', 'fill_blank', 'fill_in_blank', 'fill-in-blank', 'translation', 'transformation', 'reorder', 'ordering'})
    from app.curriculum.language_support import language_support_mode, question_translation
    from app.curriculum.localizations import lesson_text
    support = language_support_mode(lesson)
    result = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict) or item.get('type', 'multiple_choice' if lesson.type == 'quiz' else '') not in supported:
            raise NativeLessonError('unsupported_lesson', 422)
        kind = item.get('type', 'multiple_choice' if lesson.type == 'quiz' else '')
        answer_fields = ('answer', 'correct_answer', 'correct', 'answers', 'correct_sentence') if lesson.type == 'grammar' else ('answer', 'correct_answer', 'correct', 'correct_index')
        if not any(key in item and item[key] is not None and item[key] != '' and item[key] != [] for key in answer_fields):
            raise NativeLessonError('unsupported_lesson', 422)
        if any(item.get(key) for key in ('audio', 'audio_url', 'image', 'image_url', 'video', 'video_url', 'transcript')):
            raise NativeLessonError('unsupported_lesson', 422)
        parts = [plain(item.get(key)) for key in ('question', 'prompt', 'text', 'sentence', 'incorrect_sentence')]
        prompt = '\n'.join(dict.fromkeys(p for p in parts if p))
        if not prompt and kind == 'reorder' and isinstance(item.get('words'), list):
            prompt = ' / '.join(plain(word) for word in item['words'])
        if not prompt:
            raise NativeLessonError('unsupported_lesson', 422)
        options = []
        if kind == 'true_false':
            options = [{'value': 'true', 'label': lesson_text(lesson, 'Верно / True', 'True')},
                       {'value': 'false', 'label': lesson_text(lesson, 'Неверно / False', 'False')}]
        elif kind == 'multiple_choice' or (lesson.type == 'quiz' and kind == 'fill_blank' and item.get('options')):
            choices = item.get('options')
            if not isinstance(choices, list) or not 2 <= len(choices) <= 12 or not all(isinstance(o, str) and plain(o) for o in choices):
                raise NativeLessonError('unsupported_lesson', 422)
            options = [{'value': str(i), 'label': plain(o)} for i, o in enumerate(choices)]
        instruction = plain(item.get('instruction')) or (
            lesson_text(lesson, 'Выбери ответ', 'Choose an answer') if options
            else lesson_text(lesson, 'Введи ответ', 'Enter your answer')
        )
        result.append({'id': str(index), 'prompt': prompt, 'instruction': instruction, 'options': options,
                       'input': 'choice' if options else 'text',
                       'translation': plain(question_translation(item)) if support in ('inline', 'toggle') else None})
    return result


def _theory(content):
    from app.api.native_theory import project_theory

    return project_theory(content, plain)


def visible_native_lesson(lesson_id: int, *, refresh: bool = False) -> 'Lessons':
    from app.curriculum.models import Lessons
    from app.curriculum.security import lesson_is_visible, reload_lesson

    lesson = reload_lesson(lesson_id) if refresh else Lessons.query.get(lesson_id)
    if not lesson_is_visible(lesson, current_user):
        raise NativeLessonError('not_found', 404)
    return lesson


def require_visible_native_lesson(view):
    @wraps(view)
    def wrapped(lesson_id, *args, **kwargs):
        visible_native_lesson(lesson_id)
        return view(lesson_id, *args, **kwargs)

    return wrapped


def _lesson_and_progress(
    lesson_id: int, *, locale: str | None = None, correction_attempt: str | None = None,
    native_profile: bool = False,
) -> tuple['Lessons', 'LessonProgress | None']:
    from app.api.quiz_corrections import pending_state
    from app.curriculum.explanation_settings import LEGACY_NATIVE_LOCALES, is_native_lesson_request
    from app.curriculum.models import LessonProgress
    from app.curriculum.security import check_lesson_access
    from app.daily_plan.quiz_corrections import issued_correction_lesson

    lesson = visible_native_lesson(lesson_id, refresh=True)
    access_options = {'locale': locale} if locale is not None else {}
    if correction_attempt is not None:
        access_options['correction_attempt'] = correction_attempt
    if not check_lesson_access(lesson_id, **access_options):
        # check_lesson_access also refuses paid-level lessons; name that reason.
        from app.premium.gates import lesson_premium_blocked, premium_message

        if lesson_premium_blocked(current_user, lesson):
            raise NativeLessonError('premium_required', 403, feature='curriculum',
                                    message=premium_message('curriculum'))
        raise NativeLessonError('lesson_locked', 403)
    progress = LessonProgress.query.filter_by(user_id=current_user.id, lesson_id=lesson_id).populate_existing().first()
    if not native_profile and is_native_lesson_request() and (correction := pending_state(progress)):
        if (correction.get('explanation_locale', 'ru') not in LEGACY_NATIVE_LOCALES
                and issued_correction_lesson(lesson, progress) is not None):
            # Opening a new Russian round here could overwrite the existing
            # correction. The browser can still resume its original version.
            raise NativeLessonError('correction_requires_web', 409)
    return lesson, progress


def session_lesson_and_progress(
    lesson_id: int, sealed: dict,
) -> tuple['Lessons', 'LessonProgress | None']:
    """Resolve access after the caller has verified the account-bound token."""
    from app.curriculum.explanation_settings import LEGACY_NATIVE_LOCALES, is_native_lesson_request, learner_locale

    locale = sealed.get('explanation_locale', 'ru')
    if is_native_lesson_request():
        if sealed.get('native_locale_mode') == PROFILE_LOCALE_MODE:
            # Check structural access independently of the current profile.
            # The verified presentation is resolved separately from these claims.
            return _lesson_and_progress(lesson_id, locale='ru', native_profile=True)
        if locale not in LEGACY_NATIVE_LOCALES:
            raise NativeLessonError('access_denied', 403)
        return _lesson_and_progress(lesson_id)
    if correction_attempt := sealed.get('correction_attempt'):
        return _lesson_and_progress(lesson_id, locale=locale, correction_attempt=correction_attempt)
    if locale == learner_locale(current_user) == 'ru':
        return _lesson_and_progress(lesson_id)
    return _lesson_and_progress(lesson_id, locale=locale)


def session_lesson(lesson, claims):
    from app.curriculum.localizations import pinned_lesson

    projected = pinned_lesson(lesson, claims)
    if projected is None:
        raise NativeLessonError('lesson_changed', 409)
    return projected


def _guard_plan(lesson_id):
    from app.daily_plan.service import get_daily_plan_unified
    from app.achievements.streak_service import compute_plan_steps
    from app.telegram.queries import get_daily_summary
    from app.utils.db import db
    from app.utils.time_utils import get_user_timezone_name
    from app.api.native_plan import project_native_plan

    tz = get_user_timezone_name(current_user.id, db.session)
    # The plan the client was shown: an opt-in kind it never saw must not
    # count as the active optional item, or the challenge behind it locks.
    plan = project_native_plan(get_daily_plan_unified(current_user.id, tz=tz))
    if plan.get('mode') == 'paused':
        raise NativeLessonError('plan_paused', 403)
    completed, *_ = compute_plan_steps(plan, get_daily_summary(current_user.id, tz=tz))
    required = plan.get('required') or []
    optional = plan.get('optional') or []
    done = lambda item: item.get('completed') or completed.get(item.get('id'), False)
    next_required = next((it for it in required if not done(it) and not it.get('skipped') and not it.get('blocked')), None)
    unlocked = plan.get('day_secured') or not required or all(done(it) or it.get('skipped') for it in required)
    next_optional = next((it for it in optional if not done(it)), None) if unlocked else None
    for item in required + optional:
        candidate_id = (item.get('data') or {}).get('lesson_id')
        if item.get('kind') in ('curriculum', 'listening', 'speaking', 'writing', 'challenge') and (candidate_id == lesson_id or item.get('id') == f'curriculum:{lesson_id}'):
            allowed = item in (next_required, next_optional) or (item in required and item.get('skipped'))
            if not item.get('blocked') and allowed:
                return item.get('kind')
    # Voluntary review may repeat an already completed lesson without reopening
    # it or allowing access to future, unstudied curriculum steps.
    from app.curriculum.models import LessonProgress
    reviewed = LessonProgress.query.filter_by(user_id=current_user.id, lesson_id=lesson_id,
                                              status='completed').first()
    if getattr(reviewed, 'status', None) == 'completed':
        return 'review'
    raise NativeLessonError('lesson_locked', 403)


def guard_session_plan(lesson_id: int, sealed: dict) -> str:
    from app.curriculum.explanation_settings import (
        is_native_lesson_request, issued_plan_locale, learner_locale, spine_lesson_available, user_locale,
    )

    locale = sealed.get('explanation_locale', 'ru')
    if is_native_lesson_request():
        if sealed.get('native_locale_mode') == PROFILE_LOCALE_MODE:
            from app.utils.db import db

            if locale != user_locale(current_user.id, db):
                with issued_plan_locale(current_user.id, locale):
                    return _guard_plan(lesson_id)
        return _guard_plan(lesson_id)
    if sealed.get('correction_attempt'):
        return _guard_plan(lesson_id)
    issued_lesson_id = None
    if locale != 'ru':
        from app.curriculum.localizations import has_current_translation
        from app.curriculum.models import Lessons

        lesson = Lessons.query.get(lesson_id)
        if lesson is not None and not spine_lesson_available(lesson, locale) and has_current_translation(lesson, locale):
            issued_lesson_id = lesson_id
    if issued_lesson_id is None and locale == learner_locale(current_user):
        return _guard_plan(lesson_id)
    with issued_plan_locale(current_user.id, locale, lesson_id=issued_lesson_id):
        return _guard_plan(lesson_id)


@api_native_lessons.after_request
def private_response(response):
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@api_native_lessons.errorhandler(NativeLessonError)
def native_error(error):
    return jsonify(success=False, error=error.code, **error.detail), error.status


@api_native_lessons.route('/lessons/<int:lesson_id>', methods=['GET'])
@api_bearer_required
@limiter.limit('60 per minute', key_func=get_authenticated_user_key)
def get_native_lesson(lesson_id: int) -> Response:
    from app.curriculum.web_practice_round import FLOW, attach_round

    if request.args.get('quiz_flow') != FLOW:
        return course_document(lesson_id, track_open=True)
    value = course_document(lesson_id, weighted_client=True, track_open=True).get_json()
    if not value['lesson'].get('quiz_family'):
        raise NativeLessonError('not_found', 404)
    resume = _profile_locale_requested() and bool(request.headers.get('X-LLT-Lesson-Session'))
    attach_round(value, lesson_id, resume=resume)
    return jsonify(value)


@api_native_lessons.post('/lessons/<int:lesson_id>/round-check')
@csrf.exempt
@api_bearer_required
@limiter.limit('90 per minute', key_func=get_authenticated_user_key)
@require_visible_native_lesson
def check_native_quiz_round(lesson_id: int) -> Response:
    from app.curriculum.web_practice_round import check_round

    return jsonify(check_round(lesson_id, request.get_json(silent=True), native=True))


@api_native_lessons.post('/lessons/<int:lesson_id>/round-draft')
@csrf.exempt
@api_bearer_required
@limiter.limit('90 per minute', key_func=get_authenticated_user_key)
@require_visible_native_lesson
def save_native_quiz_draft(lesson_id: int) -> Response:
    from app.curriculum.web_practice_round import save_quiz_draft

    saved = save_quiz_draft(lesson_id, request.get_json(silent=True), native=True)
    return jsonify(success=True) if saved else jsonify(success=True, ignored=True)


@api_native_lessons.post('/lessons/<int:lesson_id>/listen')
@csrf.exempt
@api_bearer_required
@limiter.limit('90 per minute', key_func=get_authenticated_user_key)
@require_visible_native_lesson
def open_native_quiz_audio(lesson_id: int) -> Response:
    from app.curriculum.web_practice_round import open_quiz_audio

    return jsonify(success=True, receipt=open_quiz_audio(lesson_id, request.get_json(silent=True), native=True))


def _pronunciation_audio_signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.secret_key, salt='native-pronunciation-audio-v1')


def _pronunciation_clips(lesson: 'Lessons', index: int) -> list[str]:
    from app.api.native_content import media_url

    content = _content(lesson)
    if index == 0:
        # The authored first question names these two utterances by text.
        items = {_word.casefold(): row for row in content.get('items', [])
                 if isinstance(row, dict) and (_word := plain(row.get('word')))}
        rows = [items.get(word, {}) for word in ('hello', 'hi')]
    else:
        exercises = content.get('exercises') or []
        rows = exercises[index:index + 1]
    return [source for row in rows
            if (source := media_url(row.get('audio_url') or row.get('audio')))
            and source.startswith('/static/audio/') and source.endswith('.mp3')]


def _attach_pronunciation_audio(lesson: 'Lessons', questions: list[dict]) -> None:
    from app.curriculum.localizations import canonical_lesson

    base = canonical_lesson(lesson)
    revision = lesson_revision(base)
    signer = _pronunciation_audio_signer()
    for index, question in enumerate(q for q in questions if q['input'] != 'speech'):
        clips = [
            {'audio_url': url_for('.pronunciation_audio', lesson_id=lesson.id, question=index, clip=clip,
                                  token=signer.dumps([lesson.id, revision, index, clip]))}
            for clip in range(len(_pronunciation_clips(base, index)))
        ]
        if index == 0 and clips:
            question['audio_clips'] = clips
        elif clips:
            question['audio_url'] = clips[0]['audio_url']


@api_native_lessons.get('/lessons/<int:lesson_id>/pronunciation-audio/<int:question>/<int:clip>/<token>')
@limiter.limit('120 per minute')
def pronunciation_audio(lesson_id: int, question: int, clip: int, token: str) -> Response:
    from app.api.native_content import starter_pronunciation
    from app.curriculum.models import Lessons
    from app.utils.db import db

    try:
        signed_lesson, revision, signed_question, signed_clip = _pronunciation_audio_signer().loads(
            token, max_age=COURSE_SESSION_SECONDS,
        )
    except (BadSignature, TypeError, ValueError):
        raise NativeLessonError('not_found', 404) from None
    if (lesson_id, question, clip) != (signed_lesson, signed_question, signed_clip):
        raise NativeLessonError('not_found', 404)
    lesson = db.session.get(Lessons, lesson_id)
    if (lesson is None or not lesson.module.is_published or not starter_pronunciation(lesson)
            or lesson_revision(lesson) != revision):
        raise NativeLessonError('not_found', 404)
    sources = _pronunciation_clips(lesson, question)
    if not 0 <= clip < len(sources):
        raise NativeLessonError('not_found', 404)
    root = (Path(current_app.static_folder) / 'audio').resolve()
    path = (root / sources[clip].removeprefix('/static/audio/')).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise NativeLessonError('not_found', 404)
    # send_file adds an inline filename for a path; it would expose the recording's label.
    response = send_file(path, mimetype='audio/mpeg', conditional=True, etag=False)
    response.headers.pop('Content-Disposition', None)
    return response


def project_course_document(lesson: 'Lessons', questions: list[dict], content: dict, *,
                            module_reference: bool = True) -> dict:
    """Project authored course material without consulting the learner's plan."""
    from app.curriculum.constants import QUIZ_FAMILY, get_lesson_passing_score
    from app.curriculum.language_support import language_support_mode
    from app.api.native_content import is_extended, extras
    from app.curriculum.localizations import FALLBACK_NOTICE, presentation_claims
    payload = {'id': lesson.id, 'title': plain(lesson.title), 'type': lesson.type,
               'content_revision': lesson_revision(lesson, content),
               'passing_score': get_lesson_passing_score(lesson), 'theory': _theory(content),
               'questions': questions, 'support_mode': language_support_mode(lesson)}
    payload.update(presentation_claims(lesson))
    if payload.get('explanation_fallback'):
        payload['explanation_notice'] = FALLBACK_NOTICE
    if is_extended(lesson): payload.update(extras(lesson))
    if lesson.type in QUIZ_FAMILY:
        payload['theory'] = []
        payload['quiz_family'] = True
    from app.api.learning_guidance import learning_guidance
    payload.update(learning_guidance(lesson))
    from app.grammar_lab.guided_learning import learning_steps, question_help, lesson_reference
    if lesson.type == 'grammar':
        payload['learning_steps'] = learning_steps(content, len(questions))
    from app.api.native_content import rows_for
    from app.curriculum.constants import is_objective_practice
    if is_objective_practice(lesson) and language_support_mode(lesson) in ('inline', 'toggle'):
        for i, (row, question) in enumerate(zip(rows_for(lesson), questions, strict=True)):
            help_blocks = question_help(content, row, i, len(questions))
            if help_blocks:
                question['theory_help'] = help_blocks
        if (module_reference and lesson.type not in QUIZ_FAMILY
                and lesson.type not in ('audio_fill_blank', 'dictation', 'translation') and not payload['theory']):
            payload['theory'] = lesson_reference(lesson)
    payload['immediate_feedback'] = bool(questions) and is_objective_practice(lesson)
    return payload


def _profile_locale_requested() -> bool:
    return request.blueprint == api_native_lessons.name and request.args.get('lesson_locale') == 'profile'


def _read_profile_resume(token: str, lesson_id: int, *, weighted: bool) -> dict:
    from app.curriculum.web_practice_round import FLOW

    try:
        sealed = _signer().loads(token, max_age=COURSE_SESSION_SECONDS)
    except BadSignature:
        raise NativeLessonError('lesson_changed', 409) from None
    if not isinstance(sealed, dict) or sealed.get('user') != current_user.id or sealed.get('lesson') != lesson_id:
        raise NativeLessonError('access_denied', 403)
    if (sealed.get('native_locale_mode') != PROFILE_LOCALE_MODE or sealed.get('web_course')
            or sealed.get('final_exam_v1') or (sealed.get('web_round') == FLOW) != weighted):
        raise NativeLessonError('lesson_changed', 409)
    return sealed


def course_document(lesson_id: int, *, deferred: bool = False, web_course: bool = False,
                    weighted_client: bool = False, final_exam_v1: bool = False, track_open: bool = False) -> Response:
    from app.api.native_content import NATIVE_PROJECTION_VERSION, PRONUNCIATION_FLOW, starter_pronunciation
    from app.curriculum.constants import QUIZ_FAMILY, is_objective_practice
    from app.grammar_lab.guided_learning import lesson_reference
    from app.curriculum.explanation_settings import english_offer, spine_lesson_available, user_locale
    from app.curriculum.localizations import learner_lesson, lesson_locale, lesson_text, presentation_claims
    from app.api.quiz_corrections import FLOW, eligible, pending_state, project_correction
    from app.daily_plan.quiz_corrections import issued_correction_lesson

    profile = _profile_locale_requested()
    strict = getattr(current_user, 'strict_course_locale', False) is True
    if strict and request.blueprint == api_native_lessons.name and not profile:
        raise NativeLessonError('native_lesson_profile_required', 409)
    token = request.headers.get('X-LLT-Lesson-Session') if profile and not final_exam_v1 else None
    resume = _read_profile_resume(token, lesson_id, weighted=weighted_client) if token else None
    try:
        if profile:
            lesson, progress = _lesson_and_progress(lesson_id, locale='ru', native_profile=True)
        else:
            lesson, progress = _lesson_and_progress(lesson_id)
    except NativeLessonError as error:
        if not deferred or error.code != 'lesson_locked':
            raise
        from app.curriculum.models import LessonProgress

        progress = LessonProgress.query.filter_by(
            user_id=current_user.id, lesson_id=lesson_id, status='in_progress',
        ).first()
        state = pending_state(progress)
        if not state or not state.get('attempt_id'):
            raise
        lesson, progress = _lesson_and_progress(lesson_id, correction_attempt=state['attempt_id'])
    if final_exam_v1 and lesson.type != 'final_test':
        raise NativeLessonError('not_found', 404)
    if web_course and lesson.type != 'final_test' and not is_objective_practice(lesson):
        raise NativeLessonError('not_found', 404)
    issued_correction = issued_correction_lesson(lesson, progress)
    if resume is not None:
        lesson = session_lesson(lesson, resume)
        if (lesson_revision(lesson) != resume.get('revision')
                or _version(progress) != resume.get('version')
                or NATIVE_PROJECTION_VERSION != resume.get('projection_version')):
            raise NativeLessonError('lesson_changed', 409)
    elif issued_correction is not None:
        lesson = issued_correction
    elif profile:
        from app.utils.db import db

        locale = user_locale(current_user.id, db)
        available = (spine_lesson_available(lesson, locale, strict=True) if strict
                     else spine_lesson_available(lesson, locale))
        if not available:
            raise NativeLessonError('lesson_locale_unavailable', 404, explanation_locale=locale)
        lesson = learner_lesson(lesson, locale)
        if lesson is None or lesson_locale(lesson) != locale:
            raise NativeLessonError('lesson_locale_unavailable', 404)
    else:
        lesson = learner_lesson(lesson)
    if lesson is None:
        raise NativeLessonError('lesson_locked', 403)
    locale_claims = {'native_locale_mode': PROFILE_LOCALE_MODE,
                     'explanation_locale': lesson_locale(lesson)} if profile else {}
    admin_preview = getattr(current_user, 'is_admin', False) and not lesson.module.is_published
    challenge = False
    if not (web_course or admin_preview):
        plan_kind = guard_session_plan(lesson_id, locale_claims) if profile else _guard_plan(lesson_id)
        challenge = plan_kind == 'challenge'
    lesson._native_challenge = challenge
    pronunciation_flow = resume.get('pronunciation_flow') if resume is not None else request.args.get('pronunciation_flow')
    pronunciation_exercises = (
        not web_course and pronunciation_flow == PRONUNCIATION_FLOW
        and lesson.type == 'pronunciation' and starter_pronunciation(lesson)
    )
    questions = (project_questions(lesson, pronunciation_exercises=True) if pronunciation_exercises
                 else project_questions(lesson))
    content = _content(lesson)
    web_sentence = deferred and lesson.type == 'sentence_completion'
    payload = project_course_document(lesson, questions, content, module_reference=not web_sentence)
    sealed = {'user': current_user.id, 'lesson': lesson_id, 'lesson_type': lesson.type,
              'revision': payload['content_revision'], 'version': _version(progress),
              'projection_version': NATIVE_PROJECTION_VERSION,
              'nonce': uuid4().hex, 'started_at': datetime.now(UTC).isoformat()}
    sealed.update(presentation_claims(lesson), **locale_claims)
    payload.update(locale_claims)
    if pronunciation_exercises:
        from app.curriculum.final_exam import public_questions

        sealed['pronunciation_flow'] = PRONUNCIATION_FLOW
        payload.update(pronunciation_flow=PRONUNCIATION_FLOW, immediate_feedback=True,
                       questions=public_questions(lesson_id, questions), theory=[])
        _attach_pronunciation_audio(lesson, payload['questions'])
    if not web_course:
        payload.update(english_offer(current_user, lesson.module))
    if web_course:
        sealed['web_course'] = True
    if questions and eligible(lesson) and (weighted_client or deferred or request.args.get('quiz_flow') == FLOW or pending_state(progress)):
        sealed['quiz_flow'] = FLOW
        sealed['quiz_phase'] = 'first'
        payload['quiz_phase'] = 'first'
        if deferred and issued_correction is not None:
            sealed['correction_attempt'] = pending_state(progress)['attempt_id']
        correction = None if (deferred or weighted_client) and lesson.type in QUIZ_FAMILY else project_correction(lesson, progress, questions, content)
        if correction:
            payload.update(correction)
            # Forced review is about the failed grammar rule, independent of
            # whether this CEFR level displays translations/theory shortcuts.
            if lesson.type in QUIZ_FAMILY:
                correction['correction']['theory_required'] = False
            if not web_sentence and correction['correction']['theory_required'] and not payload['theory']:
                payload['theory'] = lesson_reference(lesson)
                if not payload['theory']:
                    # Legacy quizzes may have neither an authored chapter nor
                    # a linked grammar lesson. Review the actual explanations
                    # instead of presenting an empty mandatory theory page.
                    blocks = [b for q in correction['questions'] for b in q.get('theory_help', [])]
                    if not blocks:
                        blocks = [{'title': lesson_text(lesson, 'Разбор задания', 'Review the exercise'),
                                   'body': q['correction_help']['hint'], 'kind': 'text'}
                                  for q in correction['questions'] if q.get('correction_help', {}).get('hint')]
                    payload['theory'] = list({b['body']: b for b in blocks}.values())
            sealed['quiz_phase'] = 'correction'
            sealed['correction_attempt'] = correction['correction']['attempt_id']
    if lesson.type == 'writing_prompt':
        from app.curriculum.writing_context import writing_snapshot

        question = questions[0]
        sealed['writing_prompt_snapshot'] = writing_snapshot(
            payload['title'], question['prompt'], question.get('translation'), locale=lesson_locale(lesson),
        )
    if lesson.type == 'final_test':
        from app.curriculum.final_exam import add_exam_document, public_questions

        sealed['final_opaque'] = True
        if final_exam_v1:
            sealed['final_exam_v1'] = True
            add_exam_document(lesson, payload, questions)
            sealed['draft_revision'] = payload['exam']['draft_revision']
        else:
            payload.update(questions=public_questions(lesson_id, questions), theory=[])
    if resume is not None:
        # Keep the issued nonce and expiry, and reject a switch of grading phase.
        if any(resume.get(key) != sealed.get(key) for key in ('lesson_type', 'quiz_flow', 'quiz_phase', 'correction_attempt')):
            raise NativeLessonError('lesson_changed', 409)
    payload['session_token'] = token if resume is not None else _signer().dumps(sealed)
    if track_open and request.method == 'GET' and (not weighted_client or lesson.type in QUIZ_FAMILY):
        from app.curriculum.lesson_observation import record_course_lesson_open
        from app.utils.db import db

        if record_course_lesson_open(lesson):
            db.session.commit()
    return jsonify(success=True, lesson=payload)


@api_native_lessons.post('/lessons/<int:lesson_id>/check')
@csrf.exempt
@api_bearer_required
@limiter.limit('90 per minute', key_func=get_authenticated_user_key)
@require_visible_native_lesson
def check_native_learning_answer(lesson_id: int) -> Response:
    from app.api.native_quiz_disputes import issue_quiz_dispute_receipt

    body = request.get_json(silent=True)
    lesson, question, answer, feedback, sealed = checked_course_answer(lesson_id, body=body)
    response = {'success': True, 'feedback': feedback}
    if feedback['correct'] is False and not sealed.get('pronunciation_flow'):
        token = issue_quiz_dispute_receipt(lesson, question, answer, sealed, body['session_token'])
        if token is not None:
            response['dispute_token'] = token
    return jsonify(response)


@api_native_lessons.post('/lessons/<int:lesson_id>/dispute')
@csrf.exempt
@api_bearer_required
@limiter.limit('10 per minute', key_func=get_authenticated_user_key)
@require_visible_native_lesson
def dispute_native_quiz_answer(lesson_id: int) -> Response:
    from app.api.native_quiz_disputes import register_quiz_dispute

    dispute_id = register_quiz_dispute(lesson_id, current_user.id, request.get_json(silent=True))
    return jsonify(success=True, dispute_id=dispute_id)


def course_answer_check(lesson_id: int, *, allow_web_course: bool = False) -> Response:
    _, _, _, feedback, _ = checked_course_answer(lesson_id, allow_web_course=allow_web_course)
    return jsonify(success=True, feedback=feedback)


def checked_course_answer(
    lesson_id: int, *, lesson_types: frozenset[str] | None = None, body: object = None,
    strict_dispute_revision: bool = False,
    allow_web_course: bool = False,
) -> tuple['Lessons', dict, str, dict, dict]:
    """Check a session-bound answer without writing attempts or progress."""
    from app.api.native_content import NATIVE_PROJECTION_VERSION, PRONUNCIATION_FLOW, rows_for

    if body is None:
        body = request.get_json(silent=True)
    if (not isinstance(body, dict) or set(body) - {'session_token', 'question_id', 'answer', 'help_level'}
            or not {'session_token', 'question_id', 'answer'} <= set(body)
            or not isinstance(body['session_token'], str) or not isinstance(body['question_id'], str)):
        raise NativeLessonError('invalid_input')
    try:
        sealed = _signer().loads(body['session_token'], max_age=COURSE_SESSION_SECONDS)
    except (BadSignature, SignatureExpired):
        raise NativeLessonError('lesson_changed', 409) from None
    if not isinstance(sealed, dict) or sealed.get('user') != current_user.id or sealed.get('lesson') != lesson_id:
        raise NativeLessonError('access_denied', 403)
    if sealed.get('web_round'):
        raise NativeLessonError('lesson_changed', 409)
    web_course = sealed.get('web_course') is True
    if web_course and not allow_web_course:
        raise NativeLessonError('access_denied', 403)
    lesson, progress = session_lesson_and_progress(lesson_id, sealed)
    lesson = session_lesson(lesson, sealed)
    profile = sealed.get('native_locale_mode') == PROFILE_LOCALE_MODE
    if not web_course and not profile:
        guard_session_plan(lesson_id, sealed)
    content = _content(lesson)
    from app.curriculum.dispute_credit import course_revision_matches

    revision = lesson_revision(lesson, content)
    revision_matches = (sealed.get('revision') == revision if strict_dispute_revision
                        else course_revision_matches(sealed, lesson, revision))
    if (not _session_type_matches(sealed, lesson) or not revision_matches
            or sealed.get('projection_version') != NATIVE_PROJECTION_VERSION):
        raise NativeLessonError('lesson_changed', 409)
    if sealed.get('version') != _version(progress):
        error = 'dispute_session_closed' if strict_dispute_revision else 'lesson_changed'
        raise NativeLessonError(error, 409)
    if not web_course and profile:
        guard_session_plan(lesson_id, sealed)
    if lesson_types is not None and lesson.type not in lesson_types:
        raise NativeLessonError('not_found', 404)
    if lesson.type == 'pronunciation' and sealed.get('pronunciation_flow') == PRONUNCIATION_FLOW:
        from app.api.native_content import pronunciation_exercise_feedback
        from app.curriculum.final_exam import decode_answers

        questions = project_questions(lesson, pronunciation_exercises=True)
        question = next((q for q in questions if q['id'] == body['question_id']), None)
        answer = body['answer']
        if (question is None or question['input'] == 'speech' or 'help_level' in body
                or not isinstance(answer, str) or not 1 <= len(answer) <= 20000):
            raise NativeLessonError('invalid_input')
        decoded = decode_answers(lesson_id, questions, {question['id']: answer}, complete=True)
        return lesson, question, answer, pronunciation_exercise_feedback(lesson, question, decoded[question['id']]), sealed
    questions = project_questions(lesson)
    from app.curriculum.constants import is_objective_practice
    if not is_objective_practice(lesson):
        raise NativeLessonError('not_found', 404)
    correction = None
    if sealed.get('quiz_phase') == 'correction':
        from app.api.quiz_corrections import check_correction
        correction = check_correction(lesson, progress, sealed)
        if body['question_id'] not in correction['pending_ids']:
            raise NativeLessonError('invalid_input')
    level = body.get('help_level', 0)
    if (type(level) is not int or not 0 <= level <= 3
            or ('help_level' in body and not correction)):
        raise NativeLessonError('invalid_input')
    index = next((i for i, q in enumerate(questions) if q['id'] == body['question_id']), None)
    if index is None:
        raise NativeLessonError('invalid_input')
    row, question = rows_for(lesson)[index], questions[index]
    from app.api.native_content import check_course_answer
    feedback = check_course_answer(lesson, question, body['answer'], include_pair_results=allow_web_course,
                                   include_sentence_match=allow_web_course)
    if correction:
        from app.api.quiz_corrections import correction_help
        from app.curriculum.localizations import lesson_locale

        feedback['correction_help'] = correction_help(
            row, question, body['answer'], feedback, level, locale=lesson_locale(lesson),
        )
    return lesson, question, body['answer'], feedback, sealed


def _display_answer(question, value):
    text = str(value) if not isinstance(value, list) else ' / '.join(map(str, value))
    return next((o['label'] for o in question['options'] if o['value'] == text.lower()), plain(text))


def _award_theory_xp(lesson):
    from app.utils.db import db
    try:
        from app.daily_plan.linear.xp import maybe_award_curriculum_xp, maybe_award_linear_perfect_day
        if maybe_award_curriculum_xp(current_user.id, lesson, db_session=db, score=None) is not None:
            maybe_award_linear_perfect_day(current_user.id, db_session=db)
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.warning('Native theory XP award failed user=%s lesson=%s', current_user.id, lesson.id, exc_info=True)


@api_native_lessons.route('/lessons/<int:lesson_id>/submit', methods=['POST'])
@csrf.exempt
@api_bearer_required
@limiter.limit('30 per minute', key_func=get_authenticated_user_key)
@require_visible_native_lesson
def submit_native_lesson(lesson_id):
    return course_submission(lesson_id)


def course_submission(lesson_id: int, *, allow_web_course: bool = False, require_final_exam_v1: bool = False) -> Response | tuple[Response, int]:
    from app.api.native_content import NATIVE_PROJECTION_VERSION, PRONUNCIATION_FLOW
    from app.curriculum.constants import QUIZ_FAMILY, get_lesson_passing_score
    from app.curriculum.grading import process_grammar_submission, process_quiz_submission
    from app.curriculum.services.progress_service import ProgressService, _lock_progress_writer
    from app.utils.db import db
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) != {'session_token', 'answers'} or not isinstance(data['session_token'], str):
        raise NativeLessonError('invalid_input')
    expired = False
    try:
        sealed = _signer().loads(data['session_token'], max_age=COURSE_SESSION_SECONDS)
    except SignatureExpired:
        # Expiry still forbids grading. A verified old nonce may only read its
        # committed receipt, after the same account and lesson access checks.
        try:
            sealed = _signer().loads(data['session_token'])
        except BadSignature:
            raise NativeLessonError('lesson_changed', 409) from None
        expired = True
    except BadSignature:
        raise NativeLessonError('lesson_changed', 409)
    if not isinstance(sealed, dict) or sealed.get('user') != current_user.id or sealed.get('lesson') != lesson_id:
        raise NativeLessonError('access_denied', 403)
    if sealed.get('web_round'):
        raise NativeLessonError('lesson_changed', 409)
    final_exam_v1 = sealed.get('final_exam_v1') is True and sealed.get('lesson_type') == 'final_test'
    if require_final_exam_v1 and not final_exam_v1:
        raise NativeLessonError('lesson_changed', 409)
    web_course = sealed.get('web_course') is True
    if web_course and not allow_web_course:
        raise NativeLessonError('access_denied', 403)
    if expired and (not isinstance(sealed.get('nonce'), str) or not sealed['nonce'].strip()):
        raise NativeLessonError('lesson_changed', 409)
    plan_error = None
    plan_kind = None
    if not expired and not web_course:
        try:
            plan_kind = guard_session_plan(lesson_id, sealed)
        except NativeLessonError as error:
            plan_error = error
    # Serialize native submissions for this account. ProgressService commits the
    # response marker with the actual progress, before releasing this row lock.
    # A waiting duplicate then reads that marker instead of grading again.
    try:
        _lock_progress_writer(current_user.id)
        if final_exam_v1:
            visible_native_lesson(lesson_id, refresh=True)
            from app.curriculum.final_exam import replay

            if versioned_receipt := replay(lesson_id, sealed['nonce'], data['answers']):
                return jsonify(versioned_receipt)
        lesson, progress = session_lesson_and_progress(lesson_id, sealed)
        if allow_web_course and lesson.type == 'listening_immersion':
            from app.curriculum.constants import is_objective_practice

            if not is_objective_practice(lesson):
                raise NativeLessonError('playback_required', 409)
        lesson._native_challenge = plan_kind == "challenge"
        saved = (progress.data or {}).get('_native_submission') if progress and isinstance(progress.data, dict) else None
        if not final_exam_v1 and isinstance(saved, dict) and saved.get('nonce') == sealed.get('nonce'):
            return jsonify(saved['response'])
        correction_saved = (progress.data or {}).get('quiz_correction') if progress and isinstance(progress.data, dict) else None
        receipt = correction_saved.get('receipt') if isinstance(correction_saved, dict) else None
        if isinstance(receipt, dict) and receipt.get('nonce') == sealed.get('nonce'):
            return jsonify(receipt['response'])
        if allow_web_course and lesson.type in QUIZ_FAMILY and plan_kind != 'challenge':
            raise NativeLessonError('lesson_changed', 409)
        if expired:
            raise NativeLessonError('lesson_changed', 409)
        from app.curriculum.dispute_credit import course_revision_matches, submitted_mistakes

        if not _session_type_matches(sealed, lesson):
            raise NativeLessonError('lesson_changed', 409)
        edition = None
        if final_exam_v1 and sealed.get('edition') is True:
            from app.curriculum.final_exam import edition_for_submission

            edition = edition_for_submission(lesson_id, sealed)
        if lesson.type == 'final_test' and sealed.get('lesson_type') == 'final_test':
            from app.curriculum.final_exam import attempt_started_at, limit_state

            if plan_error is not None:
                raise plan_error
            limit = limit_state(lesson_id, started_at=attempt_started_at(sealed, edition))
            if limit['retry_after']:
                if final_exam_v1:
                    return jsonify(success=False, error='attempts_exhausted', **limit), 429
                raise NativeLessonError('rate_limit_exceeded', 429)
        if sealed.get('version') != _version(progress):
            raise NativeLessonError('lesson_changed', 409)
        if edition is None:
            challenge = lesson._native_challenge
            lesson = session_lesson(lesson, sealed)
            lesson._native_challenge = challenge
            if sealed.get('projection_version') != NATIVE_PROJECTION_VERSION:
                raise NativeLessonError('lesson_changed', 409)
            revision = lesson_revision(lesson)
            if not course_revision_matches(sealed, lesson, revision):
                raise NativeLessonError('lesson_changed', 409)
            sealed['revision'] = revision
        if plan_error is not None:
            raise plan_error
        pronunciation_exercises = lesson.type == 'pronunciation' and sealed.get('pronunciation_flow') == PRONUNCIATION_FLOW
        if edition is not None:
            questions = edition.snapshot['questions']
        elif pronunciation_exercises:
            questions = project_questions(lesson, pronunciation_exercises=True)
        else:
            questions = project_questions(lesson)
        if sealed.get('quiz_phase') == 'correction':
            from app.api.quiz_corrections import check_correction
            correction = check_correction(lesson, progress, sealed)
            questions = [q for q in questions if q['id'] in correction['pending_ids']]
        answers = data['answers']
        if not isinstance(answers, dict) or set(answers) != {q['id'] for q in questions}:
            raise NativeLessonError('invalid_input')
        transport_answers = answers
        for q in questions:
            answer = answers[q['id']]
            if not isinstance(answer, str) or not answer.strip() or len(answer) > (50000 if q.get('input') in ('essay','long_text') else 20000 if q.get('input') in ('match','order','translation_review') else 2000):
                raise NativeLessonError('invalid_input')
        if pronunciation_exercises or (lesson.type == 'final_test' and sealed.get('final_opaque') is True):
            from app.curriculum.final_exam import decode_answers

            answers = decode_answers(lesson_id, questions, answers, edition=edition, complete=final_exam_v1 or pronunciation_exercises)
        for q in questions:
            if q['options'] and q.get('input') in (None, 'choice') and answers[q['id']] not in {o['value'] for o in q['options']}:
                raise NativeLessonError('invalid_input')
        from app.api.native_content import is_extended, grade as grade_extended, persist as persist_extended
        if sealed.get('quiz_phase') == 'correction':
            from app.api.quiz_corrections import submit_correction
            return jsonify(submit_correction(lesson, progress, sealed, questions, answers))
        from app.api.quiz_corrections import FLOW
        if is_extended(lesson) or sealed.get('quiz_flow') == FLOW:
            passing = get_lesson_passing_score(lesson)
            grade, feedback, assessment, completed = grade_extended(
                lesson, questions, answers, passing, selected_rows=edition.snapshot['rows'] if edition is not None else None,
            )
            if final_exam_v1:
                from app.curriculum.final_exam import store_submission

                result = store_submission(lesson, progress, sealed, questions, answers, grade, feedback, assessment,
                                          transport_answers=transport_answers, edition=edition)
                return jsonify(result), 200 if result['success'] else 429
            return jsonify(persist_extended(lesson, progress, grade, feedback, assessment, completed, sealed, passing, answers=answers, questions=questions))
        from app.curriculum.answer_keys import keyed_content
        from app.curriculum.explanation_settings import learner_locale

        issued_locale = sealed.get('explanation_locale', 'ru')
        use_issued_locale = sealed.get('native_locale_mode') == PROFILE_LOCALE_MODE or allow_web_course
        access_options = ({'access_locale': issued_locale}
                          if use_issued_locale and not (issued_locale == learner_locale(current_user) == 'ru') else {})
        content = keyed_content(lesson, _content(lesson))
        rows = content.get('exercises' if lesson.type == 'grammar' else 'questions', [])
        if not questions:
            response = {'success': True, 'lesson_id': lesson_id, 'score': None, 'passed': True,
                        'correct_count': 0, 'total_count': 0, 'feedback': []}
            saved_data = {'_native_submission': {'nonce': sealed['nonce'], 'response': response}}
            ProgressService.create_or_update_progress(
                current_user.id, lesson_id, status='completed', score=None, data=saved_data,
                **access_options,
            )
            _award_theory_xp(lesson)
        else:
            from app.curriculum.grading import gap_feedback

            grader = process_grammar_submission if lesson.type == 'grammar' else process_quiz_submission
            grade = grader(rows, answers)
            if progress is None:
                # Preserve server-issued opening time for canonical attempt analytics.
                from app.curriculum.models import LessonProgress
                db.session.add(LessonProgress(user_id=current_user.id, lesson_id=lesson_id,
                    status='in_progress', started_at=datetime.fromisoformat(sealed['started_at'])))
            passing = get_lesson_passing_score(lesson)
            feedback = []
            for q, row in zip(questions, rows):
                checked = grade['feedback'][q['id']]
                feedback.append({'id': q['id'], 'prompt': q['prompt'], 'correct': checked['status'] == 'correct',
                                 'answer': _display_answer(q, answers[q['id']]),
                                 'expected': plain(checked.get('correct_answer', '')) if lesson.type=='quiz' and q['options'] and q['options'][0]['value'] not in ('true','false') else _display_answer(q, checked.get('correct_answer', '')),
                                 'explanation': plain(checked.get('explanation') or row.get('explanation')),
                                 **gap_feedback(checked)})
            response = {'success': True, 'lesson_id': lesson_id, 'score': grade['score'],
                        'passed': grade['score'] >= passing, 'correct_count': grade['correct_answers'],
                        'total_count': grade['total_questions'], 'feedback': feedback}
            grade['_native_submission'] = {'nonce': sealed['nonce'], 'response': response}
            ProgressService.update_progress_with_grading(
                current_user.id, lesson, grade, passing_score=passing, submission_nonce=sealed['nonce'],
                submission_mistakes=submitted_mistakes(questions, feedback, answers),
                **access_options,
            )
        return jsonify(response)
    except NativeLessonError:
        db.session.rollback()
        raise
    except Exception:
        db.session.rollback()
        logger.exception('Native lesson grading failed user=%s lesson=%s', current_user.id, lesson_id)
        return jsonify(success=False, error='grading_failed'), 500


@api_native_lessons.route('/lessons/<int:lesson_id>/review', methods=['POST'])
@csrf.exempt
@api_bearer_required
@limiter.limit('60 per minute', key_func=get_authenticated_user_key)
@require_visible_native_lesson
def review_native_translation(lesson_id):
    data = request.get_json(silent=True)
    if not isinstance(data,dict) or not {'session_token','index','answer'} <= set(data) or set(data)-{'session_token','index','answer','review_token','confirm'}:
        raise NativeLessonError('invalid_input')
    try: sealed = _signer().loads(data['session_token'],max_age=COURSE_SESSION_SECONDS)
    except (BadSignature,SignatureExpired,TypeError): raise NativeLessonError('lesson_changed',409)
    if sealed.get('user') != current_user.id or sealed.get('lesson') != lesson_id:raise NativeLessonError('access_denied',403)
    lesson, _ = session_lesson_and_progress(lesson_id, sealed)
    lesson = session_lesson(lesson, sealed)
    guard_session_plan(lesson_id, sealed)
    if not _session_type_matches(sealed, lesson) or sealed.get('revision') != lesson_revision(lesson):
        raise NativeLessonError('lesson_changed', 409)
    from app.curriculum.translation_review import review_item
    result = review_item(lesson,current_user.id,data['index'],data['answer'],data.get('review_token'),data.get('confirm') is True)
    return jsonify(result), 200 if result.get('success') else 400


@api_native_lessons.get('/lessons/<int:lesson_id>/final-exam/v1')
@api_bearer_required
@limiter.limit('60 per minute', key_func=get_authenticated_user_key)
def native_final_exam(lesson_id: int) -> Response:
    return course_document(lesson_id, web_course=request.args.get('mode') == 'course',
                           final_exam_v1=True, track_open=True)


@api_native_lessons.post('/lessons/<int:lesson_id>/final-exam/v1/start', defaults={'operation': 'start'})
@api_native_lessons.post('/lessons/<int:lesson_id>/final-exam/v1/resume', defaults={'operation': 'resume'})
@csrf.exempt
@api_bearer_required
@limiter.limit('10 per minute', key_func=get_authenticated_user_key)
@require_visible_native_lesson
def native_final_exam_edition(lesson_id: int, operation: str) -> Response | tuple[Response, int]:
    from app.curriculum.final_exam import edition_document

    return edition_document(lesson_id, request.get_json(silent=True), start=operation == 'start', web=False)


@api_native_lessons.post('/lessons/<int:lesson_id>/final-exam/v1/submit')
@csrf.exempt
@api_bearer_required
@limiter.limit('30 per minute', key_func=get_authenticated_user_key)
@require_visible_native_lesson
def native_final_exam_submit(lesson_id: int) -> Response | tuple[Response, int]:
    return course_submission(lesson_id, allow_web_course=True, require_final_exam_v1=True)


@api_native_lessons.get('/lessons/<int:lesson_id>/final-exam/v1/attempts')
@api_bearer_required
@require_visible_native_lesson
def native_final_exam_history(lesson_id: int) -> Response:
    from app.curriculum.final_exam import receipt_history

    return receipt_history(lesson_id)


@api_native_lessons.get('/lessons/<int:lesson_id>/final-exam/v1/attempts/<receipt_id>')
@api_bearer_required
@require_visible_native_lesson
def native_final_exam_receipt(lesson_id: int, receipt_id: str) -> Response:
    from app.curriculum.final_exam import owned_receipt, receipt_payload

    return jsonify(receipt_payload(owned_receipt(lesson_id, receipt_id)))


@api_native_lessons.post('/lessons/<int:lesson_id>/final-exam/v1/attempts/<receipt_id>/disputes')
@csrf.exempt
@api_bearer_required
@limiter.limit('10 per minute', key_func=get_authenticated_user_key)
@require_visible_native_lesson
def native_final_exam_dispute(lesson_id: int, receipt_id: str) -> Response:
    from app.curriculum.final_exam import report_variant

    return jsonify(report_variant(lesson_id, receipt_id, request.get_json(silent=True)))


@api_native_lessons.post('/lessons/<int:lesson_id>/final-exam/v1/attempts/<receipt_id>/reaction')
@csrf.exempt
@api_bearer_required
@limiter.limit('20 per minute', key_func=get_authenticated_user_key)
@require_visible_native_lesson
def native_final_exam_feedback(lesson_id: int, receipt_id: str) -> Response:
    from app.curriculum.final_exam import rate_exam

    return jsonify(rate_exam(lesson_id, receipt_id, request.get_json(silent=True)))
