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
    for name in (
        *(f'words/{page}.html' for page in (*cabinet_words, *public_words, '_word_profile', '_examples', '_status_badge')),
        *(f'study/{page}.html' for page in study),
    ):
        source = (template_dir / name).read_text()
        assert not STYLE_TAG.search(source), name
        assert not any(INLINE_COLOR.search(value) for _, value in INLINE_STYLE.findall(source)), name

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
    assert 'data-cabinet-reader-theme' in shell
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


def test_theme_is_shared_by_the_cabinet_and_public_layouts() -> None:
    templates = ROOT / 'app/templates'
    for name in ('base.html', 'public_base.html', 'books/reader_base.html'):
        source = (templates / name).read_text()
        assert source.index('cabinet-theme.js') < source.index('design-system.css'), name
    public = (templates / 'public_base.html').read_text()
    assert 'if not current_user.is_authenticated %} data-cabinet-theme-system-only' in public
    menu = (templates / 'account/_menu.html').read_text()
    assert 'cabinet-theme-scope' not in menu

    direct = {'base.html', 'public_base.html', 'lesson_base_template.html', 'books/reader_base.html'}
    # Admin has its own layout. Mail clients render the emails independently of the website.
    pages = {
        file.relative_to(templates).as_posix(): file.read_text()
        for file in templates.rglob('*.html')
        if file.relative_to(templates).parts[0] not in ('admin', 'emails')
    }
    parents = {}
    for name, source in pages.items():
        extends = re.search(r'{%[-\s]*extends\s+(.+?)\s*-?%}', source)
        if extends:
            parents[name] = set(re.findall(r'''["']([^"']+?\.html)["']''', extends[1]))
    inherited = direct.copy()
    while covered := {name for name, bases in parents.items() if bases & inherited} - inherited:
        inherited |= covered
    inherited |= {'errors/403.html', 'errors/404.html', 'errors/500.html'}
    standalone = {name for name, source in pages.items()
                  if name not in inherited and re.search(r'<(?:html|!doctype)\b', source, re.I)}
    # School and Starter share this standalone document and its deliberately isolated CSP.
    assert standalone == {'landing/school_a1_pilot.html'}
    assert not (parents.keys() - inherited)
    partials = {}
    for name, source in pages.items():
        includes = re.findall(r'{%[-\s]*(?:include|import|from)\s+(.+?)\s*-?%}', source)
        partials[name] = set(re.findall(r'''["']([^"']+?\.html)["']''', ' '.join(includes))) & pages.keys()
    while covered := {part for name in inherited for part in partials[name]} - inherited:
        inherited |= covered
    for name in sorted(inherited):
        source = pages[name]
        assert 'cabinet_theme_enabled' not in source, name
        assert not STYLE_TAG.search(source), name
        assert not any(INLINE_COLOR.search(value) for _, value in INLINE_STYLE.findall(source)), name


def test_remaining_site_styles_use_theme_roles() -> None:
    css = ROOT / 'app/static/css'
    styles = [
        'landing/index.css', 'onboarding/placement.css', 'onboarding/wizard.css',
        'race/today.css', 'rehearsal.css', 'errors.css',
        'study/achievements.css', 'study/insights.css', 'study/leaderboard.css',
        'study/plan_calendar.css', 'study/plan_stats.css', 'study/weekly_plan.css',
        'study/writing_history.css', 'study/writing_review.css',
        'words/public_dictionary.css', 'words/public_word.css', 'words/public_contrast.css',
    ]
    files = [css / name for name in styles] + list((css / 'auth').glob('*.css')) + list((css / 'achievements').glob('*.css'))
    for file in files:
        source = _without_comments(file.read_text())
        assert not COLOR_LITERAL.search(source), file.name
        assert not re.search(r'var\(--llt-(?:success|error|hint|info)-solid\b', source), file.name


def test_admin_theme_uses_llt_roles_across_templates_and_assets() -> None:
    admin_templates = ROOT / 'app/templates/admin'
    admin_css = ROOT / 'app/static/css/admin'
    admin_js = ROOT / 'app/static/js/admin'
    literal = re.compile(
        r'(?<![\w-])(?:#|%23)[\da-f]{3,8}(?![\w-])|\b(?:rgb|hsl)a?\(\s*\d', re.I,
    )
    fragments = re.compile(r'''((?:href|id|data-bs-target|aria-controls)=["'])#[a-z][\w-]*(?=["'])''', re.I)

    for path in sorted(admin_templates.rglob('*.html')):
        source = _without_comments(path.read_text())
        assert not STYLE_TAG.search(source), path
        assert not any(INLINE_COLOR.search(value) for _, value in INLINE_STYLE.findall(source)), path
        assert not literal.search(fragments.sub(r'\1', source)), path
        if path.name != 'base.html':
            assert 'cdn.jsdelivr.net/npm/chart.js' not in source, path

    shared_chart_theme = ROOT / 'app/static/js/llt-chart-theme.js'
    for path in sorted((*admin_css.rglob('*.css'), *admin_js.rglob('*.js'), shared_chart_theme)):
        assert not literal.search(_without_comments(path.read_text())), path

    base = (admin_templates / 'base.html').read_text()
    assert base.index('js/cabinet-theme.js') < base.index('rel="stylesheet"')
    assert "theme_choice('admin-theme-choice'" in base
    assert 'css/admin/theme.css' in base and 'js/llt-chart-theme.js' in base
    css = (admin_css / 'theme.css').read_text()
    assert '--bs-body-bg: var(--llt-surface-page)' in css
    assert '--bs-btn-bg: var(--llt-action-primary)' in css
    for status in (403, 404, 500):
        source = (admin_templates / 'errors' / f'{status}.html').read_text()
        assert source.index('js/cabinet-theme.js') < source.index('rel="stylesheet"')
        assert 'css/admin/theme.css' in source


def test_email_layouts_use_only_brand_palette_values() -> None:
    from html import unescape

    palette = set(re.findall(r'#[\da-fA-F]{6}\b', (ROOT / 'docs/design/llt-color-reference.md').read_text()))
    allowed = {color.lower() for color in palette}
    for path in (ROOT / 'app/templates/emails').rglob('*'):
        if path.suffix not in {'.html', '.txt'}:
            continue
        colors = {value.lower() for value in COLOR_LITERAL.findall(unescape(path.read_text()))}
        assert colors <= allowed, f'{path.name}: {colors - allowed}'
