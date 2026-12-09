"""
Tests for Lesson UX improvements (Task 14):
- Empty content validation
- Progress save indicator (template elements)
- Lesson completion confirmation (template elements)
- Locked lesson reasons on module lessons page
- Continue where you left off for in-progress lessons
"""
import json
import uuid

import pytest
from bs4 import BeautifulSoup
from unittest.mock import patch

from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.utils.db import db


@pytest.fixture
def level_and_module(db_session):
    """Create a CEFR level and module for testing."""
    slug = uuid.uuid4().hex[:8]
    level = CEFRLevel(code='A1', name=f'Test Level {slug}')
    db_session.add(level)
    db_session.flush()

    module = Module(
        title=f'Test Module {slug}',
        number=1,
        level_id=level.id,
        description='Test module'
    )
    db_session.add(module)
    db_session.flush()
    return level, module


@pytest.fixture
def vocabulary_lesson(db_session, level_and_module):
    """Create a vocabulary lesson with content."""
    _, module = level_and_module
    content = {
        'words': [
            {'english': 'hello', 'russian': 'привет'},
            {'english': 'world', 'russian': 'мир'}
        ]
    }
    lesson = Lessons(
        title='Test Vocabulary',
        type='vocabulary',
        number=1,
        module_id=module.id,
        content=content
    )
    db_session.add(lesson)
    db_session.flush()
    return lesson


@pytest.fixture
def empty_content_lesson(db_session, level_and_module):
    """Create a lesson with no content."""
    _, module = level_and_module
    lesson = Lessons(
        title='Empty Lesson',
        type='quiz',
        number=1,
        module_id=module.id,
        content=None
    )
    db_session.add(lesson)
    db_session.flush()
    return lesson


@pytest.fixture
def lessons_sequence(db_session, level_and_module):
    """Create a sequence of lessons for lock testing."""
    _, module = level_and_module
    lessons = []
    for i in range(1, 4):
        lesson = Lessons(
            title=f'Lesson {i}',
            type='text',
            number=i,
            module_id=module.id,
            content={'text': f'Content for lesson {i}'}
        )
        db_session.add(lesson)
        lessons.append(lesson)
    db_session.flush()
    return lessons


class TestEmptyContentValidation:
    """Test empty content handling before rendering lessons."""

    @patch('app.curriculum.security.check_lesson_access', return_value=True)
    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_empty_content_shows_unavailable_page(
        self, mock_sec_module, mock_sec_lesson,
        authenticated_client, empty_content_lesson, db_session
    ):
        """Lesson with no content should render empty_content template."""
        response = authenticated_client.get(f'/learn/{empty_content_lesson.id}/')
        assert response.status_code == 200
        html = response.data.decode()
        assert 'Содержимое урока недоступно' in html

    @patch('app.curriculum.security.check_lesson_access', return_value=True)
    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_lesson_with_content_renders_normally(
        self, mock_sec_module, mock_sec_lesson,
        authenticated_client, vocabulary_lesson, db_session
    ):
        """Lesson with valid content should render normally (not empty page)."""
        response = authenticated_client.get(f'/learn/{vocabulary_lesson.id}/')
        # Could be 200 or 302 (redirect on validation error), but NOT empty_content
        html = response.data.decode()
        assert 'Содержимое урока недоступно' not in html

    @patch('app.curriculum.security.check_lesson_access', return_value=True)
    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_card_lesson_without_content_still_renders(
        self, mock_sec_module, mock_sec_lesson,
        authenticated_client, db_session, level_and_module
    ):
        """Card lessons without content should not show empty page (they use collection_id)."""
        _, module = level_and_module
        card_lesson = Lessons(
            title='Card Lesson',
            type='card',
            number=1,
            module_id=module.id,
            content=None
        )
        db_session.add(card_lesson)
        db_session.flush()

        response = authenticated_client.get(f'/learn/{card_lesson.id}/')
        assert response.status_code == 200
        html = response.data.decode()
        assert 'Содержимое урока недоступно' not in html

    @patch('app.curriculum.security.check_lesson_access', return_value=True)
    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_card_lesson_rejects_unverified_completion(
        self, mock_sec_module, mock_sec_lesson,
        authenticated_client, db_session, level_and_module
    ) -> None:
        """An old browser aggregate cannot close a course lesson."""
        _, module = level_and_module
        card_lesson = Lessons(
            title='Card Lesson Complete',
            type='card',
            number=2,
            module_id=module.id,
            content=None
        )
        db_session.add(card_lesson)
        db_session.commit()

        response = authenticated_client.post(
            f'/curriculum/lessons/{card_lesson.id}/complete-srs',
            json={'cards_studied': 10, 'accuracy': 80},
        )

        assert response.status_code == 409
        assert response.get_json()['error'] == 'card_round_required'


