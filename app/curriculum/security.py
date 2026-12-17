# app/curriculum/security.py

import re
from functools import wraps
from typing import Any, Dict, List, Optional, Union

import bleach
from flask import abort, flash, jsonify, make_response, redirect, request, url_for
from flask_login import current_user
from markupsafe import escape
from sqlalchemy import true
from sqlalchemy.orm import joinedload

from app.curriculum.models import LessonProgress, Lessons, Module

# Allowed HTML tags for content sanitization
ALLOWED_TAGS = [
    'p', 'br', 'strong', 'em', 'u', 'ol', 'ul', 'li',
    'blockquote', 'code', 'pre', 'h3', 'h4', 'h5', 'h6',
    'a', 'span', 'div'
]

ALLOWED_ATTRIBUTES = {
    'a': ['href', 'title'],
    'span': ['class'],
    'div': ['class'],
}


def sanitize_html(text: str) -> str:
    """
    Sanitize HTML content to prevent XSS attacks.
    
    Args:
        text: Raw HTML string
        
    Returns:
        Sanitized HTML string
    """
    if not text:
        return ""

    # Clean the HTML
    cleaned = bleach.clean(
        text,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRIBUTES,
        strip=True
    )

    # Additional cleanup for javascript: and other dangerous protocols
    cleaned = re.sub(r'javascript:', '', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'on\w+\s*=', '', cleaned, flags=re.IGNORECASE)

    return cleaned


def sanitize_json_content(content: Union[Dict, List, Any]) -> Union[Dict, List, Any]:
    """
    Recursively sanitize JSON content for safe storage and display.
    
    Args:
        content: JSON-serializable content
        
    Returns:
        Sanitized content
    """
    if isinstance(content, dict):
        return {
            key: sanitize_json_content(value)
            for key, value in content.items()
        }
    elif isinstance(content, list):
        return [sanitize_json_content(item) for item in content]
    elif isinstance(content, str):
        # For regular strings, escape HTML
        return escape(content)
    else:
        return content


def validate_lesson_content(lesson_type: str, content: Dict) -> tuple[bool, Optional[str]]:
    """
    Validate lesson content structure based on lesson type.
    
    Args:
        lesson_type: Type of lesson (vocabulary, grammar, quiz, etc.)
        content: Lesson content dictionary
        
    Returns:
        Tuple of (is_valid, error_message)
    """
    if not isinstance(content, dict) and not isinstance(content, list):
        return False, "Content must be a dictionary or list"

    if lesson_type == 'vocabulary':
        if isinstance(content, list):
            for item in content:
                if not isinstance(item, dict):
                    return False, "Vocabulary items must be dictionaries"
                if 'word' not in item and 'front' not in item:
                    return False, "Vocabulary items must have 'word' or 'front' field"
        elif 'words' not in content and 'items' not in content:
            return False, "Vocabulary content must have 'words' or 'items' field"

    elif lesson_type == 'grammar':
        required_fields = ['title', 'content']
        for field in required_fields:
            if field not in content:
                return False, f"Grammar content must have '{field}' field"

    elif lesson_type == 'quiz':
        if 'questions' not in content:
            return False, "Quiz content must have 'questions' field"

        questions = content.get('questions', [])
        if not isinstance(questions, list):
            return False, "Questions must be a list"

        for i, question in enumerate(questions):
            if not isinstance(question, dict):
                return False, f"Question {i + 1} must be a dictionary"
            if 'question' not in question:
                return False, f"Question {i + 1} must have 'question' field"
            if 'options' not in question or not isinstance(question['options'], list):
                return False, f"Question {i + 1} must have 'options' list"
            if 'correct' not in question:
                return False, f"Question {i + 1} must have 'correct' field"

    elif lesson_type == 'matching':
        if 'pairs' not in content:
            return False, "Matching content must have 'pairs' field"

        pairs = content.get('pairs', [])
        if not isinstance(pairs, list):
            return False, "Pairs must be a list"

        for i, pair in enumerate(pairs):
            if not isinstance(pair, dict):
                return False, f"Pair {i + 1} must be a dictionary"
            if 'left' not in pair or 'right' not in pair:
                return False, f"Pair {i + 1} must have 'left' and 'right' fields"

    elif lesson_type == 'text':
        if 'content' not in content and 'text' not in content:
            return False, "Text lesson must have 'content' or 'text' field"

    elif lesson_type == 'card':
        # Card lessons can have various structures
        pass

    return True, None


