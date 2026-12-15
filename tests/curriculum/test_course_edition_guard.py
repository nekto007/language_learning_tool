"""Guard: outside the admin, modules are chosen through the learner's route (D40).

Every place that selects modules by ``Module.is_published`` must also apply
the learner's edition — ``CourseFloor.includes()``/``route()``,
``learner_route``/``module_on_learner_route``, ``visible_modules`` — within
the same statement, or be listed below with the reason it does not depend on
the learner.
"""
import re
from pathlib import Path

APP = Path(__file__).resolve().parents[2] / 'app'
PUBLISHED = re.compile(r'Module\.is_published|module\.is_published|Module\.query\.filter_by\([^)]*is_published')
ROUTE = re.compile(
    r'includes\(|\.route\(\)|learner_route|module_on_learner_route|visible_modules|on_route\(|'
    r'NEW_LEARNER_EDITION|curriculum_version == (?:1|2|LEARNER_V[12])\b|skips\(|& route\)'
)
WINDOW = 6

# (file, text on the line) -> why the line does not choose modules for a learner.
ALLOWED = {
    ('api/native_activities.py', '~Module.is_published'):
        'property of the module: error review of a lesson whose module was unpublished',
    ('api/native_lessons.py', 'admin_preview'): 'admin preview of a draft',
    ('api/native_lessons.py', 'not starter_pronunciation(lesson)'):
        'signed public A0 pronunciation clip: no learner, A0 exists only in v2',
    ('curriculum/lesson_observation.py', 'not lesson.module.is_published'):
        'admin observation skips drafts: property of the module',
    ('curriculum/routes/main.py', 'learner_page = lesson is not None'): 'admin preview of a draft',
    ('curriculum/routes/main.py', 'current_user.is_admin and not lesson.module.is_published'):
        'admin preview of a draft',
    ('curriculum/service.py', 'Module.is_published,'):
        "the learner's own in-progress lessons: history stays open (D40)",
    ('curriculum/services/curriculum_cache_service.py', 'Module.is_published'):
        "recent activity: the learner's own history",
    ('curriculum/path_view.py', "LessonProgress.status == 'completed', Module.is_published"):
        "recently completed lessons: the learner's own history",
    ('curriculum/path_view.py', '.filter(Module.is_published, *filters)'):
        'callers pass floor.includes() or floor.route() as the filters',
    ('daily_plan/challenge.py', 'Module.is_published'):
        'the shared daily challenge is one row for everyone; its lesson_id is NULL',
    ('daily_plan/items/phrase_review.py', 'Module.is_published'):
        "phrases from the learner's own mistakes and studied modules: history",
    ('daily_plan/learning_journey.py', 'anchored.module.is_published'):
        'the anchor is a plan lesson, already chosen through the route',
    ('daily_plan/level_utils.py', 'Module.is_published'):
        'A0 placement order exists only once any A0 module is published: level, not learner',
    ('daily_plan/linear/errors.py', 'Module.is_published'):
        "error review of the learner's own answers: history",
    ('daily_plan/linear/progression.py', 'if current_module.is_published:'):
        'anchor position of an already chosen lesson',
    ('onboarding/study_start.py', 'not lesson.module.is_published'):
        'lesson of a plan item, already chosen through the route',
    ('curriculum/progression.py', 'module.is_published else None'):
        "published course entry: the learner's own placement anchor",
    ('curriculum/models.py', 'Module.is_published'):
        'resolver: off-route prerequisites are skipped through off_route()',
}


def _findings():
    for path in sorted(APP.rglob('*.py')):
        relative = path.relative_to(APP).as_posix()
        if relative.startswith('admin/'):
            continue
        lines = path.read_text(encoding='utf-8').splitlines()
        for index, line in enumerate(lines):
            if not PUBLISHED.search(line):
                continue
            window = '\n'.join(lines[max(0, index - WINDOW):index + WINDOW + 1])
            if ROUTE.search(window):
                continue
            yield relative, index + 1, line.strip()


def test_every_published_module_choice_goes_through_the_learner_route():
    unexplained = [
        f'app/{relative}:{number}: {line}'
        for relative, number, line in _findings()
        if not any(relative == file and text in line for file, text in ALLOWED)
    ]
    assert not unexplained, 'Apply the learner route or explain the line in ALLOWED:\n' + '\n'.join(unexplained)


def test_allowlist_has_no_stale_entries():
    found = list(_findings())
    stale = [key for key in ALLOWED if not any(relative == key[0] and key[1] in line for relative, _, line in found)]
    assert not stale, f'Remove entries that no longer match an unguarded line: {stale}'