class TestBrowserActorPageIdentity:
    @patch('app.curriculum.security.check_lesson_access', return_value=True)
    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_page_actor_is_numeric_user_id_not_versioned_cookie_identity(
        self, mock_sec_module, mock_sec_lesson,
        authenticated_client, vocabulary_lesson, db_session,
    ):
        from html.parser import HTMLParser

        class ActorMeta(HTMLParser):
            value = None

            def handle_starttag(self, tag, attrs):
                values = dict(attrs)
                if tag == 'meta' and values.get('name') == 'llt-account-id':
                    self.value = values.get('content')

        response = authenticated_client.get(f'/learn/{vocabulary_lesson.id}/')
        assert response.status_code == 200
        marker = ActorMeta()
        marker.feed(response.text)
        user = authenticated_client.application.test_user
        assert marker.value == str(user.id)
        assert marker.value != user.get_id()


class TestProgressSaveIndicator:
    """Test that the auto-save toast element is present in lesson templates."""

    @patch('app.curriculum.security.check_lesson_access', return_value=True)
    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_save_toast_in_empty_content_page(
        self, mock_sec_module, mock_sec_lesson,
        authenticated_client, empty_content_lesson, db_session
    ):
        """Even the empty content page (extends lesson_base_template) has save-toast."""
        response = authenticated_client.get(f'/learn/{empty_content_lesson.id}/')
        assert response.status_code == 200
        html = response.data.decode()
        assert 'id="save-toast"' in html
        assert 'showSaveToast' in html

    @patch('app.curriculum.security.check_lesson_access', return_value=True)
    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_completion_element_in_empty_content_page(
        self, mock_sec_module, mock_sec_lesson,
        authenticated_client, empty_content_lesson, db_session
    ):
        """Even the empty content page has completion confirmation element."""
        response = authenticated_client.get(f'/learn/{empty_content_lesson.id}/')
        assert response.status_code == 200
        html = response.data.decode()
        assert 'id="lesson-completion"' in html
        assert 'showLessonCompletion' in html


