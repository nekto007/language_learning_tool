# app/daily_plan/level_utils.py

from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)


def _cefr_code_to_order(level_code: Optional[str], db: Any) -> int:
    """Return CEFRLevel.order for the given code, or -1 if not found."""
    from app.curriculum.models import CEFRLevel

    if not level_code:
        return -1
    row = db.session.query(CEFRLevel.order).filter(CEFRLevel.code == level_code).first()
    if row is None:
        logger.debug("CEFRLevel not found for code=%s, returning -1 (expected fallback)", level_code)
        return -1
    return row[0]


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
    onboarding_order: int | None = None
    onboarding_code: str | None = None

    user = db.session.get(User, user_id)
    if user and user.onboarding_level:
        levels = db.session.query(CEFRLevel).filter(CEFRLevel.code == user.onboarding_level)
        if user.onboarding_level == 'A0':
            levels = levels.join(Module).filter(Module.is_published)
        level = levels.first()
        if level is not None:
            onboarding_order, onboarding_code = level.order or 0, level.code

    if progress_code is not None and (
        onboarding_order is None or (progress_order or 0) >= onboarding_order
    ):
        return progress_code
    if onboarding_code is not None:
        return onboarding_code

    return "A1"
