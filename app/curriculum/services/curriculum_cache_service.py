# app/curriculum/services/curriculum_cache_service.py

import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Dict, List, Optional
from uuid import uuid4

from sqlalchemy import func
from sqlalchemy.orm import joinedload

from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.utils.db import db

logger = logging.getLogger(__name__)


class CurriculumCacheService:
    """Service for caching and optimizing curriculum data queries"""

    CACHE_DURATION = 300  # 5 minutes

    @staticmethod
    def get_levels_with_progress(user_id: int) -> List[Dict[str, Any]]:
        """
        Get all levels with progress data using optimized queries.

        This method reduces N+1 queries by:
        1. Using eager loading for relationships
        2. Bulk fetching lesson progress
        3. Aggregating stats in Python (faster than many small queries)

        Args:
            user_id: User ID to get progress for

        Returns:
            List of level data dictionaries
        """
        try:
            from app.auth.models import User
            from app.curriculum.progression import CourseProgression
            from app.curriculum.routes.public import PUBLIC_COURSE_CODES
            from app.curriculum.security import visible_modules

            user = db.session.get(User, user_id)
            admin = bool(user and user.is_admin)
            catalogue = db.session.query(CEFRLevel, Module).join(Module).options(joinedload(Module.lessons))
            rows = (
                visible_modules(catalogue, user).filter(CEFRLevel.code.in_(PUBLIC_COURSE_CODES))
                .order_by(CEFRLevel.order, CEFRLevel.id, Module.number, Module.id).all()
            )
            if not rows:
                return []

            route = None if admin else CourseProgression(user_id, db)
            modules_by_level = {}
            all_lesson_ids = []
            for level, module in rows:
                modules_by_level.setdefault(level, []).append(module)
                all_lesson_ids.extend(lesson.id for lesson in module.lessons)

            # Get all progress entries at once
            progress_map = {}
            if all_lesson_ids:
                progress_entries = db.session.query(LessonProgress).filter(
                    LessonProgress.user_id == user_id,
                    LessonProgress.lesson_id.in_(all_lesson_ids)
                ).all()

                progress_map = {p.lesson_id: p for p in progress_entries}

            # Step 3: Process data in Python (no more DB queries)
            levels_data = []
            total_stats = {'total_lessons': 0, 'completed_lessons': 0}

            for level, modules in modules_by_level.items():
                modules_data = []
                level_lessons = 0
                level_completed = 0

                # Sort modules by number to ensure correct order
                for module in modules:
                    module_total = len(module.lessons)
                    module_completed = sum(
                        1 for lesson in module.lessons
                        if lesson.id in progress_map and progress_map[lesson.id].status == 'completed'
                    )

                    # Another edition is visible only through own history (D40):
                    # lessons without the learner's own progress stay locked.
                    history_only = route is not None and not route.floor.on_route(module)
                    # A retired (unpublished) v1 module opens only finished lessons (3.6).
                    retired = not admin and not module.is_published
                    # Prepare lessons data with status
                    lessons_data = []
                    for lesson in sorted(module.lessons, key=lambda row: (row.number, row.id)):
                        progress = progress_map.get(lesson.id)
                        lesson_status = 'locked'  # default

                        if retired:
                            completed = progress is not None and progress.status == 'completed'
                            lesson_status = 'completed' if completed else 'locked'
                        elif progress:
                            if progress.status == 'completed':
                                lesson_status = 'completed'
                            elif progress.status == 'in_progress':
                                lesson_status = 'in_progress'
                            else:
                                lesson_status = 'available'
                        elif history_only:
                            lesson_status = 'locked'
                        else:
                            # First lesson or next after completed
                            if not lessons_data:  # First lesson
                                lesson_status = 'available'
                            elif lessons_data and lessons_data[-1]['status'] == 'completed':
                                lesson_status = 'available'

                        lessons_data.append({
                            'lesson': lesson,
                            'status': lesson_status,
                            'progress': progress
                        })

                    module_progress_percent = round((module_completed / module_total * 100) if module_total > 0 else 0)
                    is_module_available = admin or (
                        route.allows(module) if history_only or retired else not route.blockers(module))
                    # The preceding module comes from the learner's route, never from a
                    # history card of the other edition or a retired module (same rule as
                    # CourseProgression.allows).
                    previous = next((
                        row for row in reversed(modules_data)
                        if row['module'].is_published and route is not None and route.floor.on_route(row['module'])
                    ), None)
                    if (is_module_available and route and previous is not None and module.number > 1
                            and not (history_only or retired)):
                        prev_module = previous['module']
                        is_module_available = (
                            prev_module.curriculum_version == 2
                            or (route.floor.entry is not None and route.floor.skips(prev_module))
                            or previous['progress_percent'] >= 80
                        )

                    modules_data.append({
                        'module': module,
                        'total_lessons': module_total,
                        'completed_lessons': module_completed,
                        'progress_percent': module_progress_percent,
                        'is_available': is_module_available,
                        'lessons': lessons_data
                    })

                    level_lessons += module_total
                    level_completed += module_completed

                # Find next lesson for this level (sorted by module number, then lesson number)
                next_lesson = None
                for module_data in modules_data:
                    module = module_data['module']
                    if not module_data['is_available'] or (route and route.floor.skips(module)):
                        continue
                    sorted_lessons = sorted(module.lessons, key=lambda row: (row.number, row.id))
                    for lesson in sorted_lessons:
                        progress = progress_map.get(lesson.id)
                        if not progress or progress.status != 'completed':
                            next_lesson = lesson
                            break
                    if next_lesson:
                        break

                level_progress = round((level_completed / level_lessons * 100) if level_lessons > 0 else 0)
                remaining_lessons = level_lessons - level_completed
                estimated_time = remaining_lessons * 15

                level_data = {
                    'level': level,
                    'modules': modules_data,
                    'total_lessons': level_lessons,
                    'completed_lessons': level_completed,
                    'progress_percent': level_progress,
                    'estimated_hours': round(estimated_time / 60, 1),
                    'is_available': True,
                    'next_lesson': next_lesson
                }

                levels_data.append(level_data)
                total_stats['total_lessons'] += level_lessons
                total_stats['completed_lessons'] += level_completed

            return levels_data

        except Exception as e:
            logger.error(f"Error getting levels with progress: {str(e)}")
            return []

    @staticmethod
    def get_recent_activity(user_id: int, limit: int = 5) -> List[Dict[str, Any]]:
        """
        Get recent lesson activity for user using optimized query.

        Args:
            user_id: User ID
            limit: Number of recent activities to fetch

        Returns:
            List of recent activity dictionaries
        """
        try:
            # Single query with all joins
            recent_progress = db.session.query(LessonProgress).join(Lessons).join(Module).options(
                joinedload(LessonProgress.lesson)
                .joinedload(Lessons.module)
                .joinedload(Module.level)
            ).filter(
                LessonProgress.user_id == user_id, Module.is_published,
            ).order_by(
                LessonProgress.last_activity.desc()
            ).limit(limit).all()

            recent_activity = []
            for progress in recent_progress:
                weighted = progress.data.get('web_weighted') if isinstance(progress.data, dict) else None
                score = progress.last_score if isinstance(weighted, dict) and weighted.get('completed') else progress.score
                recent_activity.append({
                    'lesson': progress.lesson,
                    'module': progress.lesson.module,
                    'level': progress.lesson.module.level,
                    'status': progress.status,
                    'score': score,
                    'last_activity': progress.last_activity
                })

            return recent_activity

        except Exception as e:
            logger.error(f"Error getting recent activity: {str(e)}")
            return []

    @staticmethod
    def get_gamification_stats(user_id: int) -> Dict[str, Any]:
        """
        Calculate gamification statistics efficiently.

        Args:
            user_id: User ID

        Returns:
            Dictionary with gamification stats
        """
        try:
            current_date = datetime.now(UTC).date()

            # Get all activity dates in one query
            activity_dates = db.session.query(
                func.date(LessonProgress.last_activity).label('activity_date')
            ).filter(
                LessonProgress.user_id == user_id
            ).distinct().order_by(
                func.date(LessonProgress.last_activity).desc()
            ).all()

            # Calculate streak
            streak = 0
            if activity_dates:
                activity_dates_list = [d[0] for d in activity_dates]

                if activity_dates_list and (
                    activity_dates_list[0] == current_date or
                    activity_dates_list[0] == current_date - timedelta(days=1)
                ):
                    streak = 1
                    check_date = activity_dates_list[0] - timedelta(days=1)

                    for date in activity_dates_list[1:]:
                        if date == check_date:
                            streak += 1
                            check_date -= timedelta(days=1)
                        else:
                            break

            # Get completion stats in one query
            points_data = db.session.query(
                func.count(LessonProgress.id).label('completed_count'),
                func.coalesce(func.avg(LessonProgress.score), 0).label('avg_score')
            ).filter(
                LessonProgress.user_id == user_id,
                LessonProgress.status == 'completed'
            ).first()

            completed_lessons = points_data[0] or 0
            avg_score = points_data[1] or 0

            # Calculate points
            total_points = completed_lessons * 10
            if avg_score >= 90:
                total_points += completed_lessons * 5
            elif avg_score >= 80:
                total_points += completed_lessons * 3

            user_level = 1 + (total_points // 100)

            # Get today's progress
            today_completed = db.session.query(func.count(LessonProgress.id)).filter(
                LessonProgress.user_id == user_id,
                LessonProgress.status == 'completed',
                func.date(LessonProgress.completed_at) == current_date
            ).scalar() or 0

            daily_goal = 3
            daily_progress = min(today_completed, daily_goal)

            return {
                'streak': streak,
                'total_points': total_points,
                'user_level': user_level,
                'daily_progress': daily_progress,
                'daily_goal': daily_goal,
                'completed_lessons': completed_lessons,
                'avg_score': round(avg_score, 1)
            }

        except Exception as e:
            logger.error(f"Error calculating gamification stats: {str(e)}")
            return {
                'streak': 0,
                'total_points': 0,
                'user_level': 1,
                'daily_progress': 0,
                'daily_goal': 3,
                'completed_lessons': 0,
                'avg_score': 0
            }

    @staticmethod
    def get_level_with_modules(level_id: int, user_id: int) -> Optional[Dict[str, Any]]:
        """
        Get level with modules and optimized progress data.

        Args:
            level_id: Level ID
            user_id: User ID

        Returns:
            Level data dictionary or None
        """
        try:
            # Eager load level with modules and lessons
            level = db.session.query(CEFRLevel).options(
                joinedload(CEFRLevel.modules).joinedload(Module.lessons)
            ).filter(CEFRLevel.id == level_id).first()

            if not level:
                return None

            # Get all lesson IDs for this level
            all_lesson_ids = []
            for module in level.modules:
                all_lesson_ids.extend([lesson.id for lesson in module.lessons])

            # Bulk fetch progress
            progress_map = {}
            if all_lesson_ids:
                progress_entries = db.session.query(LessonProgress).filter(
                    LessonProgress.user_id == user_id,
                    LessonProgress.lesson_id.in_(all_lesson_ids)
                ).all()

                progress_map = {p.lesson_id: p for p in progress_entries}

            return {
                'level': level,
                'progress_map': progress_map
            }

        except Exception as e:
            logger.error(f"Error getting level with modules: {str(e)}")
            return None

    @staticmethod
    def stage_course_revision():
        """Invalidate course keys in every worker when the caller commits."""
        from app.admin.site_settings import set_site_setting
        from app.curriculum.cache import COURSE_REVISION_KEY
        from app.utils.request_cache import clear_request_cache

        set_site_setting(COURSE_REVISION_KEY, uuid4().hex)
        clear_request_cache()

    @staticmethod
    def invalidate_course_cache():
        from app.curriculum.cache import cache

        cache.clear()

    @staticmethod
    def invalidate_user_cache(user_id: int) -> None:
        """Invalidate per-user curriculum caches after progress mutation."""
        try:
            from app.curriculum.cache import CurriculumCache
            CurriculumCache.invalidate_user_cache(user_id)
        except Exception as exc:
            logger.warning("Failed to invalidate curriculum cache for user_id=%s: %s", user_id, exc)
