# app/curriculum/service.py
import logging
from datetime import UTC, datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError

from app.curriculum.constants import get_lesson_passing_score
from app.curriculum.models import LessonProgress, Lessons, Module
from app.utils.db import db
from app.utils.db_utils import query_by_ids
from app.utils.normalization import normalize_text  # noqa: F401 — re-export

logger = logging.getLogger(__name__)

from app.curriculum.card_service import (  # noqa: E402, F401
    calculate_card_intervals,
    get_audio_filename,
    get_card_session_for_lesson,
    get_cards_for_lesson,
    process_card_review_for_lesson,
    smart_shuffle_cards,
    sync_lesson_cards_to_words,
)

# Re-exports for backward compatibility
from app.curriculum.grading import (  # noqa: E402, F401
    process_final_test_submission,
    process_grammar_submission,
    process_matching_submission,
    process_quiz_submission,
)


def get_user_level_progress(user_id: int) -> Dict[int, Dict[str, Any]]:
    """
    Получает прогресс пользователя по всем уровням CEFR

    Args:
        user_id (int): ID пользователя

    Returns:
        dict: Словарь с данными о прогрессе пользователя по уровням
    """
    from app.curriculum.models import CEFRLevel

    # Получаем все уровни
    from app.curriculum.progression import learner_route_by_id

    # Only the learner's own edition (D40).
    route = learner_route_by_id(user_id, db)
    levels = CEFRLevel.query.filter(CEFRLevel.modules.any(Module.is_published & route)).all()
    level_ids = [level.id for level in levels]

    # Получаем все модули для этих уровней
    modules = query_by_ids(Module.query.filter(Module.is_published, route), Module.level_id, level_ids)
    module_ids = [module.id for module in modules]

    # Получаем все уроки для этих модулей
    lessons = query_by_ids(Lessons.query, Lessons.module_id, module_ids)
    lesson_ids = [lesson.id for lesson in lessons]

    # Получаем статистику по завершенным урокам
    completed_lessons = LessonProgress.query.filter(
        LessonProgress.user_id == user_id,
        LessonProgress.lesson_id.in_(lesson_ids),
        LessonProgress.status == 'completed'
    ).all()

    # Вычисляем прогресс для каждого уровня
    level_progress = {}

    for level in levels:
        # Получаем все уроки для этого уровня
        level_modules = [module for module in modules if module.level_id == level.id]
        level_module_ids = [module.id for module in level_modules]
        level_lessons = [lesson for lesson in lessons if lesson.module_id in level_module_ids]

        # Общее количество уроков на этом уровне
        total_lessons = len(level_lessons)

        # Количество завершенных уроков
        completed_lesson_ids = [progress.lesson_id for progress in completed_lessons]
        completed_count = sum(1 for lesson in level_lessons if lesson.id in completed_lesson_ids)

        # Вычисляем процент прогресса
        progress_percent = int((completed_count / total_lessons) * 100) if total_lessons > 0 else 0

        # Сохраняем данные о прогрессе
        level_progress[level.id] = {
            'level': level,
            'total_lessons': total_lessons,
            'completed_lessons': completed_count,
            'progress_percent': progress_percent
        }

    return level_progress


def get_user_active_lessons(user_id: int, limit: int = 5) -> List[Dict[str, Any]]:
    """
    Получает список активных уроков пользователя

    Args:
        user_id (int): ID пользователя
        limit (int): Максимальное количество уроков для возврата

    Returns:
        list: Список активных уроков с данными о прогрессе
    """
    # Получаем уроки, которые пользователь начал, но не завершил
    in_progress_lessons = db.session.query(
        Lessons,
        LessonProgress
    ).join(
        LessonProgress,
        Lessons.id == LessonProgress.lesson_id
    ).join(Module, Module.id == Lessons.module_id).filter(
        LessonProgress.user_id == user_id,
        LessonProgress.status == 'in_progress',
        Module.is_published,
    ).order_by(
        LessonProgress.last_activity.desc()
    ).limit(limit).all()

    # Форматируем результаты
    active_lessons = []
    for lesson, progress in in_progress_lessons:
        module = Module.query.get(lesson.module_id)
        level = module.level

        active_lessons.append({
            'lesson': lesson,
            'module': module,
            'level': level,
            'progress': progress,
            'last_activity': progress.last_activity
        })

    return active_lessons


