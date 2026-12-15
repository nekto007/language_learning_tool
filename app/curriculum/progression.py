"""Placement and module transition rules for the published course spine."""

from dataclasses import dataclass, replace
from functools import cached_property
from typing import Any

from sqlalchemy import and_, case, func, or_, true, tuple_

from app.auth.models import User
from app.curriculum.constants import PASSING_SCORE_FINAL_TEST
from app.curriculum.learner_version import LEARNER_V1, LEARNER_V2
from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.curriculum.transfer_models import CourseTransferBatch, CourseTransferExemption
from app.utils.request_cache import request_memoize


def module_position(module: Module) -> tuple[int, int, int]:
    return (module.level.order or 0, module.number, module.id)


def spine_position():
    return tuple_(func.coalesce(CEFRLevel.order, 0), Module.number, Module.id)


@request_memoize(lambda db: None)
def legacy_level_ids(db: Any) -> frozenset[int]:
    """Levels where the v1 course has content: a v1 module with lessons, published or archived."""
    return frozenset(
        level_id for (level_id,) in db.session.query(Module.level_id)
        .filter(Module.curriculum_version == 1, Module.lessons.any()).distinct()
    )


def learner_version_of(user: Any) -> int:
    """Return the edition a learner follows; anyone not marked v1 is a v2 learner."""
    version = getattr(user, 'curriculum_version', None)
    if version not in (LEARNER_V1, LEARNER_V2) and isinstance(getattr(user, 'id', None), int):
        # Proxies and stand-ins that carry only an id resolve the stored edition.
        from app.utils.db import db
        version = db.session.query(User.curriculum_version).filter_by(id=user.id).scalar()
    return LEARNER_V1 if version == LEARNER_V1 else LEARNER_V2


def route_clause(version: int, legacy_levels: frozenset[int]):
    """SQL filter for the modules of one learner edition (D40/D41).

    A v2 learner sees only v2 modules. A v1 learner sees v1 and the v2
    levels where v1 has no modules at all (A0 below their floor, C2 after C1).
    """
    if version == LEARNER_V2:
        return Module.curriculum_version == 2
    if not legacy_levels:
        return true()
    return or_(Module.curriculum_version == 1, Module.level_id.notin_(legacy_levels))


def module_on_route(module: Module, version: int, legacy_levels: frozenset[int]) -> bool:
    if version == LEARNER_V2:
        return module.curriculum_version == 2
    return module.curriculum_version == 1 or module.level_id not in legacy_levels


def learner_route(user: Any, db: Any):
    """SQL filter for the modules on a learner's edition, without the placement floor."""
    return route_clause(learner_version_of(user), legacy_level_ids(db))


def module_on_learner_route(module: Module | None, user: Any, db: Any) -> bool:
    if module is None:
        return False
    version = learner_version_of(user)
    if version == LEARNER_V2 or module.curriculum_version == 1:
        # No catalogue lookup needed: hot path of every lesson visibility check.
        return module.curriculum_version == version
    return module.level_id not in legacy_level_ids(db)


@dataclass(frozen=True)
class CourseFloor:
    level_order: int
    entry: tuple[int, int, int] | None = None
    v2_level_order: int | None = None
    v2_exempt_levels: frozenset[int] = frozenset()
    # Defaults keep a hand-built floor edition-neutral; user_course_floor fills them.
    learner_version: int = LEARNER_V1
    legacy_levels: frozenset[int] = frozenset()
    # The first level of the route without published modules («скоро»). The
    # spine stops there instead of jumping over a level that is not ready.
    ceiling: tuple[int, int] | None = None

    def route(self):
        return route_clause(self.learner_version, self.legacy_levels)

    def on_route(self, module: Module) -> bool:
        return module_on_route(module, self.learner_version, self.legacy_levels)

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
        floor &= self.route()
        if self.ceiling is not None:
            floor &= tuple_(order, CEFRLevel.id) < self.ceiling
        return floor

    def below_floor(self, module: Module) -> bool:
        """The learner was placed or moved past this module."""
        if module.curriculum_version == 2 and module.level_id in self.v2_exempt_levels:
            return True
        if self.entry is not None:
            return module_position(module) < self.entry
        order = module.level.order or 0
        return order < self.level_order or (
            self.v2_level_order is not None and module.curriculum_version == 2 and order < self.v2_level_order
        )

    def skips(self, module: Module) -> bool:
        """The module is not part of the learner's route: off their edition or below the floor."""
        return not self.on_route(module) or self.below_floor(module)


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
    edition = {'learner_version': learner_version_of(user), 'legacy_levels': legacy_level_ids(db)}
    entry = published_course_entry(user, db)
    if entry is not None:
        floor = CourseFloor(entry.level.order or 0, module_position(entry), v2_exempt_levels=exempt, **edition)
    else:
        _, order = onboarding_course_level(user, db)
        pin = course_pin(user, db)
        floor = CourseFloor(order or 0, v2_level_order=(pin.level.order or 0) if pin is not None else None,
                            v2_exempt_levels=exempt, **edition)
    level = _coming_soon_level(user_id, floor, db)
    return replace(floor, ceiling=(level.order or 0, level.id)) if level is not None else floor


