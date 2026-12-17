"""Placement and module transition rules for the published course spine."""

from dataclasses import dataclass, replace
from datetime import datetime
from functools import cached_property
from typing import Any

from sqlalchemy import and_, case, func, or_, true, tuple_

from app.auth.models import User
from app.curriculum.constants import PASSING_SCORE_FINAL_TEST
from app.curriculum.learner_version import LEARNER_V1, LEARNER_V2
from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.curriculum.transfer_models import CourseTransferBatch, CourseTransferExemption
from app.utils.request_cache import clear_request_cache, request_memoize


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
    """Return the edition a learner follows; anyone not marked v1 is a v2 learner.

    Self-healing for rolling deploys (D41): the previous release's ORM default
    still writes 1 for accounts created while it serves requests. A stored 1
    counts only for an account created before the v2 launch, or one an admin
    assigned by hand.
    """
    version = getattr(user, 'curriculum_version', None)
    created_at = getattr(user, 'created_at', None)
    reason = getattr(user, 'curriculum_assignment_reason', None)
    if version not in (LEARNER_V1, LEARNER_V2) and isinstance(getattr(user, 'id', None), int):
        # Proxies and stand-ins that carry only an id resolve the stored edition.
        from app.utils.db import db
        row = db.session.query(
            User.curriculum_version, User.created_at, User.curriculum_assignment_reason,
        ).filter_by(id=user.id).first()
        version, created_at, reason = row if row is not None else (None, None, None)
    if version != LEARNER_V1:
        return LEARNER_V2
    if reason == User.CURRICULUM_ASSIGNMENT_REASON_ADMIN or not isinstance(created_at, datetime):
        return LEARNER_V1
    from app.curriculum.learner_version import naive_utc
    from app.utils.db import db

    return LEARNER_V1 if naive_utc(created_at) < _launch_cutoff(db) else LEARNER_V2


@request_memoize(lambda db: None)
def _launch_cutoff(db: Any) -> datetime:
    from app.curriculum.learner_version import v2_launch_cutoff
    return v2_launch_cutoff(db.session)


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
    # Where the route stops for «скоро»: (level order, level id, module number).
    # Number None — the whole level has nothing published on the route; a
    # number — the level is published only up to that v2 draft. The spine
    # stops there instead of jumping over content that is not ready.
    ceiling: tuple[int, int, int | None] | None = None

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
            level_order, level_id, number = self.ceiling
            before = tuple_(order, CEFRLevel.id) < (level_order, level_id)
            if number is not None:
                before |= (Module.level_id == level_id) & (Module.number < number)
            floor &= before
        return floor

    def v2_start_order(self) -> int:
        """Lowest level order where v2 modules pass the floor (onboarding level or a v2 pin)."""
        if self.v2_level_order is None:
            return self.level_order
        return max(self.level_order, self.v2_level_order)

    def level_in_scope(self, level: CEFRLevel) -> bool:
        """Whether includes() can let any route module of this level through.

        Below a pin only v1 modules pass, so a level whose route has only v2
        modules there (every level for a v2 learner) is out of scope, as are
        transfer-exempt levels. The «скоро» scan must use the same floor.
        """
        order = level.order or 0
        if order < self.level_order or level.id in self.v2_exempt_levels:
            return False
        only_v2 = self.learner_version == LEARNER_V2 or level.id not in self.legacy_levels
        return not (only_v2 and order < self.v2_start_order())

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


def onboarding_course_level(user: User | None, db: Any, *, level_order=None) -> tuple[str, int | None]:
    from app.daily_plan.level_utils import _cefr_code_to_order

    code = (user.onboarding_level if user else None) or 'A0'
    pin = course_pin(user, db)
    order = (level_order or _cefr_code_to_order)(code, db)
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
    if isinstance(user, User) and user.curriculum_version == LEARNER_V1:
        # D42: a v1 learner returning after a long break restarts on v2 of their level.
        from app.curriculum.learner_version import switch_on_return
        switch_on_return(user, db)

    exempt = _exempt_levels(user_id, db) if user is not None else frozenset()
    floor = _placement_floor(user, db, exempt)
    return replace(floor, ceiling=_coming_soon(user_id, floor, db))