def current_course_lesson(module_id: int, user_id: int) -> Lessons | None:
    """Find the first unfinished lesson the signed-in learner can open."""
    from app.curriculum.security import check_lesson_access, check_module_access

    if not check_module_access(module_id):
        return None
    completed = db.select(LessonProgress.lesson_id).where(
        LessonProgress.user_id == user_id, LessonProgress.status == 'completed',
    )
    unfinished = (Lessons.query.filter(Lessons.module_id == module_id, Lessons.id.notin_(completed))
                  .order_by(Lessons.number, Lessons.id))
    return next((candidate for candidate in unfinished if check_lesson_access(candidate.id)), None)


def get_next_lesson(current_lesson_id: int) -> Optional[Lessons]:
    """
    Находит следующий урок после текущего в рамках модуля

    Args:
        current_lesson_id (int): ID текущего урока

    Returns:
        Lessons: Объект следующего урока или None, если текущий урок последний
    """
    from flask_login import current_user
    from app.curriculum.security import lesson_is_visible

    current_lesson = Lessons.query.get(current_lesson_id)
    if not lesson_is_visible(current_lesson, current_user):
        return None

    following = Lessons.query.filter(
        Lessons.module_id == current_lesson.module_id,
        Lessons.follows(current_lesson),
    ).order_by(Lessons.number, Lessons.id).first()
    # The same visibility as opening it: in history of another edition or a
    # retired v1 module the next lesson may stay closed (D40). Then there is
    # no next-lesson action at all, rather than one that skips ahead or 404s.
    return following if following is not None and lesson_is_visible(following, current_user) else None


def complete_lesson(user_id: int, lesson_id: int, score: float = 100.0) -> Optional[LessonProgress]:
    """
    Отмечает урок как завершенный для пользователя

    Args:
        user_id (int): ID пользователя
        lesson_id (int): ID урока
        score (float): Оценка за урок (0-100)

    Returns:
        LessonProgress: Объект прогресса урока или None при ошибке
    """
    from app.curriculum.services.progress_service import _lock_lesson_progress_writer, _require_versioned_objective_write

    try:
        lesson = _lock_lesson_progress_writer(user_id, lesson_id)
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception('Lesson completion account lock failed user=%s lesson=%s', user_id, lesson_id)
        return None
    if lesson is None:
        return None
    progress = LessonProgress.query.filter_by(
        user_id=user_id,
        lesson_id=lesson_id
    ).populate_existing().first()

    from app.daily_plan.quiz_corrections import is_pending_correction

    if getattr(lesson, 'type', None) != 'final_test' and is_pending_correction(progress):
        raise ValueError('correction_required')
    _require_versioned_objective_write(lesson, progress)
    passing_score = get_lesson_passing_score(lesson)

    # Track if this is an existing progress (for legacy attempt detection)
    existing_progress = progress is not None
    previous_score = progress.score if existing_progress else 0

    if not progress:
        progress = LessonProgress(
            user_id=user_id,
            lesson_id=lesson_id,
            status='in_progress',
            started_at=datetime.now(UTC),
            last_activity=datetime.now(UTC)
        )
        db.session.add(progress)

    progress.status = 'completed'
    progress.completed_at = datetime.now(UTC)
    progress.record_score(score)
    progress.last_activity = datetime.now(UTC)

    try:
        # First commit to get progress.id
        db.session.commit()

        # Now create LessonAttempt record with valid progress_id
        from app.curriculum.models import LessonAttempt

        # Check if this is a legacy progress without attempts
        # If so, create a retroactive attempt for the previous completion
        # Only for existing progress that was already completed with a score
        if existing_progress and len(progress.attempts) == 0 and previous_score > 0:
            # Create retroactive attempt for the existing score
            legacy_attempt = LessonAttempt(
                user_id=user_id,
                lesson_id=lesson_id,
                lesson_progress_id=progress.id,
                attempt_number=1,
                started_at=progress.started_at,
                completed_at=progress.completed_at or progress.last_activity,
                score=progress.score,
                passed=(progress.score >= passing_score)
            )
            db.session.add(legacy_attempt)
            db.session.commit()
            db.session.refresh(progress)

        # Create new attempt
        attempt_number = len(progress.attempts) + 1
        attempt = LessonAttempt(
            user_id=user_id,
            lesson_id=lesson_id,
            lesson_progress_id=progress.id,
            attempt_number=attempt_number,
            started_at=progress.started_at,
            completed_at=progress.completed_at,
            score=score,
            passed=(score >= passing_score)
        )
        db.session.add(attempt)
        db.session.commit()

        # Refresh to load relationships
        db.session.refresh(progress)

        # Award XP for completing lesson, idempotent per user+lesson+day.
        # Use the user's local date so the dedup key aligns with
        # card_lessons.complete_srs_session (which awards through
        # maybe_award_curriculum_xp → get_user_local_date). A UTC-naive
        # fallback would let a cross-midnight completion double-credit.
        try:
            from app.curriculum.xp import award_curriculum_lesson_xp_idempotent
            from app.utils.time_utils import get_user_local_date
            award_curriculum_lesson_xp_idempotent(
                user_id, lesson_id, get_user_local_date(user_id, db), db_session=db,
            )
            db.session.commit()
        except Exception:
            logger.warning("Curriculum lesson XP award failed for user=%s lesson=%s", user_id, lesson_id, exc_info=True)
            db.session.rollback()

        # Module / level milestone emission (off-band notifications).
        # Failures are swallowed by check_curriculum_milestones itself.
        try:
            from app.daily_plan.milestones import check_curriculum_milestones
            check_curriculum_milestones(user_id, lesson_id, db)
            db.session.commit()
        except Exception:
            db.session.rollback()

        # Lesson-count achievements — best-effort, must not block completion.
        try:
            from app.achievements.services import AchievementService, StatisticsService
            _stats = StatisticsService.get_or_create_statistics(user_id)
            AchievementService.check_lesson_achievements(user_id, _stats)
        except Exception:
            logger.warning("Lesson achievement check failed for user=%s lesson=%s", user_id, lesson_id, exc_info=True)
            try:
                db.session.rollback()
            except Exception:
                pass

        return progress
    except SQLAlchemyError as e:
        logger.exception("Lesson completion recording failed for user=%s lesson=%s: %s", user_id, lesson_id, e)
        db.session.rollback()
        return None


