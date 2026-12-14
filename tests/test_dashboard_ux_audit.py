"""Smoke tests for dashboard UX audit (Task 46).

Covers:
- Skeleton loaders: none present in server-rendered dashboard (no stale loaders)
- .btn--loading class applied on reload-plan and skip-reason buttons in JS
- Empty state shown when plan is empty (not blank screen)
- day_secured reflected in CSS classes and template output
- null plan payload fields handled gracefully (no template crash)
"""
import gettext
import os
from pathlib import Path
import re

import pytest
from jinja2 import ChainableUndefined, Environment, FileSystemLoader

pytestmark = pytest.mark.smoke

_TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), '..', 'app', 'templates')
_UNIFIED_PLAN_PATH = os.path.join(_TEMPLATES_DIR, 'partials', 'unified_daily_plan.html')
_DASHBOARD_UNIFIED_PATH = os.path.join(_TEMPLATES_DIR, 'words', 'dashboard_unified.html')


def _build_env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(_TEMPLATES_DIR),
        autoescape=True,
        undefined=ChainableUndefined,
        extensions=["jinja2.ext.i18n"],
    )

    class _User:
        id = 1
        username = 'tester'
        is_authenticated = True
        is_admin = False
        onboarding_completed = True
        onboarding_focus = None

    def _url_for(endpoint, **kw):
        return '/stub/' + endpoint

    env.globals['url_for'] = _url_for
    env.globals['current_user'] = _User()
    env.globals['csrf_token'] = lambda: 'tok'
    env.globals['config'] = {}
    translations = Path(_TEMPLATES_DIR).parent / 'translations' / 'ru' / 'LC_MESSAGES' / 'messages.mo'
    with translations.open('rb') as catalog:
        env.install_gettext_translations(gettext.GNUTranslations(catalog), newstyle=True)
    env.filters['local_number'] = str
    return env


def _render_partial(env: Environment, unified_plan: dict, plan_completion: dict | None = None) -> str:
    tpl = env.get_template('partials/unified_daily_plan.html')
    return tpl.render(unified_plan=unified_plan, plan_completion=plan_completion or {})


def _base_plan(**overrides) -> dict:
    plan: dict = {
        'required': [],
        'optional': [],
        'setup': [],
        'day_secured': False,
        'total_estimated_minutes': 0,
        'has_more_optional': False,
        'position': None,
        'progress': {},
        'module_progress': {},
    }
    plan.update(overrides)
    return plan


class TestNoSkeletonLoaders:
    """Dashboard uses server-side rendering — no stale skeleton loaders."""

    def test_no_skeleton_class_in_dashboard_template(self):
        with open(_DASHBOARD_UNIFIED_PATH, encoding='utf-8') as f:
            src = f.read()
        # Server-rendered template must not inject skeleton placeholders that
        # JS would need to remove later (they would stay visible on JS errors).
        assert 'class="skeleton"' not in src
        assert 'class="skeleton-box"' not in src

    def test_no_skeleton_class_in_unified_plan_partial(self):
        with open(_UNIFIED_PLAN_PATH, encoding='utf-8') as f:
            src = f.read()
        assert 'class="skeleton"' not in src
        assert 'class="skeleton-box"' not in src


class TestBtnLoading:
    """Reload-plan and skip-reason buttons apply btn--loading during fetch."""

    def test_inline_script_expands_optional_in_place(self):
        """DP-036: «Показать ещё» раскрывает свёрнутый хвост, а не перезагружает страницу."""
        with open(_UNIFIED_PLAN_PATH, encoding='utf-8') as f:
            src = f.read()
        assert 'data-action="expand-optional"' in src
        assert 'reload-plan' not in src
        # The only reload left is the skip-reason submit (state changed server-side).
        assert src.count('window.location.reload()') == 1

    def test_inline_script_adds_btn_loading_on_skip_reason(self):
        with open(_UNIFIED_PLAN_PATH, encoding='utf-8') as f:
            src = f.read()
        # skip-reason submit adds loading state
        assert "btn.classList.add('btn--loading')" in src

    def test_inline_script_removes_btn_loading_on_error(self):
        with open(_UNIFIED_PLAN_PATH, encoding='utf-8') as f:
            src = f.read()
        # On fetch error, loading state must be removed
        assert "btn.classList.remove('btn--loading')" in src