def check_lesson_access(
    lesson_id: int, *, locale: str | None = None, correction_attempt: str | None = None,
) -> bool:
    """
    Check if current user has access to a lesson.
    
    Args:
        lesson_id: ID of the lesson to check
        
    Returns:
        True if user has access, False otherwise
    """
    if not current_user.is_authenticated:
        return False

    # Temporary admin preview mode: admins can open any curriculum lesson
    # regardless of module locks or previous lesson completion.
    if getattr(current_user, 'is_admin', False):
        return True

    # Get the lesson
    lesson = Lessons.query.get(lesson_id)
    if not lesson_is_visible(lesson, current_user):
        return False

    # Paid levels (inert while premium is off). Callers that want to show the
    # paywall instead of «locked» check lesson_premium_blocked first.
    from app.premium.gates import lesson_premium_blocked

    if lesson_premium_blocked(current_user, lesson):
        return False

    from app.curriculum.explanation_settings import learner_locale, lesson_available, russian_fallback_allowed, spine_lesson_available
    from app.curriculum.localizations import has_current_translation

    # Explicit locales come from verified presentations. Their callers check
    # the issued revision before using the lesson content.
    if locale is None:
        preference = learner_locale(current_user)
        if getattr(current_user, 'strict_course_locale', False) is True:
            available = spine_lesson_available(lesson, preference, strict=True)
        else:
            available = lesson_available(lesson, preference)
    else:
        available = (russian_fallback_allowed(lesson.module.level, locale)
                     or has_current_translation(lesson, locale, require_enabled=False))
    own_progress = None
    if not available:
        if not correction_attempt:
            return False
        from app.daily_plan.quiz_corrections import correction_state, issued_correction_lesson

        own_progress = LessonProgress.query.filter_by(user_id=current_user.id, lesson_id=lesson_id).first()
        if ((correction_state(own_progress) or {}).get('attempt_id') != correction_attempt
                or issued_correction_lesson(lesson, own_progress) is None):
            return False

    # Module-level prerequisites must always be satisfied — even if the user
    # already touched a lesson in this module (stray/legacy progress rows could
    # otherwise bypass checkpoints via direct URL on lesson 2+).
    if not check_module_access(lesson.module_id):
        return False

    from app.curriculum.progression import user_course_floor
    from app.utils.db import db

    floor = user_course_floor(current_user.id, db)
    if not lesson.module.is_published or not floor.on_route(lesson.module):
        # Another edition: lesson_is_visible already required the learner's own
        # progress on this lesson, so this is review of their history.
        return True
    if getattr(current_user, 'course_entry_module_id', None) is not None:
        if floor.entry is not None and floor.below_floor(lesson.module):
            return True

    # Already completed lessons are always accessible (for review)
    if own_progress is None:
        own_progress = LessonProgress.query.filter_by(
            user_id=current_user.id,
            lesson_id=lesson_id,
        ).first()
    # Reviews remain accessible. An open draft also stays accessible after
    # renumbering, except while an earlier quiz still requires corrections.
    if own_progress is not None and own_progress.status == 'completed':
        return True

    from app.daily_plan.quiz_corrections import pending_correction_blocks_lesson

    if pending_correction_blocks_lesson(current_user.id, lesson, db):
        return False
    if own_progress is not None:
        return True

    module_lessons = Lessons.query.filter_by(
        module_id=lesson.module_id,
    ).order_by(Lessons.number, Lessons.id).all()

    if not module_lessons:
        return False

    if lesson.id == module_lessons[0].id:
        return True

    # Otherwise, previous lesson in order must be completed
    prev_lesson = None
    for ml in module_lessons:
        if ml.id == lesson.id:
            break
        prev_lesson = ml

    if prev_lesson is None:
        return check_module_access(lesson.module_id)

    prev_progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=prev_lesson.id,
    ).first()
    return prev_progress is not None and prev_progress.status == 'completed'