def _placement_floor(user: User | None, db: Any, exempt: frozenset[int], *, level_order=None) -> CourseFloor:
    """The floor from the learner's entry, pin and onboarding level, without the «скоро» ceiling."""
    edition = {'learner_version': learner_version_of(user), 'legacy_levels': legacy_level_ids(db)}
    entry = published_course_entry(user, db)
    if entry is not None:
        return CourseFloor(entry.level.order or 0, module_position(entry), v2_exempt_levels=exempt, **edition)
    _, order = onboarding_course_level(user, db, level_order=level_order)
    pin = course_pin(user, db)
    return CourseFloor(order or 0, v2_level_order=(pin.level.order or 0) if pin is not None else None,
                       v2_exempt_levels=exempt, **edition)


def has_pending_placement(user: User) -> bool:
    """A chosen level waits for activation (``activate_pending`` decides whether it is due).

    :func:`placement_floors` simulates it for read-only pages; a POST that
    retires v1 persists it first (``apply_before_v1_change``). Both use this test.
    """
    return bool(user.placement_pending_level and user.placement_pending_on)


def placement_floors(users: list[User], db: Any) -> dict[int, CourseFloor]:
    """The placement floor of many learners for read-only admin pages, in a fixed number of queries.

    Same floor as :func:`user_course_floor` without the «скоро» ceiling and
    without its writes: the D42 return switch is not applied (callers that
    care read :func:`app.curriculum.learner_version.inactive_switches`), and a
    due placement is applied only inside a savepoint that is rolled back.
    """
    from sqlalchemy.orm import joinedload

    from app.daily_plan.level_utils import _cefr_code_to_order

    if not users:
        return {}
    user_ids = [user.id for user in users]
    exempt: dict[int, set[int]] = {}
    for user_id, level_id in (
        db.session.query(CourseTransferExemption.user_id, CourseTransferBatch.level_id)
        .join(CourseTransferBatch, CourseTransferBatch.id == CourseTransferExemption.batch_id)
        .filter(CourseTransferExemption.user_id.in_(user_ids), CourseTransferBatch.rolled_back_at.is_(None),
                CourseTransferBatch.level_id.is_not(None))
    ):
        exempt.setdefault(user_id, set()).add(level_id)
    # Entry and pin modules land in the identity map: published_course_entry/course_pin read them from there.
    entry_ids = {user.course_entry_module_id for user in users if user.course_entry_module_id is not None}
    entries = (Module.query.options(joinedload(Module.level)).filter(Module.id.in_(entry_ids)).all()
               if entry_ids else [])
    orders: dict[str, int | None] = {}

    def level_order(code, db):
        if code not in orders:
            orders[code] = _cefr_code_to_order(code, db)
        return orders[code]

    floors = {}
    for user in users:
        levels = frozenset(exempt.get(user.id, ()))
        if has_pending_placement(user):
            from app.onboarding.placement_engine import activate_pending

            savepoint = db.session.begin_nested()
            try:
                activate_pending(user)  # may drop an exemption: read them again, as user_course_floor does
                clear_request_cache()
                floors[user.id] = _placement_floor(user, db, _exempt_levels(user.id, db))
            finally:
                savepoint.rollback()
                clear_request_cache()
        else:
            floors[user.id] = _placement_floor(user, db, levels, level_order=level_order)
    del entries
    return floors


def _level_key(level: CEFRLevel) -> tuple[int, int]:
    return level.order or 0, level.id