class TestEmptyState:
    """When plan has no required items, an empty state is shown — not blank."""

    def test_empty_required_renders_empty_state(self):
        env = _build_env()
        html = _render_partial(env, _base_plan(required=[]))
        assert 'daily-plan__empty' in html

    def test_empty_state_has_icon(self):
        env = _build_env()
        html = _render_partial(env, _base_plan(required=[]))
        assert 'daily-plan__empty-state' in html
        assert 'daily-plan__empty-icon' in html

    def test_nonempty_required_does_not_show_empty_state(self):
        env = _build_env()
        plan = _base_plan(required=[{
            'id': 'r1', 'kind': 'curriculum', 'title': 'Урок 1',
            'url': '/lesson/1', 'completed': False, 'skipped': False,
            'blocked': False, 'data': {}, 'lesson_type': 'vocabulary',
        }])
        html = _render_partial(env, plan)
        assert 'daily-plan__empty' not in html


class TestDaySecured:
    """day_secured=True is reflected visually in the template output."""

    def test_day_secured_note_shown_when_true(self):
        env = _build_env()
        # Celebration block (replaces the legacy secured-note) renders when
        # required list is non-empty and day_secured=True.
        plan = _base_plan(
            day_secured=True,
            required=[{
                'id': 'r1', 'kind': 'curriculum', 'title': 'Урок 1',
                'url': '/lesson/1', 'completed': True, 'skipped': False,
                'blocked': False, 'data': {}, 'lesson_type': 'vocabulary',
            }]
        )
        html = _render_partial(env, plan)
        assert 'daily-plan__celebration' in html
        assert 'День закрыт' in html

    def test_close_hint_shown_when_not_secured(self):
        env = _build_env()
        plan = _base_plan(
            day_secured=False,
            required=[{
                'id': 'r1', 'kind': 'curriculum', 'title': 'Урок 1',
                'url': '/lesson/1', 'completed': False, 'skipped': False,
                'blocked': False, 'data': {}, 'lesson_type': 'vocabulary',
            }]
        )
        html = _render_partial(env, plan)
        assert 'daily-plan__close-hint' in html

    def test_optional_section_locked_class_when_not_secured(self):
        env = _build_env()
        plan = _base_plan(
            day_secured=False,
            # The lock enforces «finish today's plan first», so it needs a plan
            # to finish: with required=[] there is nothing to gate behind and
            # the section unlocks (graduated / prerequisite-blocked learners
            # would otherwise be left with unclickable content).
            required=[{
                'id': 'r1', 'kind': 'curriculum', 'title': 'Урок 1',
                'url': '/lesson/1', 'completed': False, 'skipped': False,
                'blocked': False, 'data': {}, 'lesson_type': 'vocabulary',
            }],
            optional=[{
                'id': 'o1', 'kind': 'srs', 'title': 'Повторение',
                'url': '/study', 'completed': False, 'data': {},
            }]
        )
        html = _render_partial(env, plan)
        assert 'daily-plan__section--optional-locked' in html

    def test_optional_section_unlocked_when_there_is_no_required_plan(self):
        """No required items → nothing to finish first → optional is live.

        Graduated and prerequisite-blocked learners have an empty required
        list; leaving optional locked would make their only content
        unclickable and day_secured (which needs activity) unreachable.
        """
        env = _build_env()
        plan = _base_plan(
            day_secured=False,
            required=[],
            optional=[{
                'id': 'o1', 'kind': 'srs', 'title': 'Повторение',
                'url': '/study', 'completed': False, 'data': {},
            }]
        )
        html = _render_partial(env, plan)
        assert 'daily-plan__section--optional-locked' not in html

    def test_optional_section_unlocked_when_day_secured(self):
        env = _build_env()
        plan = _base_plan(
            day_secured=True,
            optional=[{
                'id': 'o1', 'kind': 'srs', 'title': 'Повторение',
                'url': '/study', 'completed': False, 'data': {},
            }]
        )
        html = _render_partial(env, plan)
        assert 'daily-plan__section--optional-locked' not in html