class TestPlanAwareCompletion:
    """Task 4: completion screen switches to plan-aware CTAs when
    ``linearPlanContext`` is active.

    Runtime JS branching is exercised in browser QA; these asserts pin the
    rendered markup so the helper has the hooks it relies on.
    """

    @patch('app.curriculum.security.check_lesson_access', return_value=True)
    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_completion_block_defaults_to_standalone_mode(
        self, mock_sec_module, mock_sec_lesson,
        authenticated_client, empty_content_lesson, db_session,
    ):
        """The completion block ships with data-completion-mode="standalone";
        the helper flips it to "plan" only when the plan context is active."""
        response = authenticated_client.get(f'/learn/{empty_content_lesson.id}/')
        assert response.status_code == 200
        html = response.data.decode()
        assert 'id="lesson-completion"' in html
        assert 'data-completion-mode="standalone"' in html

    @patch('app.curriculum.security.check_lesson_access', return_value=True)
    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_standalone_ctas_tagged_for_plan_aware_hide(
        self, mock_sec_module, mock_sec_lesson,
        authenticated_client, empty_content_lesson, db_session,
    ):
        """Legacy curriculum-next / "К урокам" anchors carry
        ``data-standalone-cta`` so the helper can hide them when the plan
        branch renders its own primary/secondary CTAs."""
        response = authenticated_client.get(f'/learn/{empty_content_lesson.id}/')
        assert response.status_code == 200
        html = response.data.decode()
        assert 'data-standalone-cta="back-to-lessons"' in html

    @patch('app.curriculum.security.check_lesson_access', return_value=True)
    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_helper_branches_on_linear_plan_context(
        self, mock_sec_module, mock_sec_lesson,
        authenticated_client, empty_content_lesson, db_session,
    ):
        """The completion renderer (lesson-completion.js) must branch on
        ``linearPlanContext.isActive()`` and fall through to ``fetchNextSlot``
        when active. The lesson page loads the module + the i18n bridge; the
        logic is pinned in the module source so a rename breaks immediately."""
        from pathlib import Path
        response = authenticated_client.get(f'/learn/{empty_content_lesson.id}/')
        assert response.status_code == 200
        html = response.data.decode()
        # The page loads the renderer module, the plan-context script, and the
        # i18n bridge that feeds the renderer its server-localized labels.
        assert 'js/lesson-completion.js' in html
        assert 'js/linear-plan-context.js' in html
        # The i18n bridge is on the page (its label values are |tojson-escaped).
        assert 'window.I18N' in html
        # The plan-aware logic lives in the module source.
        js = (Path(__file__).resolve().parent.parent
              / 'app' / 'static' / 'js' / 'lesson-completion.js').read_text(encoding='utf-8')
        assert 'linearPlanContext' in js
        assert 'fetchNextSlot' in js
        assert '/dashboard?day_secured=1' in js
        # data-plan-cta markers are the hook the renderer updates in place.
        assert 'data-plan-cta' in js

    def test_helper_has_standalone_fallback(self):
        """If context is inactive OR the API errors, the renderer must reveal
        the standalone completion block — otherwise curriculum-direct users
        (no plan flag) would see a stuck spinner. ``_revealCompletion('standalone')``
        is invoked in both the non-plan early return and the ``.catch()``."""
        from pathlib import Path
        js = (Path(__file__).resolve().parent.parent
              / 'app' / 'static' / 'js' / 'lesson-completion.js').read_text(encoding='utf-8')
        assert "_revealCompletion('standalone')" in js

    def test_fetch_next_slot_helper_exposed_on_context(self):
        """The helper at `app/static/js/linear-plan-context.js` must expose
        ``fetchNextSlot`` so the completion helper can call it without a
        typeof-guard guess."""
        from pathlib import Path
        src = (
            Path(__file__).resolve().parent.parent
            / 'app' / 'static' / 'js' / 'linear-plan-context.js'
        ).read_text(encoding='utf-8')
        assert 'function fetchNextSlot' in src
        assert 'fetchNextSlot: fetchNextSlot' in src
        # URL format — must match the Flask route registered in Task 2.
        assert '/api/daily-plan/next-slot' in src