@request_memoize(lambda user_id, floor, db: (user_id, floor))
def _coming_soon_level(user_id: int, floor: CourseFloor, db: Any) -> CEFRLevel | None:
    """First course level at or above the floor where the learner's route has nothing published.

    A level belongs to the course once any edition has modules there: for a
    v2 learner that is A1–C1 until v2 is published, for a v1 learner it is
    C2 once v2 C2 is imported. Empty placeholder levels do not count.
    """
    order = func.coalesce(CEFRLevel.order, 0)
    published = dict(
        db.session.query(Module.level_id, func.count(Module.id)).join(CEFRLevel)
        .filter(Module.is_published, floor.includes()).group_by(Module.level_id)
    )
    levels = (
        db.session.query(CEFRLevel).filter(order >= floor.level_order, CEFRLevel.modules.any())
        .order_by(order, CEFRLevel.id)
    )
    return next((level for level in levels
                 if level.id not in floor.v2_exempt_levels and not published.get(level.id)), None)


def coming_soon_level(user_id: int, db: Any) -> CEFRLevel | None:
    """The level the learner waits for when the route reaches an unpublished level («скоро»)."""
    floor = user_course_floor(user_id, db)
    if floor.ceiling is None:
        return None
    return _coming_soon_level(user_id, replace(floor, ceiling=None), db)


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
        if self.floor.entry is not None and self.floor.on_route(module) and self.floor.below_floor(module):
            return []
        preceding = self.first_unfinished_v2
        if preceding is not None and module_position(preceding) < module_position(module):
            return [(
                preceding,
                f'Пройдите не менее 80% уроков модуля «{preceding.title}» '
                'и сдайте его итоговый тест.',
            )]
        return module.prerequisite_blockers(self.user_id, course_floor=self.floor)

    def has_history(self, module: Module) -> bool:
        return self.db.session.query(LessonProgress.id).join(Lessons).filter(
            LessonProgress.user_id == self.user_id, Lessons.module_id == module.id,
        ).first() is not None

    def allows(self, module: Module | None) -> bool:
        if module is None or not module.is_published:
            return False
        if not self.floor.on_route(module):
            # Another edition: only the learner's own history stays open for review.
            return self.has_history(module)
        if self.blockers(module):
            return False
        if self.floor.entry is not None and self.floor.below_floor(module):
            return True

        previous = (
            self.db.session.query(Module)
            .filter(Module.is_published, self.floor.route(),
                    Module.level_id == module.level_id, Module.number < module.number)
            .order_by(Module.number.desc())
            .first()
        )
        if previous is None or previous.curriculum_version == 2:
            return True
        if self.floor.entry is not None and self.floor.skips(previous):
            return True

        if self.has_history(module):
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


def learner_route_by_id(user_id: int, db: Any = None):
    """:func:`learner_route` as one SQL expression for callers that hold only a user id.

    Reads the edition inside the statement, so it costs no extra round trip.
    """
    from sqlalchemy import and_, exists, select
    from sqlalchemy.orm import aliased

    edition = func.coalesce(
        select(User.curriculum_version).where(User.id == user_id).scalar_subquery(), LEARNER_V2,
    )
    legacy = aliased(Module)
    legacy_level = exists().where(
        legacy.level_id == Module.level_id, legacy.curriculum_version == 1,
        exists().where(Lessons.module_id == legacy.id),
    )
    return or_(
        and_(edition == LEARNER_V2, Module.curriculum_version == 2),
        and_(edition == LEARNER_V1, or_(Module.curriculum_version == 1, ~legacy_level)),
    )