def check_module_access(module_id: int) -> bool:
    """
    Check if current user has access to a module.
    
    Args:
        module_id: ID of the module to check
        
    Returns:
        True if user has access, False otherwise
    """
    if not current_user.is_authenticated:
        return False

    # Temporary admin preview mode: admins can open any curriculum module.
    if getattr(current_user, 'is_admin', False):
        return True

    from app.curriculum.progression import CourseProgression
    from app.utils.db import db

    return CourseProgression(current_user.id, db).allows(db.session.get(Module, module_id))


def _has_module_history(user, module_id, *, completed=False) -> bool:
    user_id = getattr(user, 'id', None)
    query = LessonProgress.query.join(Lessons).filter(
        LessonProgress.user_id == user_id, Lessons.module_id == module_id,
    )
    if completed:
        query = query.filter(LessonProgress.status == 'completed')
    return user_id is not None and query.first() is not None


def retired_with_history(module, user) -> bool:
    """A retired (unpublished) v1 module the learner finished lessons in: review stays open (D40, 3.6).

    v1 of a level is retired only after every v1 learner finished it; drafts of
    v2 never qualify.
    """
    return (module is not None and not module.is_published and module.curriculum_version == 1
            and _has_module_history(user, module.id, completed=True))


def module_is_visible(module, user):
    """Published and on the learner's edition, or holding their own history (D40)."""
    if module is None:
        return False
    if getattr(user, 'is_admin', False):
        return True
    if not module.is_published:
        return getattr(user, 'id', None) is not None and retired_with_history(module, user)
    if getattr(user, 'id', None) is None:
        # Anonymous callers have no edition; every lesson route requires login anyway.
        return True
    from app.curriculum.progression import module_on_learner_route
    from app.utils.db import db

    return module_on_learner_route(module, user, db) or _has_module_history(user, module.id)


def lesson_is_visible(lesson, user):
    """A lesson of another edition stays visible only where the learner has their own progress."""
    if lesson is None or not module_is_visible(lesson.module, user):
        return False
    if getattr(user, 'is_admin', False) or getattr(user, 'id', None) is None:
        return True
    from app.curriculum.progression import module_on_learner_route
    from app.utils.db import db

    own = LessonProgress.query.filter_by(user_id=getattr(user, 'id', None), lesson_id=lesson.id)
    if not lesson.module.is_published:
        # Retired v1: only the lessons the learner finished stay open for review.
        return own.filter_by(status='completed').first() is not None
    if module_on_learner_route(lesson.module, user, db):
        return True
    return own.first() is not None


def reload_lesson(lesson_id):
    # Publication is on the module. Refresh both rows even if an earlier
    # access check already loaded them into this session.
    return Lessons.query.options(joinedload(Lessons.module)).populate_existing().filter_by(id=lesson_id).one_or_none()


def unavailable_lesson_response() -> tuple:
    from flask import render_template
    from app.api.errors import api_error
    from app.curriculum.explanation_settings import learner_locale, locale_choices
    from app.curriculum.learner_messages import lesson_unavailable_message, switch_language_message

    locale = learner_locale(current_user)
    message = lesson_unavailable_message(locale)
    if _is_api_request():
        return api_error('lesson_locale_unavailable', message, 404)
    alternatives = [(code, name) for code, name in locale_choices(current_user) if code in {'ru', 'en'}]
    return render_template('curriculum/lesson_locale_unavailable.html',
                           message=message, alternatives=alternatives,
                           switch_message=switch_language_message(locale)), 404


def require_fresh_lesson_access(lesson_id: int, *, locale: str | None = None) -> Lessons:
    lesson = reload_lesson(lesson_id)
    if not lesson_is_visible(lesson, current_user):
        if _is_api_request():
            abort(make_response(jsonify(success=False, error='lesson_unavailable',
                                        message='Урок больше недоступен. Откройте актуальный курс.'), 404))
        abort(404)
    if locale is None and request.endpoint == 'curriculum_lessons.submit_lesson':
        if issued := legacy_presentation_claims(lesson_id):
            locale = issued.get('explanation_locale', 'ru')
    _raise_if_premium_lesson(lesson)
    accessible = check_lesson_access(lesson_id) if locale is None else check_lesson_access(lesson_id, locale=locale)
    if not accessible:
        if _is_api_request():
            abort(make_response(jsonify(success=False, error='lesson_locked', message='Урок недоступен.'), 403))
        abort(403)
    return lesson