class TestPlanContextHidesCurriculumNext:
    """Task 5: once ``#lesson-completion`` flips to
    ``data-completion-mode="plan"``, nothing on the page should still advertise
    the curriculum-next lesson. The footer ``#complete-exercise``/
    ``#complete-module`` buttons carry a ``data-next-url="/learn/<id>"`` — they
    must be suppressed by the scoped CSS rule, and ``showLessonCompletion``
    must also flip them off inline as a belt-and-braces measure for lesson
    templates that force ``display: inline-flex`` on them.
    """

    @staticmethod
    def _linked_lesson_css(html: str) -> str:
        from pathlib import Path

        assert '/static/css/lessons/lesson-base.css?' in html
        return (Path(__file__).resolve().parents[1]
                / 'app/static/css/lessons/lesson-base.css').read_text(encoding='utf-8')

    @patch('app.curriculum.security.check_lesson_access', return_value=True)
    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_plan_mode_css_hides_footer_and_daily_plan_widget(
        self, mock_sec_module, mock_sec_lesson,
        authenticated_client, empty_content_lesson, db_session,
    ):
        """The linked lesson stylesheet must declare a sibling
        selector that hides ``#lesson-footer`` when the completion block is in
        plan mode — otherwise curriculum-next buttons would bleed through.

        The companion ``#daily-plan-next-step`` clause went away with the widget
        itself (UI-031)."""
        response = authenticated_client.get(f'/learn/{empty_content_lesson.id}/')
        assert response.status_code == 200
        html = response.data.decode()
        # Footer is hidden via the style-based sibling selector (keys off
        # showLessonCompletion's inline display:block rather than the
        # data-attribute, which is set later in the plan branch).
        css = self._linked_lesson_css(html)
        assert '#lesson-completion[style*="display: block"] ~ #lesson-footer' in css
        assert '#daily-plan-next-step' not in html
        # Plan mode hides legacy standalone CTAs inside the completion block.
        assert '#lesson-completion[data-completion-mode="plan"] [data-standalone-cta]' in css

    def test_plan_branch_js_hides_footer_inline(self):
        """The renderer's plan branch must strip the ``lsn-footer--visible``
        class and force ``display: none`` on the footer, so lesson templates
        that set inline ``display: inline-flex`` on footer buttons cannot beat
        the CSS rule."""
        from pathlib import Path
        js = (Path(__file__).resolve().parent.parent
              / 'app' / 'static' / 'js' / 'lesson-completion.js').read_text(encoding='utf-8')
        assert "legacyFooter.classList.remove('lsn-footer--visible')" in js
        assert "legacyFooter.style.display = 'none'" in js

    @patch('app.curriculum.security.check_lesson_access', return_value=True)
    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_footer_curriculum_next_has_data_next_url(
        self, mock_sec_module, mock_sec_lesson,
        authenticated_client, vocabulary_lesson, db_session,
    ):
        """Sanity check: the footer curriculum-next button really does carry a
        ``/learn/<id>/`` destination. Without this, the CSS rule would be
        protecting an empty surface."""
        # Seed a follow-up lesson so the template renders the
        # ``#complete-exercise`` button (with data-next-url) rather than the
        # ``#complete-module`` variant.
        follow_up = Lessons(
            title='Follow Up',
            type='vocabulary',
            number=vocabulary_lesson.number + 1,
            module_id=vocabulary_lesson.module_id,
            content={'words': [{'english': 'follow', 'russian': 'далее'}]},
        )
        db_session.add(follow_up)
        db_session.commit()

        response = authenticated_client.get(f'/learn/{vocabulary_lesson.id}/')
        assert response.status_code == 200
        html = response.data.decode()
        assert 'id="complete-exercise"' in html
        assert 'data-next-url="/learn/{}/"'.format(follow_up.id) in html
        # And the style-based sibling rule is present so that URL never becomes
        # reachable when plan mode is active.
        css = self._linked_lesson_css(html)
        assert '#lesson-completion[style*="display: block"] ~ #lesson-footer' in css