class TestNullSafetyJS:
    """The plan partial survives a null/partial payload.

    The companion check against ``daily-plan-next.js`` went away with the file
    itself — see UI-031 in docs/audit/2026-08-08-cross-zone-audit.md.
    """

    def test_null_plan_payload_does_not_crash_template(self):
        """Template renders without exception when plan fields are None/missing."""
        env = _build_env()
        # All optional fields absent — template should use .get() defaults
        html = _render_partial(env, {})
        # The section wrapper is always rendered
        assert 'daily-plan' in html

    def test_none_position_renders_fallback_header(self):
        env = _build_env()
        html = _render_partial(env, _base_plan(position=None))
        assert 'daily-plan__position--no-content' in html

    def test_none_module_progress_renders_without_error(self):
        env = _build_env()
        html = _render_partial(env, _base_plan(module_progress=None))
        assert 'daily-plan' in html

    def test_eta_zero_does_not_show_eta_label(self):
        env = _build_env()
        html = _render_partial(env, _base_plan(total_estimated_minutes=0))
        assert 'daily-plan__eta' not in html


class TestContinuationQueueSection:
    """Optional section renders a Duolingo-style «Дальше по курсу» queue."""

    def _queue_plan(self, **overrides) -> dict:
        """Day-secured plan with a multi-lesson curriculum continuation queue."""
        optional = [
            {
                'id': f'curriculum:lesson:{n}',
                'kind': 'curriculum',
                'title': f'Урок очереди {n}',
                'url': f'/lesson/{n}',
                'completed': False,
                'lesson_type': 'vocabulary',
                'data': {'lesson_id': n, 'queue_position': i + 1},
            }
            for i, n in enumerate((10, 11, 12))
        ]
        plan = _base_plan(day_secured=True, optional=optional)
        plan.update(overrides)
        return plan

    def test_section_title_renamed_to_continue_course(self):
        env = _build_env()
        html = _render_partial(env, self._queue_plan())
        assert 'Дальше по курсу' in html
        assert 'Дополнительно' not in html

    def test_multiple_curriculum_items_present(self):
        env = _build_env()
        html = _render_partial(env, self._queue_plan())
        # Several curriculum lessons are queued; titles all render even though
        # sequential unlock keeps only the first clickable.
        for n in (10, 11, 12):
            assert f'Урок очереди {n}' in html
        assert html.count('plan-item--curriculum') >= 3
        # The first (current) queue lesson is a live link.
        assert '/lesson/10' in html

    def test_optional_queue_limited_to_five_visible_items(self):
        env = _build_env()
        optional = [
            {
                'id': f'curriculum:lesson:{n}',
                'kind': 'curriculum',
                'title': f'Урок очереди {n}',
                'url': f'/lesson/{n}',
                'completed': False,
                'lesson_type': 'vocabulary',
                'data': {'lesson_id': n, 'queue_position': i + 1},
            }
            for i, n in enumerate(range(10, 18))
        ]
        html = _render_partial(env, self._queue_plan(optional=optional))
        markup = html.split('<script', 1)[0]  # the inline script repeats the selectors
        for n in range(10, 18):
            assert f'Урок очереди {n}' in markup
        # DP-036: items 6+ are in the DOM but folded; the button unfolds them
        # in place and names the real count.
        assert markup.count('data-optional-overflow="true"') == 3
        assert 'Показать ещё 3 задания' in markup
        assert 'data-action="expand-optional"' in markup

    def test_locked_optional_queue_uses_compact_preview_class(self):
        env = _build_env()
        # An unfinished required item is what locks the queue — see
        # test_optional_section_unlocked_when_there_is_no_required_plan.
        plan = self._queue_plan(
            day_secured=False,
            required=[{
                'id': 'r1', 'kind': 'curriculum', 'title': 'Урок 1',
                'url': '/lesson/1', 'completed': False, 'skipped': False,
                'blocked': False, 'data': {}, 'lesson_type': 'vocabulary',
            }],
        )
        html = _render_partial(env, plan)
        assert 'daily-plan__section--optional-locked' in html
        assert 'daily-plan__list--optional-preview' in html

    def test_curriculum_items_use_step_badge_not_bonus(self):
        env = _build_env()
        html = _render_partial(env, self._queue_plan())
        # Curriculum queue items get the neutral 📚 step marker, not «Бонус».
        assert 'plan-item__badge--curriculum' in html
        assert 'plan-item__badge-step' in html
        # No «Бонус» label leaks onto curriculum queue items.
        assert 'Бонус' not in html

    def test_challenge_keeps_xp_badge(self):
        env = _build_env()
        # Real challenge items carry kind='challenge' (not 'curriculum'); the
        # XP badge must win over the curriculum step-marker branch.
        plan = self._queue_plan(optional=[{
            'id': 'challenge:1', 'kind': 'challenge', 'title': 'Челлендж',
            'url': '/challenge', 'completed': False, 'lesson_type': 'quiz',
            'data': {'is_challenge': True, 'bonus_xp': 30},
        }])
        html = _render_partial(env, plan)
        assert '+30 XP' in html

    def test_server_truncation_shows_hint_not_a_pager(self):
        """DP-036: серверная обрезка списка — подсказка, а не кнопка-пустышка."""
        env = _build_env()
        plan = self._queue_plan(has_more_optional=True, day_secured=False)
        markup = _render_partial(env, plan).split('<script', 1)[0]
        assert 'Следующие уроки появятся после выполнения текущих' in markup
        assert 'data-action="expand-optional"' not in markup
        assert 'Показать ещё' not in markup

    def test_folded_tail_uses_whole_list_for_current_index(self):
        """DP-036 (ревью Codex): при пяти выполненных шестой пункт — current, не locked."""
        env = _build_env()
        optional = [
            {
                'id': f'curriculum:lesson:{n}',
                'kind': 'curriculum',
                'title': f'Урок очереди {n}',
                'url': f'/lesson/{n}',
                'completed': i < 5,
                'lesson_type': 'vocabulary',
                'data': {'lesson_id': n, 'queue_position': i + 1},
            }
            for i, n in enumerate(range(10, 17))
        ]
        html = _render_partial(env, self._queue_plan(optional=optional))
        sixth = html.split('data-item-id="curriculum:lesson:15"', 1)[1].split('</li>', 1)[0]
        assert 'data-locked="false"' in sixth
        assert 'plan-item__title--locked' not in sixth

    def test_bonus_label_remains_for_non_curriculum_practice(self):
        env = _build_env()
        plan = _base_plan(day_secured=True, optional=[{
            'id': 'o-srs', 'kind': 'srs', 'title': 'Повторение слов',
            'url': '/study', 'completed': False, 'data': {},
        }])
        html = _render_partial(env, plan)
        assert 'Бонус' in html


