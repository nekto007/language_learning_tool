#!/usr/bin/env python
"""Check the v1/v2 side-by-side route on a copy of production (PR10, section 5).

Read-only: every run ends in a rollback and never commits. The publication
scenario changes module statuses inside the same rolled-back transaction.

1. Dump every learner's route with the code checked out next to this file:

       python scripts/compare_course_editions.py dump OUT.json
       python scripts/compare_course_editions.py dump OUT.json --publish A1,A2,B1

   Run the first command with the previous release against an unmigrated copy
   and with this release against a migrated copy. ``--publish`` (this release
   only) publishes the v2 drafts of those levels before reading the routes.

2. Compare:

       python scripts/compare_course_editions.py compare OLD.json NEW.json [PUBLISHED.json]

The database comes from the usual POSTGRES_* settings. Point them at a scratch
copy, never at production.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

QUEUE_LIMIT = 12


def _learner_route(app, user, db) -> dict:
    from flask_login import login_user, logout_user

    from app.curriculum.models import Lessons, Module
    from app.curriculum.security import check_lesson_access, check_module_access, visible_modules
    from app.daily_plan.items.curriculum import build_curriculum_queue
    from app.daily_plan.linear.progression import find_next_lesson_state
    from app.utils.request_cache import clear_request_cache

    clear_request_cache()
    idle = _idle_state(user, db)
    with app.test_request_context():
        login_user(user)
        lesson, blocking = find_next_lesson_state(user.id, db)
        queue = build_curriculum_queue(user.id, db, anchor_lesson=lesson, limit=QUEUE_LIMIT) if lesson else []
        queued = [db.session.get(Lessons, item.data['lesson_id']) for item in queue]
        visible = visible_modules(Module.query, user).order_by(Module.id).all()
        accessible = [module.id for module in visible if check_module_access(module.id)]
        try:
            from app.curriculum.progression import coming_soon_level
            soon = coming_soon_level(user.id, db)
        except ImportError:  # the previous release has no «скоро» state
            soon = None
        row = {
            'edition': idle.pop('edition_before', getattr(user, 'curriculum_version', None)),
            'edition_after': getattr(user, 'curriculum_version', None),
            **idle,
            'next_lesson': lesson.id if lesson else None,
            'next_version': lesson.module.curriculum_version if lesson else None,
            'next_level': lesson.module.level.code if lesson else None,
            'next_access': bool(lesson and check_lesson_access(lesson.id)),
            'blocking_module': blocking,
            'coming_soon': soon.code if soon else None,
            'queue': [item.id for item in queued if item],
            'queue_versions': sorted({item.module.curriculum_version for item in queued if item}),
            'visible_modules': [module.id for module in visible],
            'accessible_modules': accessible,
        }
        logout_user()
    clear_request_cache()
    return row


def _idle_state(user, db) -> dict:
    """D42, read before the route: the route itself restarts an idle v1 learner (rolled back here)."""
    try:
        from app.curriculum.learner_version import (
            current_v1_level, inactive_days, inactive_switch, last_course_activity, naive_utc,
        )
    except ImportError:  # the previous release has no D42
        return {}
    from datetime import UTC, datetime, timedelta

    state = {'edition_before': user.curriculum_version, 'idle_level': None, 'd42_switch': None}
    last = last_course_activity(user.id, db.session)
    border = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=inactive_days(db.session))
    if user.curriculum_version == 1 and last is not None and naive_utc(last) <= border:
        level = current_v1_level(user.id, db.session)
        state['idle_level'] = level.code if level else None
        switch = inactive_switch(user, db.session)
        state['d42_switch'] = switch.level if switch else None
    return state


def dump(path: str, publish: list[str]) -> None:
    from app import create_app
    from app.auth.models import User
    from app.curriculum.models import CEFRLevel, Module
    from app.utils.db import db

    try:
        from app.curriculum import learner_version
        # D42 on return normally commits in its own transaction; keep this run read-only.
        learner_version.PERSIST_RETURN_SWITCH = False
    except ImportError:
        pass
    app = create_app()
    with app.app_context():
        try:
            if publish:
                drafts = (Module.query.join(CEFRLevel)
                          .filter(CEFRLevel.code.in_(publish), Module.curriculum_version == 2).all())
                for module in drafts:
                    module.publication_status = Module.PUBLICATION_STATUS_PUBLISHED
                db.session.flush()
                print(f'simulated publication: {len(drafts)} v2 modules on {", ".join(publish)}')
            modules = {module.id: {'level': module.level.code, 'version': module.curriculum_version,
                                   'published': module.is_published}
                       for module in Module.query.all()}
            learners = {}
            for user in User.query.filter(User.is_admin.is_not(True)).order_by(User.id):
                learners[user.id] = {'username': user.username, **_learner_route(app, user, db)}
        finally:
            db.session.rollback()
    Path(path).write_text(json.dumps({'publish': publish, 'modules': modules, 'learners': learners},
                                     ensure_ascii=False, indent=1))
    print(f'{len(learners)} learners written to {path}')


def _load(path: str) -> dict:
    return json.loads(Path(path).read_text())


ROUTE_KEYS = ('next_lesson', 'blocking_module', 'next_access', 'visible_modules', 'accessible_modules', 'queue')


def compare(old_path: str, new_path: str, published_path: str | None) -> int:
    old, new = _load(old_path), _load(new_path)
    modules = {int(key): value for key, value in new['modules'].items()}
    v1 = {uid for uid, row in new['learners'].items() if row['edition'] == 1}
    v2 = {uid for uid, row in new['learners'].items() if row['edition'] == 2}
    print(f'learners: {len(new["learners"])} · v1 {len(v1)} · v2 {len(v2)}')
    idle = Counter(row.get('idle_level') for uid, row in new['learners'].items() if uid in v1 and row.get('idle_level'))
    if idle:
        print(f'D42: idle v1 learners by current level: {dict(sorted(idle.items()))} (total {sum(idle.values())})')
    problems = 0

    print('\n1. Before v2 A1–B1 is published: v1 learners must see exactly the old route')
    differing = Counter()
    for uid in sorted(v1, key=int):
        before, after = old['learners'][uid], new['learners'][uid]
        changed = [key for key in ROUTE_KEYS if before[key] != after[key]]
        for key in changed:
            differing[key] += 1
        if changed:
            problems += 1
            print(f'   ! v1 {uid} {after["username"]}: {", ".join(changed)}')
            for key in changed:
                print(f'       {key}: {before[key]} -> {after[key]}')
    print(f'   v1 learners with a different route: {problems}; by field: {dict(differing)}')

    print('\n   v2 learners (expected to change: no v1, «скоро» when the next level has no published v2)')
    states = Counter()
    for uid in sorted(v2, key=int):
        before, after = old['learners'][uid], new['learners'][uid]
        problems += _check_v2(uid, after, modules, before)
        if before['next_lesson'] == after['next_lesson']:
            states['same next lesson'] += 1
            continue
        reason = (f'«скоро» {after["coming_soon"]}' if after['coming_soon']
                  else f'next {after["next_level"]} v{after["next_version"]}' if after['next_lesson']
                  else f'blocked by {after["blocking_module"]}' if after['blocking_module'] else 'route finished')
        old_next = f'{before["next_level"]} v{before["next_version"]}' if before['next_lesson'] else 'none'
        states[f'{old_next} -> {reason}'] += 1
        print(f'   v2 {uid} {after["username"]}: {old_next} -> {reason}')
    for state, count in states.most_common():
        print(f'   {count:4d} × {state}')

    if published_path:
        published = _load(published_path)
        print(f'\n2. Simulated publication of v2 {", ".join(published["publish"])} (rolled back)')
        switched = {uid for uid in v1 if published['learners'][uid].get('d42_switch')}
        changed_v1 = [uid for uid in v1 - switched
                      if any(new['learners'][uid][key] != published['learners'][uid][key]
                             for key in ('next_lesson', 'blocking_module', 'next_access'))]
        for uid in sorted(changed_v1, key=int):
            problems += 1
            print(f'   ! v1 {uid} {published["learners"][uid]["username"]}: route changed after publication')
        print(f'   v1 learners whose next lesson or access changed (D42 restarts excluded): {len(changed_v1)}')
        print(f'   D42 restarts on publication: {len(switched)} — '
              f'{dict(Counter(published["learners"][uid]["d42_switch"] for uid in switched))}')
        for uid in sorted(switched, key=int):
            row = published['learners'][uid]
            problems += _check_v2(uid, row, pub_modules := {int(k): v for k, v in published['modules'].items()})
            print(f'   · D42 {uid} {row["username"]}: v1 -> v2 {row["d42_switch"]}, next {row["next_level"]} '
                  f'v{row["next_version"]}')
        pub_modules = {int(key): value for key, value in published['modules'].items()}
        outcome = Counter()
        for uid in sorted(v2, key=int):
            row = published['learners'][uid]
            problems += _check_v2(uid, row, pub_modules, old['learners'][uid])
            outcome[f'«скоро» {row["coming_soon"]}' if row['coming_soon'] and not row['next_lesson']
                    else f'v2 {row["next_level"]}' if row['next_lesson'] else 'other'] += 1
        for state, count in outcome.most_common():
            print(f'   v2 learners: {count:4d} × {state}')

    print(f'\nproblems: {problems}')
    return 1 if problems else 0


def _check_v2(uid: str, row: dict, modules: dict, before: dict | None = None) -> int:
    """A v2 learner never gets a v1 lesson or module and never sees v1 outside their own history."""
    problems = 0
    if row['next_lesson'] and row['next_version'] != 2:
        problems += 1
        print(f'   ! v2 {uid} {row["username"]}: next lesson is v{row["next_version"]}')
    if any(version != 2 for version in row['queue_versions']):
        problems += 1
        print(f'   ! v2 {uid} {row["username"]}: v1 lessons in the queue')
    if row['next_lesson'] and not row['next_access']:
        if before and before['next_lesson'] == row['next_lesson'] and not before['next_access']:
            # Same lesson, same answer under the previous release (e.g. a deactivated
            # account cannot log in): not a change of this release.
            print(f'   · v2 {uid} {row["username"]}: next lesson closed before this release too')
        else:
            problems += 1
            print(f'   ! v2 {uid} {row["username"]}: next lesson is not accessible')
    if not row['next_lesson'] and not row['coming_soon'] and not row['blocking_module']:
        print(f'   · v2 {uid} {row["username"]}: route finished (graduate if it has history)')
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    dumping = commands.add_parser('dump')
    dumping.add_argument('out')
    dumping.add_argument('--publish', default='', help='comma-separated level codes to publish in v2 (rolled back)')
    comparing = commands.add_parser('compare')
    comparing.add_argument('old')
    comparing.add_argument('new')
    comparing.add_argument('published', nargs='?')
    args = parser.parse_args()
    if args.command == 'dump':
        dump(args.out, [code.strip().upper() for code in args.publish.split(',') if code.strip()])
        return 0
    return compare(args.old, args.new, args.published)


if __name__ == '__main__':
    sys.exit(main())