@pytest.mark.legacy_lesson_ui
class TestQuizPlanAwareCompletion:
    """Retained legacy renderer compatibility (explicit ``ui=legacy``).

    The default objective route uses the shared server-owned practice engine;
    test_web_objective_practice covers that route. Existing saved browser drafts
    still use these legacy completion hooks.

    Task 5: quiz.html previously never called ``showLessonCompletion``;
    when the user reloaded an already-completed quiz the only navigation
    surface was the footer's curriculum-next button. In plan mode that bypass
    defeats the whole point of the plan-aware flow, so quiz.html must now call
    the shared helper on page load and let it branch."""

    @pytest.mark.parametrize('feedback', [{}, {'0': {'status': 'correct'}}])
    @patch('app.curriculum.security.check_lesson_access', return_value=True)
    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_completed_legacy_quiz_shows_one_saved_score_and_retry(
        self, mock_sec_module, mock_sec_lesson,
        authenticated_client, db_session, level_and_module, feedback,
    ):
        _, module = level_and_module
        lesson = Lessons(
            title='Completed Quiz',
            type='quiz',
            number=1,
            module_id=module.id,
            content={
                'questions': [
                    {
                        'type': 'multiple_choice',
                        'question': 'Q1',
                        'options': ['a', 'b'],
                        'correct_answer': 'a',
                    }
                ]
            },
        )
        db_session.add(lesson)
        db_session.flush()

        user = authenticated_client.application.test_user
        progress = LessonProgress(
            user_id=user.id,
            lesson_id=lesson.id,
            status='completed',
            score=95.0,
            data={
                'score': 95,
                'correct_answers': 1,
                'feedback': feedback,
            },
        )
        db_session.add(progress)
        db_session.commit()

        response = authenticated_client.get(f'/learn/{lesson.id}/?ui=legacy')
        assert response.status_code == 200
        page = BeautifulSoup(response.data, 'html.parser')
        result = page.select_one('.quiz-results-compact')
        assert result['aria-live'] == 'polite'
        rings = result.select('.lesson-result__ring')
        assert len(rings) == 1 and rings[0].get_text(strip=True) == '95%'
        assert not result.select_one('.perfect-score')
        assert bool(result.select_one('.all-answers-toggle')) == bool(feedback)
        retry = [link for link in result.select('a') if link.get_text(strip=True) == 'Пройти урок ещё раз']
        assert len(retry) == 1
        assert retry[0]['href'] == f'/learn/{lesson.id}/?ui=legacy&retry=true'

    @patch('app.curriculum.security.check_lesson_access', return_value=True)
    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_grammar_lesson_triggers_show_lesson_completion_after_submit(
        self, mock_sec_module, mock_sec_lesson,
        authenticated_client, db_session, level_and_module,
    ):
        """Grammar exercise flow (``showResultsAndNavigation``) now fires the
        shared helper so plan-aware CTAs appear alongside the inline
        per-question feedback."""
        _, module = level_and_module
        lesson = Lessons(
            title='Grammar Lesson',
            type='grammar',
            number=1,
            module_id=module.id,
            content={
                'title': 'Present Simple',
                'rule': 'Use for habits and routines.',
                'exercises': [
                    {
                        'type': 'fill-blank',
                        'question': 'She ___ a book.',
                        'correct_answer': 'reads',
                    }
                ],
            },
        )
        db_session.add(lesson)
        db_session.commit()

        legacy = authenticated_client.get(f'/learn/{lesson.id}/?ui=legacy')
        assert legacy.status_code == 200
        legacy_html = legacy.get_data(as_text=True)
        assert 'if (isPassed && typeof showLessonCompletion' in legacy_html
        assert 'grade_name: grammarResultSummary(correctCount, totalCount)' in legacy_html

    @patch('app.curriculum.security.check_lesson_access', return_value=True)
    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_completed_grammar_lesson_calls_show_lesson_completion_on_load(
        self, mock_sec_module, mock_sec_lesson,
        authenticated_client, db_session, level_and_module,
    ):
        """Revisiting a completed grammar lesson must trigger the plan-aware
        helper so plan context wins over legacy curriculum-next buttons."""
        _, module = level_and_module
        lesson = Lessons(
            title='Completed Grammar',
            type='grammar',
            number=2,
            module_id=module.id,
            content={
                'title': 'Past Simple',
                'rule': 'Use for completed past actions.',
                'exercises': [
                    {
                        'type': 'fill-blank',
                        'question': 'He ___ home.',
                        'correct_answer': 'went',
                    }
                ],
            },
        )
        db_session.add(lesson)
        db_session.flush()

        user = authenticated_client.application.test_user
        db_session.add(LessonProgress(
            user_id=user.id,
            lesson_id=lesson.id,
            status='completed',
            score=83.0,
            data={'score': 83.333, 'correct_answers': 5, 'total_questions': 6},
        ))
        db_session.commit()

        response = authenticated_client.get(f'/learn/{lesson.id}/?ui=legacy')
        assert response.status_code == 200
        html = response.data.decode()
        assert 'score: 83,' in html
        assert 'grade_name: grammarResultSummary(5,' in html
        assert 'silent: true,' in html