class TestDashboardMobileOrder:
    """Compact progress strip precedes the full-width daily queue."""

    def test_progress_strip_precedes_today_queue_and_collapsed_course(self):
        with open(_DASHBOARD_UNIFIED_PATH, encoding='utf-8') as f:
            src = f.read()
        assert src.index("partials/unified_daily_plan.html") < src.index("components/_learning_journey.html")
        assert src.index("components/_today_sidebar.html") < src.index("partials/unified_daily_plan.html")
        assert "components/_dashboard_hero.html" not in src
        assert 'dash-leaderboard__list' not in src
        assert 'dash-achievements__categories' not in src

    def test_today_header_renders_inside_plan_before_required_tasks(self):
        with open(_UNIFIED_PLAN_PATH, encoding='utf-8') as f:
            src = f.read()
        assert src.index("components/_today_header.html") < src.index('data-section="required"')


class TestBookSetupPlacement:
    """Book selection is shown near the plan, not buried in setup footer."""

    def test_setup_book_is_prominent_without_reading_focus(self):
        env = _build_env()
        plan = _base_plan(setup=[{
            'id': 'setup:book',
            'kind': 'setup_book',
            'title': 'Выберите книгу',
            'subtitle': 'Для чтения',
            'url': '#book-select-modal',
        }])
        html = _render_partial(env, plan)
        assert 'daily-plan__section--setup-prominent' in html
        assert 'data-section="setup"' not in html
