"""Placement and module transition rules for the published course spine."""

from dataclasses import dataclass
from functools import cached_property

from sqlalchemy import and_, case, func, tuple_

from app.auth.models import User
from app.curriculum.constants import PASSING_SCORE_FINAL_TEST
from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module


def module_position(module):
    return (module.level.order or 0, module.number, module.id)


def spine_position():
    return tuple_(func.coalesce(CEFRLevel.order, 0), Module.number, Module.id)


@dataclass(frozen=True)
class CourseFloor:
    level_order: int
    entry: tuple[int, int, int] | None = None

    def includes(self):
        if self.entry is not None:
            return spine_position() >= self.entry
        return CEFRLevel.order >= self.level_order

    def skips(self, module):
        if self.entry is not None:
            return module_position(module) < self.entry
        return (module.level.order or 0) < self.level_order


def user_course_floor(user_id, db):
    user = db.session.get(User, user_id)
    if isinstance(user, User) and user.placement_pending_level and user.placement_pending_on:
        from app.onboarding.placement_engine import activate_pending
        activate_pending(user)

    if user and user.course_entry_module_id is not None:
        entry = db.session.get(Module, user.course_entry_module_id)
        if entry is not None and entry.is_published:
            return CourseFloor(entry.level.order or 0, module_position(entry))

    code = user.onboarding_level if user else None
    if code not in (None, 'A0'):
        from app.daily_plan.level_utils import _cefr_code_to_order
        return CourseFloor(max(_cefr_code_to_order(code, db), 0))

    # Legacy A0 placement starts at A1 until there is a published Pre-A1 route.
    a0 = (
        db.session.query(CEFRLevel.order).join(Module)
        .filter(CEFRLevel.code == 'A0', Module.is_published).first()
    )
    return CourseFloor(a0[0] if a0 and a0[0] is not None else 0)


class CourseProgression:
    def __init__(self, user_id, db, floor=None):
        self.user_id = user_id
        self.db = db
        self.floor = floor if floor is not None else user_course_floor(user_id, db)

    @cached_property
    def first_unfinished_v2(self):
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

    def blockers(self, module):
        # A course entry grants review access to the modules the learner was placed past.
        if self.floor.entry is not None and self.floor.skips(module):
            return []
        preceding = self.first_unfinished_v2
        if preceding is not None and module_position(preceding) < module_position(module):
            return [
                f'Пройдите не менее 80% уроков модуля «{preceding.title}» '
                'и сдайте его итоговый тест.'
            ]
        return module.check_prerequisites(self.user_id, course_floor=self.floor)[1]

    def allows(self, module):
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
        if previous is None or (
            previous.curriculum_version == 2
        ) or (self.floor.entry is not None and self.floor.skips(previous)):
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