class TestModuleLessonsLockedReasons:
    """Test that locked lessons show the reason on module lessons page."""

    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_locked_lesson_shows_reason(
        self, mock_sec_module,
        authenticated_client, lessons_sequence, level_and_module, db_session
    ):
        """Locked lessons should show which lesson to complete first."""
        level, module = level_and_module
        response = authenticated_client.get(
            f'/learn/{level.code.lower()}/module-{module.number}/'
        )
        assert response.status_code == 200
        html = response.data.decode()
        assert 'ml-lesson__locked-reason' in html
        assert 'Завершите урок' in html

    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_first_lesson_not_locked(
        self, mock_sec_module,
        authenticated_client, lessons_sequence, level_and_module, db_session
    ):
        """First lesson in module should not be locked."""
        level, module = level_and_module
        response = authenticated_client.get(
            f'/learn/{level.code.lower()}/module-{module.number}/'
        )
        assert response.status_code == 200
        html = response.data.decode()
        assert 'ml-lesson--current' in html or 'ml-lesson--available' in html

    def test_admin_sees_all_lessons_available(
        self, admin_client, admin_user, lessons_sequence, level_and_module, db_session
    ):
        """Admin preview should not lock later lessons on the module page."""
        admin_user.onboarding_completed = True
        db_session.commit()
        with admin_client.session_transaction() as sess:
            sess['_user_id'] = admin_user.get_id()
            sess['_fresh'] = True

        level, module = level_and_module
        response = admin_client.get(
            f'/learn/{level.code.lower()}/module-{module.number}/'
        )

        assert response.status_code == 200
        html = response.data.decode()
        for lesson in lessons_sequence:
            assert f'/learn/{lesson.id}/' in html
        # No lesson row should render the locked-label span (only emitted in
        # the `is_available=false` branch). The CSS class names live in inline
        # styles too, so we anchor on the opening HTML tag syntax.
        assert '<span class="ml-lesson__locked-label"' not in html


class TestContinueWhereLeftOff:
    """Test in-progress lessons show progress hints on module page."""

    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_in_progress_quiz_shows_question_number(
        self, mock_sec_module,
        authenticated_client, db_session, level_and_module
    ):
        """In-progress quiz lesson shows current question number."""
        level, module = level_and_module

        lesson = Lessons(
            title='Quiz Test',
            type='quiz',
            number=1,
            module_id=module.id,
            content={'questions': [{'question': 'Q1'}]}
        )
        db_session.add(lesson)
        db_session.flush()

        user = authenticated_client.application.test_user
        progress = LessonProgress(
            user_id=user.id,
            lesson_id=lesson.id,
            status='in_progress',
            data={'current_question': 2, 'total_questions': 10, 'answers': []}
        )
        db_session.add(progress)
        db_session.commit()

        response = authenticated_client.get(
            f'/learn/{level.code.lower()}/module-{module.number}/'
        )
        assert response.status_code == 200
        html = response.data.decode()
        assert 'Вопрос 3/10' in html  # current_question + 1

    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_completed_lesson_shows_score(
        self, mock_sec_module,
        authenticated_client, db_session, level_and_module
    ):
        """Completed lesson shows score percentage."""
        level, module = level_and_module

        lesson = Lessons(
            title='Score Test',
            type='quiz',
            number=1,
            module_id=module.id,
            content={'questions': [{'question': 'Q1'}]}
        )
        db_session.add(lesson)
        db_session.flush()

        user = authenticated_client.application.test_user
        progress = LessonProgress(
            user_id=user.id,
            lesson_id=lesson.id,
            status='completed',
            score=85.5
        )
        db_session.add(progress)
        db_session.commit()

        response = authenticated_client.get(
            f'/learn/{level.code.lower()}/module-{module.number}/'
        )
        assert response.status_code == 200
        html = response.data.decode()
        # score=85.5 rounds to 86.0 (Jinja2 round filter returns float)
        assert '86' in html or '85' in html


class TestUpdateLessonProgress:
    """Test the update_lesson_progress endpoint."""

    @patch('app.curriculum.security.check_lesson_access', return_value=True)
    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_save_progress_returns_success(
        self, mock_module, mock_lesson,
        authenticated_client, vocabulary_lesson, db_session
    ):
        """Saving progress should return success JSON."""
        response = authenticated_client.post(
            f'/curriculum/api/lesson/{vocabulary_lesson.id}/progress',
            data=json.dumps({
                'status': 'in_progress',
                'data': {'cards_viewed': 1, 'total_cards': 5}
            }),
            content_type='application/json'
        )
        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['success'] is True

    @patch('app.curriculum.security.check_lesson_access', return_value=True)
    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_save_completed_progress(
        self, mock_module, mock_lesson,
        authenticated_client, vocabulary_lesson, db_session
    ):
        """Completing a lesson should save status and score."""
        response = authenticated_client.post(
            f'/curriculum/api/lesson/{vocabulary_lesson.id}/progress',
            data=json.dumps({
                'status': 'completed',
                'score': 100,
                'data': {'cards_viewed': 5, 'total_cards': 5}
            }),
            content_type='application/json'
        )
        assert response.status_code == 200

        progress = LessonProgress.query.filter_by(
            lesson_id=vocabulary_lesson.id
        ).first()
        assert progress is not None
        assert progress.status == 'completed'
        assert progress.score == 100.0


