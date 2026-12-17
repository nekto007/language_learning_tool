"""Learner-facing routes for curated themed word sets.

This section replaces the old topics listing. That page rendered every row of
`topics` — thousands, nearly all of them single-word machine-generated labels —
and counted each group with its own query, so it could not be used. Sets are
the curated, browsable subset; the topics data itself is untouched and still
serves the admin side and the deck "add from topic" API.
"""
from flask import abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from app.modules.decorators import module_required
from app.study.blueprint import study
from app.study.models import LIVING_ENGLISH_COURSE
from app.study.services import WordSetService
from app.utils.db import db

# Values of ``?course=`` on /study/sets. Anything else shows every section.
_COURSE_FILTERS = ('general', LIVING_ENGLISH_COURSE)


@study.route('/sets')
@login_required
@module_required('study')
def word_sets():
    """Grid of published sets with the user's best score on each.

    The general catalogue and «Живой английский» (D46) are separate sections;
    ``?course=general|living_english`` narrows the page to one of them. The
    companion section opens at module A2.05 of the main course — before that
    it shows when it opens instead of its cards. Admins always see it.
    """
    entries = WordSetService.list_published(current_user.id)
    general = [entry for entry in entries if entry['set'].course is None]
    living = [entry for entry in entries if entry['set'].course == LIVING_ENGLISH_COURSE]

    course_filter = request.args.get('course')
    if course_filter not in _COURSE_FILTERS:
        course_filter = None

    living_unlocked = False
    if living:
        if getattr(current_user, 'is_admin', False):
            living_unlocked = True
        else:
            from app.study.services.living_english import living_english_unlocked

            living_unlocked = living_english_unlocked(current_user.id, db)

    return render_template(
        'study/word_sets.html',
        entries=general,
        living_entries=living,
        living_unlocked=living_unlocked,
        course_filter=course_filter,
    )


@study.route('/sets/<slug>')
@login_required
@module_required('study')
def word_set_detail(slug):
    """One set: its words, the user's progress, and the quiz entry point."""
    is_admin = bool(getattr(current_user, 'is_admin', False))
    word_set = WordSetService.get_set(slug, include_unpublished=is_admin)
    if word_set is None:
        abort(404)

    words = WordSetService.get_words(word_set.id)
    progress = WordSetService.get_progress(current_user.id, word_set.id)
    notes = WordSetService.get_entry_notes(word_set.id)

    return render_template(
        'study/word_set_detail.html',
        word_set=word_set,
        words=words,
        progress=progress,
        notes=notes,
        is_living_english=word_set.course == LIVING_ENGLISH_COURSE,
    )


@study.route('/sets/<slug>/add', methods=['POST'])
@login_required
@module_required('study')
def add_word_set(slug):
    """Add every word of a set to the study list."""
    # Same visibility rule as the detail page that renders this button — an
    # admin previewing a draft otherwise sees a button that 404s.
    is_admin = bool(getattr(current_user, 'is_admin', False))
    word_set = WordSetService.get_set(slug, include_unpublished=is_admin)
    if word_set is None:
        abort(404)

    added = WordSetService.add_to_study(word_set.id, current_user.id)

    if added:
        message = f'{added} слов из набора «{word_set.name}» добавлено в изучение'
        flash(message, 'success')
    else:
        message = 'Все слова из этого набора уже в вашем списке'
        flash(message, 'info')

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'success': True, 'added_count': added, 'message': message})

    return redirect(url_for('study.word_set_detail', slug=slug))