def _raise_if_premium_lesson(lesson) -> None:
    """Show the paywall (or a ``premium_required`` 403) for a paid-level lesson."""
    if getattr(current_user, 'is_admin', False):
        return
    from app.premium.gates import PremiumRequired, lesson_premium_blocked

    if lesson_premium_blocked(current_user, lesson):
        raise PremiumRequired('curriculum')


def lesson_or_404(lesson_id):
    lesson = Lessons.query.get(lesson_id)
    if not lesson_is_visible(lesson, current_user):
        abort(404)
    return lesson


def _module_history(user):
    from app.utils.db import db

    return db.session.query(LessonProgress.id).join(Lessons, Lessons.id == LessonProgress.lesson_id).filter(
        Lessons.module_id == Module.id, LessonProgress.user_id == getattr(user, 'id', None),
    )


def retired_history_clause(user):
    """A retired (unpublished) v1 module where the learner finished lessons (3.6)."""
    finished = _module_history(user).filter(LessonProgress.status == 'completed').exists()
    return ~Module.is_published & (Module.curriculum_version == 1) & finished


def visible_module_clause(user):
    """SQL predicate on ``Module`` for what the learner may browse (D40).

    Published modules of the learner's edition, modules of the other edition
    where they have their own history, and retired v1 modules where they
    finished lessons. Also usable inside ``CEFRLevel.modules.any(...)``.
    """
    if getattr(user, 'is_admin', False):
        return true()
    if getattr(user, 'id', None) is None:
        return Module.is_published
    from app.curriculum.progression import learner_route
    from app.utils.db import db

    return ((Module.is_published & (learner_route(user, db) | _module_history(user).exists()))
            | retired_history_clause(user))


def visible_modules(query, user):
    """Filter a query joined to ``Module`` to what the learner may browse (see visible_module_clause)."""
    if getattr(user, 'is_admin', False):
        return query
    return query.filter(visible_module_clause(user))


def _is_api_request() -> bool:
    """Detect whether the current request expects a JSON/API response."""
    path = (request.path or '')
    if '/api/' in path:
        return True
    if request.is_json:
        return True
    best = request.accept_mimetypes.best_match(['application/json', 'text/html'])
    return best == 'application/json'


def legacy_presentation_claims(lesson_id: int) -> dict | None:
    from itsdangerous import BadSignature
    from app.api.native_lessons import _signer

    token = request.headers.get('X-Lesson-Presentation')
    if not token:
        return None
    try:
        scope = _signer().loads(token, max_age=21600)
    except BadSignature:
        return None
    if (isinstance(scope, dict) and scope.get('legacy_gap') == lesson_id
            and scope.get('user') == current_user.id):
        return scope
    return None


def require_lesson_access(f):
    """
    Decorator to check lesson access permissions.

    - Returns 404 when the lesson does not exist.
    - For HTML requests: flash + redirect to the module view when the user
      lacks access (e.g. prerequisites not met or preceding lesson incomplete).
    - For JSON/API requests: abort with a 403 JSON response.
    """

    @wraps(f)
    def decorated_function(*args, **kwargs):
        lesson_id = kwargs.get('lesson_id')
        if not lesson_id:
            abort(400, "Lesson ID is required")

        lesson = Lessons.query.get(lesson_id)
        if not lesson_is_visible(lesson, current_user):
            if _is_api_request():
                return jsonify({'success': False, 'error': 'Lesson not found'}), 404
            abort(404)

        # Temporary admin preview mode: keep this explicit at the decorator
        # boundary so every lesson route/API using @require_lesson_access is
        # unlocked for admins without depending on progression state.
        if getattr(current_user, 'is_admin', False):
            return f(*args, **kwargs)

        # Block plan-driven entry when the user has paused the daily plan.
        # The pause is a soft block: catalogue access (no ``from=linear_plan``)
        # remains open so the user can still browse content, but the plan
        # itself doesn't push them into lessons.
        from app.daily_plan.service import is_plan_paused
        from_param = ''
        try:
            from_param = (request.args.get('from') or '').strip()
        except RuntimeError:
            from_param = ''
        if from_param == 'linear_plan' and is_plan_paused(current_user):
            if _is_api_request():
                return jsonify({
                    'success': False,
                    'error': 'plan_paused',
                    'message': 'План на паузе',
                }), 403
            flash('План на паузе', 'info')
            return redirect(url_for('words.dashboard'))

        from app.curriculum.explanation_settings import learner_locale, lesson_available

        issued = legacy_presentation_claims(lesson_id) if request.endpoint in {
            'curriculum_lessons.check_sentence_completion_item', 'curriculum_lessons.submit_lesson',
        } else None
        locale = issued.get('explanation_locale', 'ru') if issued else learner_locale(current_user)
        correction_attempt = kwargs.get('correction_attempt')
        if not (issued or correction_attempt) and not lesson_available(lesson, locale):
            return unavailable_lesson_response()
        access_options = {'locale': locale} if issued else {}
        if correction_attempt:
            access_options['correction_attempt'] = correction_attempt
        _raise_if_premium_lesson(lesson)
        if check_lesson_access(lesson_id, **access_options):
            return f(*args, **kwargs)

        if _is_api_request():
            return jsonify({
                'success': False,
                'error': 'Module is locked. Complete prerequisites to unlock this lesson.',
            }), 403

        flash('Модуль заблокирован: выполните предыдущие задания, чтобы открыть урок.', 'warning')
        module = lesson.module
        if module and module.level:
            from app.curriculum.url_helpers import module_page_url
            return redirect(module_page_url(module))
        return redirect(url_for('learn.learn_index'))

    return decorated_function