@request_memoize(lambda user_id, floor, db: (user_id, floor))
def _coming_soon(user_id: int, floor: CourseFloor, db: Any) -> tuple[int, int, int | None] | None:
    """Where the learner's route reaches content that is not published yet («скоро»).

    1. A course level at or above the floor where the route has nothing
       published. A level belongs to the course once any edition has modules
       there: for a v2 learner that is A1–C1 until v2 is published, for a v1
       learner C2 once v2 C2 is imported. Empty placeholders do not count, and
       neither does a v1 level whose v1 was retired: retirement is allowed
       only after every v1 learner finished it, so for v1 it is passed.
    2. A v2 draft after the last published module of a partly published level,
       unless the learner already studied past it.
    """
    order = func.coalesce(CEFRLevel.order, 0)
    published = dict(
        db.session.query(Module.level_id, func.count(Module.id)).join(CEFRLevel)
        .filter(Module.is_published, floor.includes()).group_by(Module.level_id)
    )
    candidates = []
    for level in (db.session.query(CEFRLevel).filter(order >= floor.level_order, CEFRLevel.modules.any())
                  .order_by(order, CEFRLevel.id)):
        if not floor.level_in_scope(level) or published.get(level.id):
            continue
        if floor.learner_version == LEARNER_V1 and level.id in floor.legacy_levels:
            continue
        candidates.append((*_level_key(level), None))
        break

    drafts = (
        db.session.query(Module, CEFRLevel).join(CEFRLevel)
        .filter(~Module.is_published, Module.curriculum_version == 2, floor.route(),
                order >= floor.v2_start_order(),
                Module.level_id.in_(list(published) or [-1]))
        .order_by(order, CEFRLevel.id, Module.number)
    )
    studied = (
        db.session.query(order, CEFRLevel.id, Module.number).select_from(LessonProgress)
        .join(Lessons, Lessons.id == LessonProgress.lesson_id).join(Module).join(CEFRLevel)
        .filter(LessonProgress.user_id == user_id, LessonProgress.status == 'completed', floor.route())
        .order_by(order.desc(), CEFRLevel.id.desc(), Module.number.desc()).first()
    )
    last_published = dict(
        db.session.query(Module.level_id, func.max(Module.number))
        .filter(Module.is_published, floor.route()).group_by(Module.level_id)
    )
    for module, level in drafts:
        if floor.entry is not None and module_position(module) < floor.entry:
            continue
        position = (*_level_key(level), module.number)
        if module.number < last_published.get(level.id, 0) or (studied is not None and tuple(studied) >= position):
            continue
        candidates.append(position)
        break
    return min(candidates, key=lambda key: (key[0], key[1], -1 if key[2] is None else key[2])) if candidates else None


def coming_soon_level(user_id: int, db: Any) -> CEFRLevel | None:
    """The level the learner waits for when the route reaches unpublished content («скоро»)."""
    floor = user_course_floor(user_id, db)
    return db.session.get(CEFRLevel, floor.ceiling[1]) if floor.ceiling is not None else None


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
        if module is None:
            return False
        if not module.is_published:
            # A retired v1 module stays open for review of what the learner finished (3.6),
            # whatever edition they follow now: a learner moved to v2 (D42, admin) keeps it too.
            from app.curriculum.security import retired_with_history
            return retired_with_history(module, self.db.session.get(User, self.user_id))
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
    from sqlalchemy import and_, exists
    from sqlalchemy.orm import aliased

    from app.utils.db import db as app_db

    # Same rule as learner_version_of: a stored 1 counts only for an account
    # created before the v2 launch or assigned by an admin, so the SQL readers
    # (level progress, certificates, ...) agree with routing for accounts a
    # previous release wrote as 1 during a rolling deploy.
    account = aliased(User)
    effective_v1 = exists().where(
        account.id == user_id, account.curriculum_version == LEARNER_V1,
        or_(account.curriculum_assignment_reason == User.CURRICULUM_ASSIGNMENT_REASON_ADMIN,
            account.created_at.is_(None), account.created_at < _launch_cutoff(app_db)),
    )
    edition = case((effective_v1, LEARNER_V1), else_=LEARNER_V2)
    legacy = aliased(Module)
    legacy_level = exists().where(
        legacy.level_id == Module.level_id, legacy.curriculum_version == 1,
        exists().where(Lessons.module_id == legacy.id),
    )
    return or_(
        and_(edition == LEARNER_V2, Module.curriculum_version == 2),
        and_(edition == LEARNER_V1, or_(Module.curriculum_version == 1, ~legacy_level)),
    )


def unpublished_route_levels(user: Any, db: Any) -> list[CEFRLevel]:
    """Course levels the learner's edition has not published yet («скоро» in the catalogue, D40)."""
    from app.curriculum.routes.public import PUBLIC_COURSE_CODES

    version = learner_version_of(user)
    legacy = legacy_level_ids(db)
    route = route_clause(version, legacy)
    levels = (
        db.session.query(CEFRLevel)
        .filter(CEFRLevel.code.in_(PUBLIC_COURSE_CODES), CEFRLevel.modules.any(),
                ~CEFRLevel.modules.any(Module.is_published & route))
        .order_by(func.coalesce(CEFRLevel.order, 0), CEFRLevel.id).all()
    )
    # A retired v1 level was finished by every v1 learner: it is not «coming».
    return [level for level in levels if not (version == LEARNER_V1 and level.id in legacy)]