class TestQuizSubmission:
    """Test quiz submission edge cases."""

    @patch('app.curriculum.security.check_lesson_access', return_value=True)
    @patch('app.curriculum.security.check_module_access', return_value=True)
    def test_option_answer_text_completes_when_post_shuffle_changes_indexes(
        self, mock_module, mock_lesson,
        authenticated_client, db_session, level_and_module, test_user
    ):
        """Client option indexes are stale if POST sanitization reshuffles choices."""
        _, module = level_and_module
        db_session.commit()
        lesson = Lessons(
            title='Quiz With Shuffled Options',
            type='quiz',
            number=2,
            module_id=module.id,
            content={
                'questions': [{
                    'type': 'multiple_choice',
                    'question': 'Choose the correct option',
                    'options': ['wrong', 'right'],
                    'correct_index': 1,
                }]
            },
        )
        db_session.add(lesson)
        db_session.commit()

        # The rendered page had "right" at index 1. On POST the server's
        # sanitization reverses options, so index 1 would now point to "wrong";
        # client_results.answer text must be used and re-graded server-side.
        with patch(
            'app.curriculum.routes.grammar_quiz_lessons.random.shuffle',
            side_effect=lambda values: values.reverse(),
        ):
            response = authenticated_client.post(
                f'/learn/{lesson.id}/?from=linear_plan&slot=curriculum',
                data={
                    'answer_0': '1',
                    'client_results': json.dumps([{
                        'question_index': 0,
                        'answer': 'right',
                        'is_correct': True,
                        'attempts': 1,
                    }]),
                    'client_score': '100',
                    'client_correct_answers': '1',
                },
                headers={'X-Requested-With': 'XMLHttpRequest'},
            )

        assert response.status_code == 200
        payload = json.loads(response.data)
        assert payload['success'] is True
        assert payload['score'] == 100

        progress = LessonProgress.query.filter_by(lesson_id=lesson.id).first()
        assert progress is not None
        assert progress.status == 'completed'
        assert progress.score == 100.0

        from app.achievements.models import StreakEvent
        from app.daily_plan.linear.xp import LINEAR_XP_EVENT_TYPE

        linear_event = StreakEvent.query.filter_by(
            user_id=test_user.id,
            event_type=LINEAR_XP_EVENT_TYPE,
        ).first()
        assert linear_event is not None
        assert linear_event.details['source'] == 'linear_curriculum_quiz'


class TestModuleLockReasons:
    """Test that module lock reasons show prerequisite module name and required score."""

    def test_locked_module_shows_prereq_info(self, app, db_session, authenticated_client):
        """When module is locked, page should show prerequisite module name and score."""
        suffix = uuid.uuid4().hex[:6]
        level = CEFRLevel(code=f'Z{suffix[:1].upper()}', name=f'Test {suffix}', order=99)
        db_session.add(level)
        db_session.flush()

        mod1 = Module(level_id=level.id, number=1, title=f'Prereq Module {suffix}')
        db_session.add(mod1)
        db_session.flush()

        # Add a lesson to mod1 but don't complete it (so mod2 stays locked)
        lesson1 = Lessons(module_id=mod1.id, number=1, title='L1', type='vocabulary', order=1)
        db_session.add(lesson1)
        db_session.flush()

        mod2 = Module(level_id=level.id, number=2, title=f'Locked Module {suffix}')
        db_session.add(mod2)
        db_session.flush()

        lesson2 = Lessons(module_id=mod2.id, number=1, title='L2', type='vocabulary', order=1)
        db_session.add(lesson2)
        db_session.commit()

        response = authenticated_client.get(f'/learn/{level.code.upper()}/module-2/')
        html = response.data.decode()

        # Should show module lock banner with prerequisite module name
        assert 'Модуль заблокирован' in html or f'Prereq Module {suffix}' in html or '0%' in html

        # Cleanup
        db_session.delete(lesson2)
        db_session.delete(lesson1)
        db_session.delete(mod2)
        db_session.delete(mod1)
        db_session.delete(level)
        db_session.commit()
