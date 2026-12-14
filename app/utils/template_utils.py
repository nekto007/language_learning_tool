import copy
import datetime
import logging
import re

import bleach
from flask import request

logger = logging.getLogger(__name__)

try:
    from markupsafe import Markup
except ImportError:
    from flask import Markup


def url_params_with_updated_args(**updates):
    """
    Generate a dictionary of URL parameters based on current request args,
    but with specified parameters updated or removed.

    Usage in template:
    {{ url_for('endpoint', **url_params(page=2, sort='name')) }}

    Args:
        **updates: Parameters to update. Use None to remove a parameter.

    Returns:
        dict: Updated URL parameters
    """
    args = copy.deepcopy(request.args.to_dict(flat=True))

    # Update/add parameters
    for key, value in updates.items():
        if value is None:
            # Remove parameter if value is None
            if key in args:
                del args[key]
        else:
            # Add or update parameter
            args[key] = str(value)  # Convert values to strings for URL parameters

    return args


def format_chapter_text(text):
    """
    Format chapter text for HTML display
    Handles various newline patterns and converts to proper paragraphs
    """
    if not text:
        return ""
    
    # Handle different newline patterns
    # Escaped newlines from database
    text = text.replace('\\n\\n', '\n\n')
    text = text.replace('\\n', '\n')
    
    # Split into paragraphs
    if '\n\n' in text:
        paragraphs = text.split('\n\n')
    else:
        # If no double newlines, split by single newlines but be more conservative
        paragraphs = [text]
    
    html_parts = []
    for paragraph in paragraphs:
        clean_paragraph = paragraph.strip()
        if clean_paragraph:
            # Replace remaining single newlines with spaces within paragraphs
            clean_paragraph = clean_paragraph.replace('\n', ' ')
            # Clean up multiple spaces
            clean_paragraph = re.sub(r'\s+', ' ', clean_paragraph)
            # Imports may contain literal HTML, including entity-decoded FB2
            # text. Retain basic book emphasis, but never trust events, links,
            # embedded documents, or active markup from the source file.
            clean_paragraph = bleach.clean(
                clean_paragraph,
                tags=('b', 'i', 'em', 'strong', 'u', 's', 'br', 'code', 'sub', 'sup'),
                attributes={}, protocols=(), strip=True,
            )
            html_parts.append(f'<p class="mb-4">{clean_paragraph}</p>')
    
    return Markup('\n'.join(html_parts))


