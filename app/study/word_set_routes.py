"""Learner-facing routes for curated themed word sets.

This section replaces the old topics listing. That page rendered every row of
`topics` — thousands, nearly all of them single-word machine-generated labels —
and counted each group with its own query, so it could not be used. Sets are
the curated, browsable subset; the topics data itself is untouched and still
serves the admin side and the deck "add from topic" API.

«Живой английский» sets (D46) are not browsable: the daily plan is the only
way in (owner decision 17.12.2026). Their pages answer 404 to a learner
unless the plan offers that unit today or the learner finished it today —
see ``living_english_set_accessible``. Admins keep full access.
"""
from flask import abort, flash, jsonify, redirect, render_template, request, url_for
from flask_babel import gettext
from flask_login import current_user, login_required

from app.modules.decorators import module_required
from app.study.blueprint import study
from app.study.models import LIVING_ENGLISH_COURSE
from app.study.services import WordSetService
from app.study.services.word_set_service import localized_set, set_locales_for
from app.utils.db import db


def learner_visible_set(slug: str):
    """The set the current user may open at ``slug``, or None (answer 404).

    Drafts are visible to admins only. A Living English set is visible to an
    admin, or to a learner whose plan offers it today or who finished it
    today.
    """
    is_admin = bool(getattr(current_user, 'is_admin', False))
    word_set = WordSetService.get_set(slug, include_unpublished=is_admin)
    if word_set is None or is_admin:
        return word_set
    if word_set.course == LIVING_ENGLISH_COURSE:
        from app.study.services.living_english import living_english_set_accessible

        if not living_english_set_accessible(current_user.id, word_set, db):
            return None
    return word_set


@study.route('/sets')
@login_required
@module_required('study')
def word_sets():
    """Grid of published general sets with the user's best score on each.

    Companion-course sets are not listed: «Живой английский» is reached only
    through the daily plan.
    """
    entries = WordSetService.list_published(current_user.id, course=None)
    return render_template('study/word_sets.html', entries=entries)


@study.route('/sets/<slug>')
@login_required
@module_required('study')
def word_set_detail(slug):
    """One set: its words, the user's progress, and the quiz entry point."""
    word_set = learner_visible_set(slug)
    if word_set is None:
        abort(404)

    locales = set_locales_for(word_set, current_user.id)
    view = localized_set(word_set, locales)
    if not (view.name or '').strip():
        view.name = word_set.name
    words = WordSetService.get_words(word_set.id, locales)
    progress = WordSetService.get_progress(current_user.id, word_set.id)
    notes = WordSetService.get_entry_notes(word_set.id, locales)

    return render_template(
        'study/word_set_detail.html',
        word_set=view,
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
    # Same visibility rule as the pages that render this button — an admin
    # previewing a draft otherwise sees a button that 404s.
    word_set = learner_visible_set(slug)
    if word_set is None:
        abort(404)

    added = WordSetService.add_to_study(word_set.id, current_user.id)

    if added:
        message = gettext('Добавлено в изучение: %(count)s', count=added)
        flash(message, 'success')
    else:
        message = gettext('Всё из этого набора уже в вашем списке')
        flash(message, 'info')

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'success': True, 'added_count': added, 'message': message})

    return redirect(url_for('study.word_set_detail', slug=slug))
