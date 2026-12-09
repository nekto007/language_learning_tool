"""Keep migrated site surfaces on the cabinet's semantic palette."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DESIGN_SYSTEM = ROOT / 'app/static/css/design-system.css'
CSS_PHASE_1 = (
    'app/static/css/learning-journey.css',
    'app/static/css/books/plan_excerpt.css',
    'app/static/css/onboarding/study-start.css',
    'app/static/css/components/feedback_widget.css',
)
TEMPLATES_PHASE_1 = (
    'base.html', 'account/_layout.html', 'account/_menu.html', 'account/_navigation.html',
    'components/_feedback_widget.html', 'components/_daily_plan_progress.html',
    'components/_study_start.html', 'components/_today_sidebar.html',
    'components/_today_header.html', 'components/_learning_journey.html',
    'components/_placement_invitation.html', 'components/_fox_day_complete.html',
    'partials/_weekly_report.html', 'partials/unified_daily_plan.html',
    'words/dashboard_unified.html',
)
MIGRATED_PREFIXES = (
    'acct-', 'cabinet-', 'navbar', 'bottom-nav', 'xp-bar', 'toast', 'skeleton',
    'feedback-fab', 'feedback-popup', 'feedback-modal', 'feedback-cat',
    'dash-', 'dashboard-', 'daily-plan', 'plan-item', 'plan-time-', 'plan-intensity',
    'plan-celebration', 'plan-paused-banner', 'plan-excerpt', 'linear-', 'dp-bar', 'today-', 'fox-complete',
    'learning-journey', 'study-start', 'placement-invitation', 'weekly-report',
)
MIGRATED_EXACT = {
    'alert', 'alert-success', 'alert-danger', 'alert-warning', 'alert-info',
    'alert-primary', 'alert-permanent', 'skip-to-content',
}
COLOR_LITERAL = re.compile(r'#[\da-f]{3,8}\b|\brgba?\(\s*\d', re.I)
STYLE_TAG = re.compile(r'<style(?:\s|>)', re.I)
INLINE_STYLE = re.compile(r'''\bstyle\s*=\s*(["'])(.*?)\1''', re.I | re.S)
INLINE_COLOR = re.compile(
    r'(?:^|;)\s*(?:color|background(?:-color|-image)?|[\w-]+-color|border|outline|fill|stroke|box-shadow)\s*:',
    re.I,
)


def _without_comments(source: str) -> str:
    return re.sub(r'/\*.*?\*/', '', source, flags=re.S)


def test_migrated_css_uses_tokens_outside_brand_definitions() -> None:
    source = DESIGN_SYSTEM.read_text()
    css = _without_comments(source[source.index('/* === End brand tokens === */'):])
    for match in re.finditer(r'([^{}]+)\{([^{}]*)\}', css):
        selector, declarations = match.groups()
        classes = re.findall(r'\.([a-z][\w-]*)', selector)
        if '#daily-plan-bar' in selector or any(
            name in MIGRATED_EXACT or name.startswith(MIGRATED_PREFIXES) for name in classes
        ):
            assert not COLOR_LITERAL.search(declarations), selector.strip()

    _, cabinet = source.split('/* === Cabinet brand integration === */', 1)
    assert not COLOR_LITERAL.search(_without_comments(cabinet))

    for path in CSS_PHASE_1:
        assert not COLOR_LITERAL.search(_without_comments((ROOT / path).read_text())), path


def test_migrated_templates_have_no_inline_colors_or_style_blocks() -> None:
    for name in TEMPLATES_PHASE_1:
        template = (ROOT / 'app/templates' / name).read_text()
        assert not STYLE_TAG.search(template), name
        assert not any(INLINE_COLOR.search(value) for _, value in INLINE_STYLE.findall(template)), name


def test_solid_white_text_does_not_use_legacy_scales() -> None:
    css = _without_comments(DESIGN_SYSTEM.read_text())
    legacy_fill = re.compile(
        r'(?:^|;)\s*background(?:-color)?\s*:[^;]*'
        r'var\(--(?:(?:primary|success|danger|warning|info)-5\d{2}|gray-[789]\d{2})\)'
    )
    white_text = re.compile(
        r'(?:^|;)\s*color\s*:\s*(?:white|#fff(?:fff)?|var\(--text-inverse\))(?=\s*[;!]|\s*$)',
        re.I,
    )
    for selector, declarations in re.findall(r'([^{}]+)\{([^{}]*)\}', css):
        assert not (legacy_fill.search(declarations) and white_text.search(declarations)), selector.strip()


def test_srs_surfaces_use_semantic_colors() -> None:
    pages = (
        'index', 'cards', 'deck_create', 'deck_edit', 'deck_settings', 'quiz', 'quiz_deck_select',
        'quiz_shared_public', 'matching', 'difficult_words', 'difficult_words_practice', 'word_sets', 'word_set_detail',
    )
    template_dir = ROOT / 'app/templates'
    for name in (
        *(f'study/{page}.html' for page in pages),
        'curriculum/lessons/card.html', 'curriculum/book_courses/lessons/vocabulary.html',
        'components/_flashcard_session.html', 'components/_card_result.html', 'partials/telegram_banner.html',
    ):
        source = (template_dir / name).read_text()
        assert not STYLE_TAG.search(source), name
        assert not any(INLINE_COLOR.search(value) for _, value in INLINE_STYLE.findall(source)), name
    for name in (
        'flashcard-session.css', 'lessons/card.css',
        *(f'study/{page}.css' for page in (
            'index', 'deck_create', 'deck_edit', 'deck_settings', 'quiz', 'quiz_deck_select',
            'quiz_shared_public', 'matching', 'difficult_words',
        )),
    ):
        css = _without_comments((ROOT / 'app/static/css' / name).read_text())
        assert not COLOR_LITERAL.search(css), name
        assert not re.search(r':\s*(?:white|black)\s*;', css, re.I), name
    word_sets = DESIGN_SYSTEM.read_text().split('/* === Word sets', 1)[1].split('/* Reading lesson:', 1)[0]
    assert not COLOR_LITERAL.search(word_sets)
    study_hero = DESIGN_SYSTEM.read_text().split('/* /study/ hero', 1)[1].split('.dash-hero-banner__cta', 1)[0]
    assert not COLOR_LITERAL.search(study_hero)


def test_vocabulary_surfaces_use_semantic_colors() -> None:
    cabinet_words = ('list_optimized', 'details_optimized', 'reader_vocabulary')
    public_words = ('public_dictionary', 'public_word', 'public_contrast')
    study = ('collections', 'collections_details', 'topic_details', 'custom_list', 'vocab_map')
    literal = re.compile(r'#[\da-f]{3,8}\b|%23[\da-f]{3,8}\b|\brgba?\(\s*\d|:\s*(?:white|black)\s*;', re.I)
    template_dir = ROOT / 'app/templates'
    themed = {f'words/{page}.html' for page in cabinet_words} | {f'study/{page}.html' for page in study}
    for name in (
        *(f'words/{page}.html' for page in (*cabinet_words, *public_words, '_word_profile', '_examples', '_status_badge')),
        *(f'study/{page}.html' for page in study),
    ):
        source = (template_dir / name).read_text()
        assert not STYLE_TAG.search(source), name
        assert not any(INLINE_COLOR.search(value) for _, value in INLINE_STYLE.findall(source)), name
        assert ('cabinet_theme_enabled = true' in source) == (name in themed), name

    for name in (
        *(f'css/words/{page}.css' for page in (*cabinet_words[:2], *public_words, 'word_profile')),
        *(f'css/study/{page}.css' for page in study),
        *(f'js/study/{page}.js' for page in study[:3]),
    ):
        source = (ROOT / 'app/static' / name).read_text()
        assert not literal.search(_without_comments(source)), name

    vocabulary = DESIGN_SYSTEM.read_text().split('/* === Vocabulary status and frequency === */', 1)[1]
    assert not literal.search(_without_comments(vocabulary))


def test_grammar_lab_uses_semantic_colors() -> None:
    templates = ROOT / 'app/templates/grammar_lab'
    literal = re.compile(r'#[\da-f]{3,8}\b|%23[\da-f]{3,8}\b|\brgba?\(\s*\d|:\s*(?:white|black)\s*;', re.I)
    for template in sorted(templates.glob('*.html')):
        source = template.read_text()
        assert not STYLE_TAG.search(source), template.name
        assert not any(INLINE_COLOR.search(value) for _, value in INLINE_STYLE.findall(source)), template.name
        if template.name.startswith('_'):
            continue
        assert 'css/grammar/shared.css' in source, template.name
        expected_flag = (
            'current_user.is_authenticated' if 'else "public_base.html"' in source else 'true'
        )
        assert f'cabinet_theme_enabled = {expected_flag}' in source, template.name

    for directory, extension in [('css', 'css'), ('js', 'js')]:
        for source_file in (ROOT / 'app/static' / directory / 'grammar').glob(f'*.{extension}'):
            source = _without_comments(source_file.read_text())
            assert not literal.search(source), source_file.name
            assert not any(INLINE_COLOR.search(value) for _, value in INLINE_STYLE.findall(source)), source_file.name


def test_books_and_reader_use_semantic_colors() -> None:
    templates = ROOT / 'app/templates'
    books = (
        'list', 'list_optimized', 'details', 'details_optimized', 'read_selection',
        'words', 'words_optimized', 'reader_base', 'reader_simple',
        '_access_label', '_chapter_label', '_course_catalog_link', '_short_reading_card',
    )
    for template in (
        *(templates / 'books' / f'{name}.html' for name in books),
        *(templates / 'curriculum/book_courses').rglob('*.html'),
    ):
        source = template.read_text()
        assert not STYLE_TAG.search(source), template.name
        assert not any(INLINE_COLOR.search(value) for _, value in INLINE_STYLE.findall(source)), template.name
        if template.stem in ('reader_base', '_lesson_base') or (
            not template.name.startswith('_')
            and template.parent.name != 'lessons'
            and template.stem != 'reader_simple'
        ):
            assert 'cabinet_theme_enabled = true' in source, template.name

    css_path = ROOT / 'app/static/css'
    literal = re.compile(r'#[\da-f]{3,8}\b|%23[\da-f]{3,8}\b|\brgba?\(\s*\d|:\s*(?:white|black)\s*;', re.I)
    for css in (
        *(file for file in (css_path / 'books').glob('*.css') if not file.name.startswith('edit_')),
        *(css_path / 'curriculum').glob('bc_*.css'),
        *(css_path / 'lessons').glob('bc_*.css'),
    ):
        assert not literal.search(_without_comments(css.read_text())), css.name

    design = DESIGN_SYSTEM.read_text()
    for start, end in (
        ('Book Details Components', 'Study Welcome Hero'),
        ('Reading Interface (Books)', 'Book Cover Styles'),
    ):
        section = design.split(start, 1)[1].split(end, 1)[0]
        for declarations in re.findall(r'\{([^{}]*)\}', _without_comments(section)):
            assert not literal.search(declarations), declarations.strip()


def test_reader_shell_uses_cabinet_theme_and_keeps_reader_measure() -> None:
    shell = (ROOT / 'app/templates/books/reader_base.html').read_text()
    assert shell.index('cabinet-theme.js') < shell.index('design-system.css')
    assert 'data-cabinet-theme-enabled data-cabinet-reader-theme' in shell
    css = (ROOT / 'app/static/css/books/reader_simple.css').read_text()
    assert '--reader-measure: 56ch;' in css
    assert '--reader-leading: var(--llt-type-body-leading);' in css


def test_course_catalogue_and_lessons_use_semantic_roles() -> None:
    templates = ROOT / 'app/templates'
    curriculum = templates / 'curriculum'
    lesson_base = templates / 'lesson_base_template.html'
    private = (
        *(p for p in curriculum.glob('*.html') if not p.stem.startswith('public_')),
        *(p for p in (curriculum / 'lessons').glob('*.html') if '{% extends "base.html" %}' in p.read_text() or "{% extends 'base.html' %}" in p.read_text()),
        lesson_base,
    )
    for template in (*private, *curriculum.glob('public_*.html'), *(curriculum / 'lessons').glob('*.html')):
        source = template.read_text()
        assert not STYLE_TAG.search(source), template.name
        assert not any(INLINE_COLOR.search(value) for _, value in INLINE_STYLE.findall(source)), template.name
        if template in private:
            assert '{% set cabinet_theme_enabled = true %}' in source, template.name
        else:
            assert 'cabinet_theme_enabled' not in source, template.name

    css_path = ROOT / 'app/static/css'
    for family in ('curriculum', 'lessons'):
        for file in (css_path / family).glob('*.css'):
            if not file.name.startswith('bc_'):
                source = _without_comments(file.read_text())
                assert not COLOR_LITERAL.search(source), file.name
                assert not re.search(r'var\(--llt-(?:success|error|hint|info)-solid\b', source), file.name

    vocabulary = (css_path / 'lessons/vocabulary.css').read_text()
    assert '--v-accent: var(--llt-info-text);' in vocabulary
    assert '--v-tint: var(--llt-info-bg);' in vocabulary
    assert '--v-action: var(--llt-action-primary);' in vocabulary
