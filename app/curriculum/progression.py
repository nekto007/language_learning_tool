"""Placement and module transition rules for the published course spine."""

from dataclasses import dataclass
from functools import cached_property
from typing import Any

from sqlalchemy import and_, case, func, or_, true, tuple_

from app.auth.models import User
from app.curriculum.constants import PASSING_SCORE_FINAL_TEST
from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.curriculum.transfer_models import CourseTransferBatch, CourseTransferExemption
from app.utils.request_cache import request_memoize


def module_position(module: Module) -> tuple[int, int, int]:
    return (module.level.order or 0, module.number, module.id)


def spine_position():
    return tuple_(func.coalesce(CEFRLevel.order, 0), Module.number, Module.id)


@dataclass(frozen=True)
class CourseFloor:
    level_order: int
    entry: tuple[int, int, int] | None = None
    v2_level_order: int | None = None
    v2_exempt_levels: frozenset[int] = frozenset()

    def includes(self, *, respect_onboarding=True):
        order = func.coalesce(CEFRLevel.order, 0)
        if self.entry is not None:
            floor = spine_position() >= self.entry
        else:
            floor = order >= self.level_order if respect_onboarding else true()
        if self.v2_level_order is not None:
            floor &= or_(Module.curriculum_version == 1, order >= self.v2_level_order)
        if self.v2_exempt_levels:
            floor &= or_(Module.curriculum_version == 1, Module.level_id.notin_(self.v2_exempt_levels))
        return floor

    def skips(self, module: Module) -> bool:
        if module.curriculum_version == 2 and module.level_id in self.v2_exempt_levels:
            return True
        if self.entry is not None:
            return module_position(module) < self.entry
        order = module.level.order or 0
        return order < self.level_order or (
            self.v2_level_order is not None and module.curriculum_version == 2 and order < self.v2_level_order
        )


def published_course_entry(user: User | None, db: Any) -> Module | None:
    if user is None or user.course_entry_module_id is None or user.course_entry_is_pin:
        return None
    module = db.session.get(Module, user.course_entry_module_id)
    return module if module is not None and module.is_published else None


def course_pin(user: User | None, db: Any) -> Module | None:
    if user is not None and user.course_entry_is_pin and user.course_entry_module_id is not None:
        # A pin keeps its level even after the referenced legacy module is archived.
        return db.session.get(Module, user.course_entry_module_id)
    return None


def onboarding_course_level(user: User | None, db: Any) -> tuple[str, int | None]:
    from app.daily_plan.level_utils import _cefr_code_to_order

    code = (user.onboarding_level if user else None) or 'A0'
    pin = course_pin(user, db)
    order = _cefr_code_to_order(code, db)
    if code == 'A0' and order is not None and pin is not None and order < (pin.level.order or 0):
        order = None
    return code, order


@request_memoize(lambda user_id, db: user_id)
def _exempt_levels(user_id: int, db: Any) -> frozenset[int]:
    return frozenset(
        level_id for (level_id,) in db.session.query(CourseTransferBatch.level_id)
        .join(CourseTransferExemption, CourseTransferBatch.id == CourseTransferExemption.batch_id)
        .filter(
            CourseTransferExemption.user_id == user_id,
            CourseTransferBatch.rolled_back_at.is_(None),
            CourseTransferBatch.level_id.is_not(None),
        )
    )


def user_course_floor(user_id: int, db: Any) -> CourseFloor:
    user = db.session.get(User, user_id)
    if isinstance(user, User) and user.placement_pending_level and user.placement_pending_on:
        from app.onboarding.placement_engine import activate_pending
        activate_pending(user)

    exempt = _exempt_levels(user_id, db) if user is not None else frozenset()
    entry = published_course_entry(user, db)
    if entry is not None:
        return CourseFloor(entry.level.order or 0, module_position(entry), v2_exempt_levels=exempt)

    _, order = onboarding_course_level(user, db)
    pin = course_pin(user, db)
    return CourseFloor(order or 0, v2_level_order=(pin.level.order or 0) if pin is not None else None,
                       v2_exempt_levels=exempt)


class CourseProgression:
    def __init__(self, user_id: int, db: Any):
        self.user_id = user_id
        self.db = db
        self.floor = user_course_floor(user_id, db)

    @cached_property
    def first_unfinished_v2(self) -> Module | None:
        progress = and_(
            LessonProgress.lesson_id == Lessons.id,
            LessonProgress.user_id == self.user_id,
            LessonProgress.status == 'completed',
        )
        score = func.coalesce(func.nullif(LessonProgress.best_score, 0), LessonProgress.score, 0)
        passed_final = and_(Lessons.type == 'final_test', score >= PASSING_SCORE_FINAL_TEST)
        return (
            self.db.session.query(Module)
            .join(CEFRLevel)
            .outerjoin(Lessons, Lessons.module_id == Module.id)
            .outerjoin(LessonProgress, progress)
            .filter(Module.is_published, Module.curriculum_version == 2, self.floor.includes())
            .group_by(Module.id, CEFRLevel.order)
            .having(
                (func.count(LessonProgress.id) * 5 < func.count(Lessons.id) * 4)
                | (func.max(case((passed_final, 1), else_=0)) == 0)
            )
            .order_by(CEFRLevel.order, Module.number, Module.id)
            .first()
        )

    def blockers(self, module: Module) -> list[str]:
        return [reason for _, reason in self.prerequisite_blockers(module)]

    def prerequisite_blockers(self, module: Module) -> list[tuple[Module, str]]:
        # A course entry grants review access to the modules the learner was placed past.
        if self.floor.entry is not None and self.floor.skips(module):
            return []
        preceding = self.first_unfinished_v2
        if preceding is not None and module_position(preceding) < module_position(module):
            return [(
                preceding,
                f'Пройдите не менее 80% уроков модуля «{preceding.title}» '
                'и сдайте его итоговый тест.',
            )]
        return module.prerequisite_blockers(self.user_id, course_floor=self.floor)

    def allows(self, module: Module | None) -> bool:
        if module is None or not module.is_published or self.blockers(module):
            return False
        if self.floor.entry is not None and self.floor.skips(module):
            return True

        previous = (
            self.db.session.query(Module)
            .filter(Module.is_published, Module.level_id == module.level_id, Module.number < module.number)
            .order_by(Module.number.desc())
            .first()
        )
        if previous is None or previous.curriculum_version == 2:
            return True
        if self.floor.entry is not None and self.floor.skips(previous):
            return True

        existing_progress = (
            self.db.session.query(LessonProgress.id).join(Lessons)
            .filter(LessonProgress.user_id == self.user_id, Lessons.module_id == module.id)
            .first()
        )
        if existing_progress is not None:
            return True

        total, completed = (
            self.db.session.query(func.count(Lessons.id), func.count(LessonProgress.id))
            .select_from(Lessons)
            .outerjoin(LessonProgress, and_(
                LessonProgress.lesson_id == Lessons.id,
                LessonProgress.user_id == self.user_id,
                LessonProgress.status == 'completed',
            ))
            .filter(Lessons.module_id == previous.id)
            .one()
        )
        return total > 0 and completed * 5 >= total * 4
