# app/curriculum/security.py

import re
from functools import wraps
from typing import Any, Dict, List, Optional, Union

import bleach
from flask import abort, flash, jsonify, redirect, request, url_for
from flask_login import current_user
from markupsafe import escape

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


def check_lesson_access(lesson_id: int) -> bool:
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
    if not lesson:
        return False

    # Module-level prerequisites must always be satisfied — even if the user
    # already touched a lesson in this module (stray/legacy progress rows could
    # otherwise bypass checkpoints via direct URL on lesson 2+).
    if not check_module_access(lesson.module_id):
        return False

    # Already completed lessons are always accessible (for review)
    own_progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson_id,
    ).first()
    # Reviews remain accessible. An open draft also stays accessible after
    # renumbering, except while an earlier quiz still requires corrections.
    if own_progress is not None and own_progress.status == 'completed':
        return True

    from app.daily_plan.quiz_corrections import pending_correction_blocks_lesson
    from app.utils.db import db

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

    # Get the module
    module = Module.query.get(module_id)
    if not module:
        return False

    # Explicit prerequisites (declared in Module.prerequisites JSON) must always
    # be satisfied — even if the user already touched a lesson in this module.
    # This protects against bypass via direct lesson URL after a stray progress
    # row was created.
    #
    # Pass the user's placement floor (onboarding_level order) so the gate
    # matches the plan spine: find_next_lesson_linear surfaces lessons using
    # check_prerequisites(min_level_order=...), so a placement-test C1 student
    # is offered C1 lessons whose below-placement (e.g. B1) prereqs are skipped.
    # Without the same floor here the gate would 403/redirect the very lesson
    # the plan just offered.
    if module.prerequisites:
        from app.daily_plan.linear.progression import _user_min_level_order
        from app.utils.db import db

        min_order = _user_min_level_order(current_user.id, db)
        accessible, _reasons = module.check_prerequisites(
            current_user.id, min_level_order=min_order,
        )
        if not accessible:
            return False

    # Check if user has started any lesson in this module
    module_progress = LessonProgress.query.filter_by(
        user_id=current_user.id
    ).join(Lessons).filter(
        Lessons.module_id == module_id
    ).first()

    # If user has progress in this module, they can access it
    if module_progress:
        return True

    # Check if this is the first module in a level
    first_module = Module.query.filter_by(
        level_id=module.level_id
    ).order_by(Module.number).first()

    # Guard against an empty level (no modules) — first_module can be None
    # (audit E-039).
    #
    # NB (audit E-038): the first module of ANY level is auto-accessible, which
    # does NOT verify the previous CEFR level is complete. This is intentional
    # for placement users (onboarding floor lets them start mid-spine without a
    # 403 — see _user_min_level_order). The safeguard against a B1 user jumping
    # to C2's first module is that higher-level ENTRY modules must carry
    # Module.prerequisites; adding a hard previous-level check here would
    # re-break placement access, so it is deliberately left to prereqs data.
    if first_module is not None and module.id == first_module.id:
        return True

    # Check if user has completed the previous module (80% threshold). Find it
    # by the greatest number < this one rather than strictly number-1, so a gap
    # in module numbering (1,2,4) doesn't make module 4 unreachable (E-039).
    if module.number and module.number > 1:
        prev_module = Module.query.filter(
            Module.level_id == module.level_id,
            Module.number < module.number,
        ).order_by(Module.number.desc()).first()

        if prev_module:
            # Check completion percentage of previous module
            total_lessons = Lessons.query.filter_by(module_id=prev_module.id).count()
            completed_count = LessonProgress.query.filter_by(
                user_id=current_user.id,
                status='completed'
            ).join(Lessons).filter(
                Lessons.module_id == prev_module.id
            ).count()

            completion_percentage = (completed_count / total_lessons * 100) if total_lessons > 0 else 0
            
            # Require 80% completion to unlock next module
            if completion_percentage >= 80:
                return True

    return False


def _is_api_request() -> bool:
    """Detect whether the current request expects a JSON/API response."""
    path = (request.path or '')
    if '/api/' in path:
        return True
    if request.is_json:
        return True
    best = request.accept_mimetypes.best_match(['application/json', 'text/html'])
    return best == 'application/json'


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
        if not lesson:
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

        if check_lesson_access(lesson_id):
            return f(*args, **kwargs)

        if _is_api_request():
            return jsonify({
                'success': False,
                'error': 'Module is locked. Complete prerequisites to unlock this lesson.',
            }), 403

        flash('Модуль заблокирован: выполните предыдущие задания, чтобы открыть урок.', 'warning')
        module = lesson.module
        if module and module.level:
            return redirect(url_for(
                'learn.learn_by_module',
                level_code=module.level.code.lower(),
                module_number=module.number,
            ))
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