def get_lesson_statistics() -> Dict[str, Any]:
    """
    Получает статистику по всем урокам

    Returns:
        dict: Статистические данные по урокам
    """
    # Получаем общее количество уроков
    total_lessons = Lessons.query.count()

    # Получаем количество уроков по типам
    lesson_types = db.session.query(
        Lessons.type,
        func.count(Lessons.id)
    ).group_by(Lessons.type).all()

    # Получаем количество завершенных уроков
    completed_lessons = db.session.query(
        func.count(LessonProgress.id)
    ).filter(
        LessonProgress.status == 'completed'
    ).scalar()

    # Получаем средний балл по всем завершенным урокам
    avg_score = db.session.query(
        func.avg(LessonProgress.score)
    ).filter(
        LessonProgress.status == 'completed'
    ).scalar()

    # Получаем количество уроков по модулям
    lessons_by_module = db.session.query(
        Lessons.module_id,
        func.count(Lessons.id)
    ).group_by(Lessons.module_id).all()

    return {
        'total_lessons': total_lessons,
        'by_type': dict(lesson_types),  # Consistent naming
        'by_module': dict(lessons_by_module),  # Add missing field
        'lesson_types': dict(lesson_types),  # Keep for backward compatibility
        'completed_lessons': completed_lessons or 0,
        'avg_score': float(avg_score) if avg_score else 0
    }


def calculate_user_curriculum_progress(user_id: int) -> Dict[str, Any]:
    """
    Рассчитывает общий прогресс пользователя по учебному плану

    Args:
        user_id (int): ID пользователя

    Returns:
        dict: Данные о прогрессе пользователя
    """
    # Получаем общее количество уроков
    total_lessons = Lessons.query.count()

    # Получаем количество завершенных уроков пользователя
    completed_lessons = LessonProgress.query.filter(
        LessonProgress.user_id == user_id,
        LessonProgress.status == 'completed'
    ).count()

    # Вычисляем процент прогресса
    progress_percent = (completed_lessons / total_lessons) * 100 if total_lessons > 0 else 0

    # Получаем средний балл пользователя
    avg_score = db.session.query(
        func.avg(LessonProgress.score)
    ).filter(
        LessonProgress.user_id == user_id,
        LessonProgress.status == 'completed'
    ).scalar()

    # Получаем последний завершенный урок
    last_completed = LessonProgress.query.filter(
        LessonProgress.user_id == user_id,
        LessonProgress.status == 'completed'
    ).order_by(
        LessonProgress.completed_at.desc()
    ).first()

    if last_completed:
        last_lesson = Lessons.query.get(last_completed.lesson_id)
        last_module = Module.query.get(last_lesson.module_id)
        last_level = last_module.level
    else:
        last_lesson = None
        last_module = None
        last_level = None

    return {
        'user_id': user_id,
        'total_lessons': total_lessons,
        'completed_lessons': completed_lessons,
        'progress_percent': progress_percent,
        'avg_score': float(avg_score) if avg_score else 0,
        'last_completed_lesson': last_lesson,
        'last_completed_module': last_module,
        'last_completed_level': last_level,
        'last_completed_at': last_completed.completed_at if last_completed else None
    }