def require_module_access(f):
    """
    Decorator to check module access permissions.
    """

    @wraps(f)
    def decorated_function(*args, **kwargs):
        module_id = kwargs.get('module_id')
        if not module_id:
            abort(400, "Module ID is required")

        if not module_is_visible(Module.query.get(module_id), current_user):
            abort(404)
        if not check_module_access(module_id):
            abort(403, "You don't have access to this module")

        return f(*args, **kwargs)

    return decorated_function


def validate_file_upload(file, max_size_mb: int = 10, allowed_extensions: set = None) -> tuple[bool, Optional[str]]:
    """
    Validate uploaded file for security.
    
    Args:
        file: FileStorage object
        max_size_mb: Maximum file size in MB
        allowed_extensions: Set of allowed file extensions
        
    Returns:
        Tuple of (is_valid, error_message)
    """
    if not file:
        return False, "No file provided"

    # Check file size
    file.seek(0, 2)  # Seek to end
    file_size = file.tell()
    file.seek(0)  # Reset to beginning

    if file_size > max_size_mb * 1024 * 1024:
        return False, f"File size exceeds {max_size_mb}MB limit"

    # Check file extension
    if allowed_extensions:
        filename = file.filename
        if not filename:
            return False, "File has no filename"

        ext = filename.rsplit('.', 1)[1].lower() if '.' in filename else ''
        if ext not in allowed_extensions:
            return False, f"File type .{ext} is not allowed. Allowed types: {', '.join(allowed_extensions)}"

    # Check for potential malicious content in filename
    if file.filename:
        # Remove any path components
        safe_filename = file.filename.rsplit('/', 1)[-1]
        safe_filename = safe_filename.rsplit('\\', 1)[-1]

        # Check for suspicious patterns. NB: a bare 'script' substring was
        # removed (audit E-040) — it false-rejected legit names like
        # transcript.mp3 / manuscript.txt. '<'/'>' still block <script> tags;
        # dangerous executables/scripts are matched by EXTENSION below.
        lowered = safe_filename.lower()
        for pattern in ('..', '<', '>'):
            if pattern in lowered:
                return False, f"Filename contains suspicious pattern: {pattern}"

        dangerous_exts = ('.exe', '.bat', '.cmd', '.js', '.sh', '.php')
        for ext in dangerous_exts:
            if lowered.endswith(ext):
                return False, f"Filename has a disallowed extension: {ext}"

    return True, None


def safe_int(value: Any, default: int = 0) -> int:
    """
    Safely convert value to integer.
    
    Args:
        value: Value to convert
        default: Default value if conversion fails
        
    Returns:
        Integer value
    """
    try:
        return int(value)
    except (ValueError, TypeError):
        return default


def safe_float(value: Any, default: float = 0.0) -> float:
    """
    Safely convert value to float.
    
    Args:
        value: Value to convert
        default: Default value if conversion fails
        
    Returns:
        Float value
    """
    try:
        return float(value)
    except (ValueError, TypeError):
        return default
