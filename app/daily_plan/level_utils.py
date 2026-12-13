# app/daily_plan/level_utils.py

from __future__ import annotations

from typing import Any, Optional


def _cefr_code_to_order(level_code: Optional[str], db: Any) -> int | None:
    """Return a known level's order, including negative values for Pre-A1."""
    from app.curriculum.models import CEFRLevel, Module

    if not level_code:
        return None
    levels = db.session.query(CEFRLevel.order).filter(CEFRLevel.code == level_code)
    if level_code == 'A0':
        # The legacy A0 choice still starts at A1 until Pre-A1 is published.
        levels = levels.join(Module).filter(Module.is_published)
    row = levels.first()
    return row[0] if row is not None else None


def get_user_current_cefr_level(user_id: int, db: Any) -> str:
    """
    Derive the effective CEFR level for a user.

    Compares:
    - Highest CEFRLevel reached via completed lesson progress
    - User.onboarding_level (set during onboarding survey)

    Returns the code of whichever level has the higher CEFRLevel.order.
    Falls back to 'A1' when both are absent or unresolvable.
    """
    from app.auth.models import User
    from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
    from app.curriculum.progression import published_course_entry

    # --- progress-based level ---
    progress_order: int | None = None
    progress_code: str | None = None

    row = (
        db.session.query(CEFRLevel.order, CEFRLevel.code)
        .join(Module, Module.level_id == CEFRLevel.id)
        .join(Lessons, Lessons.module_id == Module.id)
        .join(LessonProgress, LessonProgress.lesson_id == Lessons.id)
        .filter(
            Module.is_published,
            LessonProgress.user_id == user_id,
            LessonProgress.status == "completed",
        )
        .order_by(CEFRLevel.order.desc())
        .first()
    )
    if row is not None:
        progress_order, progress_code = row[0], row[1]

    # --- onboarding-based level ---
    user = db.session.get(User, user_id)
    entry = published_course_entry(user, db)
    if entry is not None:
        onboarding_code, onboarding_order = entry.level.code, entry.level.order or 0
    else:
        onboarding_code = (user.onboarding_level if user else None) or 'A0'
        onboarding_order = _cefr_code_to_order(onboarding_code, db)

    if progress_code is not None and (
        onboarding_order is None or (progress_order or 0) >= onboarding_order
    ):
        return progress_code
    if onboarding_order is not None:
        return onboarding_code
    return "A1"