def init_template_utils(app):
    """
    Register template utility functions with the Flask app.

    Args:
        app: Flask application instance
    """

    from app.utils.metrika import init_metrika
    init_metrika(app)

    @app.context_processor
    def utility_processor():
        from datetime import datetime

        from app.utils.gtag_events import consume_gtag_events
        return {
            'url_params': url_params_with_updated_args,
            'now': datetime.now,
            'pending_gtag_events': consume_gtag_events(),
        }

    @app.context_processor
    def inject_curriculum_data():
        """Инжектирует данные о курсах в шаблоны"""

        def get_cefr_levels():
            from flask_login import current_user
            from app.curriculum.explanation_settings import learner_locale, level_available
            from app.curriculum.routes.public import public_course_levels

            levels = public_course_levels().all()
            locale = learner_locale(current_user)
            return [level for level in levels if level_available(level, locale)]

        def get_user_lessons():
            from flask_login import current_user

            from app.curriculum.models import LessonProgress, Lessons, Module
            from app.curriculum.security import visible_modules

            if not current_user.is_authenticated:
                return []

            # Получаем 5 последних активных уроков пользователя
            lessons = visible_modules(
                Lessons.query.join(LessonProgress, Lessons.id == LessonProgress.lesson_id).join(Module),
                current_user,
            ).filter(
                LessonProgress.user_id == current_user.id,
                LessonProgress.status == 'in_progress'
            ).order_by(
                LessonProgress.last_activity.desc()
            ).limit(5).all()

            return lessons

        def get_curriculum_progress():
            """Получает прогресс пользователя по курсам для дашборда"""
            from flask_login import current_user

            from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
            from app.curriculum.security import visible_modules

            if not current_user.is_authenticated:
                return []

            # Получаем все уровни
            levels = CEFRLevel.query.order_by(CEFRLevel.order).all()

            result = []
            for level in levels:
                # Получаем все уроки для этого уровня
                level_modules = visible_modules(Module.query, current_user).filter_by(level_id=level.id).all()
                module_ids = [m.id for m in level_modules]

                if not module_ids:
                    continue  # Пропускаем уровни без модулей

                # Получаем все уроки для этих модулей
                lessons = Lessons.query.filter(Lessons.module_id.in_(module_ids)).all()

                if not lessons:
                    continue  # Пропускаем уровни без уроков

                # Получаем прогресс пользователя по этим урокам
                progress_records = LessonProgress.query.filter(
                    LessonProgress.user_id == current_user.id,
                    LessonProgress.lesson_id.in_([lesson.id for lesson in lessons])
                ).all()

                completed_lessons = [p for p in progress_records if p.status == 'completed']
                in_progress_lessons = [p for p in progress_records if p.status == 'in_progress']

                # Находим текущий урок пользователя
                current_lesson = None
                if in_progress_lessons:
                    # Берем урок с самой последней активностью
                    latest_progress = max(in_progress_lessons, key=lambda p: p.last_activity or datetime.datetime.min)
                    current_lesson = Lessons.query.get(latest_progress.lesson_id)

                # Вычисляем прогресс
                total_lessons = len(lessons)
                completed_count = len(completed_lessons)
                progress_percent = int((completed_count / total_lessons) * 100) if total_lessons > 0 else 0

                # Добавляем данные в результат
                result.append({
                    'level': level,
                    'progress': progress_percent,
                    'completed': completed_count,
                    'total': total_lessons,
                    'current_lesson': current_lesson
                })

            # Возвращаем только уровни, по которым есть прогресс или которые следующие в очереди
            active_levels = [level_data for level_data in result if level_data['progress'] > 0]

            # Если нет активных уровней, добавляем первый доступный уровень
            if not active_levels and result:
                active_levels = [result[0]]

            return active_levels

        def translate_lesson_type(lesson_type):
            """Переводит тип урока на русский язык"""
            translations = {
                'vocabulary': 'Словарь',
                'grammar': 'Грамматика',
                'quiz': 'Тест',
                'matching': 'Сопоставление',
                'text': 'Текст',
                'card': 'Карточки',
                'final_test': 'Итоговый тест'
            }
            return translations.get(lesson_type, lesson_type.capitalize())

        def get_lesson_url(lesson):
            """Получить URL для урока"""
            from app.curriculum.url_helpers import get_beautiful_lesson_url
            return get_beautiful_lesson_url(lesson)

        def get_active_book_course():
            """Возвращает активный книжный курс пользователя для навбара"""
            from flask_login import current_user
            if not current_user.is_authenticated:
                return None
            try:
                from app.curriculum.book_courses import BookCourseEnrollment
                enrollment = BookCourseEnrollment.query.filter_by(
                    user_id=current_user.id
                ).order_by(BookCourseEnrollment.last_activity.desc()).first()
                if enrollment:
                    return {
                        'course': enrollment.course,
                        'current_module': enrollment.current_module
                    }
            except Exception:
                logger.exception("Failed to get active book course for navbar")
            return None

        def get_active_curriculum_lesson():
            """Возвращает последний активный урок обычного курса для навбара"""
            from flask_login import current_user
            if not current_user.is_authenticated:
                return None
            try:
                from app.curriculum.models import LessonProgress, Lessons, Module
                from app.curriculum.explanation_settings import learner_locale, lesson_available
                from app.curriculum.security import visible_modules

                progress = visible_modules(LessonProgress.query.join(Lessons).join(Module), current_user).filter(
                    LessonProgress.user_id == current_user.id, LessonProgress.status == 'in_progress',
                ).order_by(LessonProgress.last_activity.desc()).first()
                if progress:
                    lesson = Lessons.query.get(progress.lesson_id)
                    if lesson and lesson.module and lesson_available(lesson, learner_locale(current_user)):
                        return {
                            'lesson': lesson,
                            'module': lesson.module,
                            'level': lesson.module.level,
                            'url': f'/learn/{lesson.id}/'
                        }
            except Exception:
                logger.exception("Failed to get active curriculum lesson for navbar")
            return None

        def get_active_grammar_topic():
            """Возвращает последнюю активную грамматическую тему для навбара"""
            from flask_login import current_user
            if not current_user.is_authenticated:
                return None
            try:
                from app.grammar_lab.models import GrammarTopic, UserGrammarTopicStatus
                status = UserGrammarTopicStatus.query.filter(
                    UserGrammarTopicStatus.user_id == current_user.id,
                    UserGrammarTopicStatus.status.in_(['theory_completed', 'practicing'])
                ).order_by(UserGrammarTopicStatus.updated_at.desc()).first()
                if status:
                    topic = GrammarTopic.query.get(status.topic_id)
                    if topic:
                        return topic
            except Exception:
                logger.exception("Failed to get active grammar topic for navbar")
            return None

        def get_words_due_count() -> int:
            """Return count of word cards due for review (for nav badge).

            Delegates to the canonical counter so the badge cannot drift from
            what /study will actually serve. The hand-rolled query it replaces
            counted only eng-rus, ignored exclusions and rests, and compared an
            aware end-of-day against the naive column — so the badge could show
            work the session refused to hand out.
            """
            from flask_login import current_user
            if not current_user.is_authenticated:
                return 0
            try:
                from app.srs.counting import count_due_cards
                return count_due_cards(current_user.id)
            except Exception:
                logger.exception("Failed to get words due count for navbar")
                return 0

        def get_grammar_due_count() -> int:
            """Return count of grammar exercises due for review (for nav badge)."""
            from flask_login import current_user
            if not current_user.is_authenticated:
                return 0
            try:
                from datetime import datetime, timezone

                from sqlalchemy import func, or_

                from app.grammar_lab.models import UserGrammarExercise
                from app.utils.db import db
                now = datetime.now(timezone.utc)
                end_of_today = now.replace(hour=23, minute=59, second=59, microsecond=999999)
                count = db.session.query(func.count(UserGrammarExercise.id)).filter(
                    UserGrammarExercise.user_id == current_user.id,
                    UserGrammarExercise.state.in_(['learning', 'review', 'relearning']),
                    or_(
                        UserGrammarExercise.next_review.is_(None),
                        UserGrammarExercise.next_review <= end_of_today
                    )
                ).scalar() or 0
                return count
            except Exception:
                logger.exception("Failed to get grammar due count for navbar")
                return 0

        return dict(
            get_cefr_levels=get_cefr_levels,
            get_user_lessons=get_user_lessons,
            get_curriculum_progress=get_curriculum_progress,
            translate_lesson_type=translate_lesson_type,
            get_lesson_url=get_lesson_url,
            get_active_book_course=get_active_book_course,
            get_active_curriculum_lesson=get_active_curriculum_lesson,
            get_active_grammar_topic=get_active_grammar_topic,
            get_words_due_count=get_words_due_count,
            get_grammar_due_count=get_grammar_due_count
        )

    @app.context_processor
    def inject_xp_data():
        """Inject user XP and level data into templates (cached for 60 seconds)"""
        from flask_login import current_user

        from app.achievements.models import UserStatistics
        from app.achievements.xp_service import get_level_info
        from app.curriculum.cache import cache

        if not current_user.is_authenticated:
            return {}

        # Try to get from cache first
        cache_key = f'user_xp_{current_user.id}'
        cached_data = cache.get(cache_key)
        if cached_data:
            return cached_data

        stats = UserStatistics.query.filter_by(user_id=current_user.id).first()
        total_xp = (stats.total_xp if stats else 0) or 0
        info = get_level_info(total_xp)

        result = {
            'user_xp': total_xp,
            'user_level': info.current_level,
            'xp_to_next_level': info.xp_to_next,
            'xp_progress_percent': int(info.progress_percent),
        }

        # Cache for 60 seconds
        cache.set(cache_key, result, timeout=60)
        return result

    # Register custom filters
    @app.template_filter('format_chapter_text')
    def format_chapter_text_filter(text):
        """Jinja filter to format chapter text with proper paragraphs"""
        return format_chapter_text(text)

    @app.template_filter('user_local_date')
    def user_local_date_filter(value, fmt='%d.%m'):
        """Render a naive-UTC SRS timestamp as the viewer's local date.

        These columns store the user's local day start projected to naive UTC,
        so a plain strftime prints the previous calendar day east of UTC.

        Usage: {{ card.buried_until|user_local_date }}
        """
        if not value:
            return ''
        from flask_login import current_user

        from app.utils.time_utils import naive_utc_to_user_local
        if not getattr(current_user, 'is_authenticated', False):
            return value.strftime(fmt)
        local = naive_utc_to_user_local(current_user.id, value)
        return local.strftime(fmt) if local else ''

    @app.template_filter('audio_filename')
    def audio_filename_filter(listening):
        """
        Jinja filter to extract clean audio filename.
        Supports both formats in DB:
        - Clean filename: pronunciation_en_word.mp3
        - Legacy Anki format: [sound:pronunciation_en_word.mp3]

        Usage: {{ word.listening|audio_filename }}
        """
        if not listening:
            return ''
        if listening.startswith('[sound:') and listening.endswith(']'):
            return listening[7:-1]
        return listening

    @app.template_filter('sanitize')
    def sanitize_filter(text):
        """
        Jinja filter to sanitize HTML content for safe rendering.
        Strips dangerous tags/attributes while preserving safe formatting HTML.

        Usage: {{ content|sanitize }} (instead of {{ content|safe }})
        """
        if not text:
            return Markup('')
        from app.curriculum.security import sanitize_html
        return Markup(sanitize_html(str(text)))

    from app.curriculum.grammar_theory import grammar_theory_text
    app.add_template_filter(grammar_theory_text)

    @app.template_filter('course_audio_src')
    def course_audio_src(value):
        from app.api.native_content import media_url

        return media_url(value) if isinstance(value, str) and len(value) <= 4096 else None

    @app.template_filter('unescape')
    def unescape_filter(text):
        """
        Jinja filter to decode HTML entities.
        Converts &#39; to ', &amp; to &, etc.

        Usage: {{ note|unescape }}
        """
        import html
        if not text:
            return ''
        return html.unescape(str(text))
