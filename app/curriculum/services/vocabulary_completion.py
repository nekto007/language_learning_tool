"""Confirmed result for the vocabulary lesson screen."""
from datetime import UTC, datetime

from flask import url_for
from marshmallow import ValidationError

from app.auth.models import User
from app.curriculum.models import LessonProgress, Lessons
from app.curriculum.security import check_lesson_access
from app.curriculum.service import get_next_lesson
from app.curriculum.services.progress_service import _lock_lesson_progress_writer
from app.curriculum.services.vocabulary_enrollment import dictionary_words, enroll_vocabulary, vocabulary_items
from app.srs.constants import STATUS_LEARNING, STATUS_REVIEW
from app.study.models import QuizDeck, UserWord
from app.utils.db import db
from app.words.translations import BASE_LOCALE, learner_word_locale

RECEIPT_FIELD = '_vocabulary_completion'


def _current_deck_metrics(user_id: int, lesson: Lessons) -> dict[str, int] | None:
    """Count active SRS records for distinct words in the current lesson."""
    try:
        items = vocabulary_items(lesson)
    except ValidationError:
        return None

    terms = {
        (item.get('english') or item.get('word') or item.get('front') or '').strip().lower()
        for item in items
    } - {''}
    if not terms:
        return None

    words = dictionary_words(sorted(terms))
    statuses = [
        status for status, in db.session.query(UserWord.status).filter(
            UserWord.user_id == user_id,
            UserWord.word_id.in_([word.id for word in words.values()]),
            UserWord.srs_excluded.is_(False),
        )
    ] if words else []
    return {
        'total': len(statuses),
        'review': statuses.count(STATUS_REVIEW) + statuses.count('mastered'),
        'learning': statuses.count(STATUS_LEARNING),
    }


def completion_result(
    user_id: int, lesson: Lessons, progress: LessonProgress, *,
    from_param: str | None = None, slot_param: str | None = None,
) -> dict:
    """Read an owned completed result, with current links and legacy fallback."""
    data = progress.data if isinstance(progress.data, dict) else {}
    saved = data.get(RECEIPT_FIELD) or {}
    stats = saved.get('stats')
    current = _current_deck_metrics(user_id, lesson) if saved.get('word_groups') is None else None
    user = db.session.get(User, user_id, populate_existing=True)
    if learner_word_locale(user_id) != BASE_LOCALE:
        study_url = url_for('study.cards')
    else:
        deck = db.session.get(QuizDeck, user.default_study_deck_id) if user.default_study_deck_id else None
        study_url = (url_for('study.cards_deck', deck_id=deck.id) if deck and deck.user_id == user_id
                     else url_for('study.index'))
    module = lesson.module
    next_lesson = get_next_lesson(lesson.id)

    can_open_next = next_lesson is not None and check_lesson_access(next_lesson.id)

    from app.daily_plan.linear.lesson_context import build_lesson_context

    plan = build_lesson_context(
        user_id, db, current_lesson_id=lesson.id, from_param=from_param, slot_param=slot_param,
        require_current_lesson=True, course_completion=True,
    )
    return {
        'version': 1,
        'kind': 'vocabulary',
        'lesson_id': lesson.id,
        'stats': stats,
        'xp_awarded': saved.get('xp_awarded'),
        'current_deck_metrics': current,
        'daily_plan': plan.to_dict() if plan.is_daily_plan else None,
        'next_lesson_title': next_lesson.title if can_open_next else None,
        'next_lesson_number': next_lesson.number if can_open_next else None,
        'links': {
            'deck': study_url,
            'next_lesson': url_for('learn.lesson_by_id', lesson_id=next_lesson.id)
            if can_open_next else None,
            'module': url_for('learn.learn_by_module', level_code=module.level.code.lower(),
                              module_number=module.number) if module and module.level else url_for('learn.learn_index'),
        },
    }


def finish_vocabulary(user_id: int, lesson: Lessons, body: dict) -> tuple[LessonProgress, bool]:
    """Commit the first result, deck schedule and optional course XP together."""
    from app.daily_plan.linear.xp import maybe_award_curriculum_xp

    lesson = _lock_lesson_progress_writer(user_id, lesson.id)
    progress = (LessonProgress.query.filter_by(user_id=user_id, lesson_id=lesson.id)
                .populate_existing().first())
    if progress is not None and progress.status == 'completed':
        return progress, False

    if not isinstance(body, dict):
        raise ValueError('invalid_vocabulary_completion')
    items = vocabulary_items(lesson)
    total = sum(bool((item.get('english') or item.get('word') or item.get('front') or '').strip()) for item in items)
    presented = body.get('presented')
    flipped = body.get('flipped')
    if (not total or not isinstance(presented, list) or any(type(i) is not int for i in presented)
            or presented != list(range(total)) or not isinstance(flipped, list)
            or any(type(i) is not int or not 0 <= i < total for i in flipped)):
        raise ValueError('incomplete_vocabulary_lesson')

    stats, groups = enroll_vocabulary(user_id, lesson, body.get('vocabulary_choices'))
    now = datetime.now(UTC)
    if progress is None:
        progress = LessonProgress(user_id=user_id, lesson_id=lesson.id, started_at=now)
        db.session.add(progress)
    progress.status = 'completed'
    progress.record_score(100)
    progress.last_activity = now
    progress.completed_at = now
    xp = 0
    try:
        with db.session.begin_nested():
            award = maybe_award_curriculum_xp(user_id, lesson, db_session=db, score=100)
            xp = award.xp_awarded if award else 0
    except Exception:
        from flask import current_app

        xp = 0
        current_app.logger.exception('Vocabulary XP failed for lesson %s', lesson.id)
    progress.data = {
        **(progress.data if isinstance(progress.data, dict) else {}),
        'cards_viewed': total, 'total_cards': total, 'card_index': total - 1,
        'presented': presented, 'flipped': sorted(set(flipped)), 'flipped_count': len(set(flipped)),
        'vocabulary_choices': body['vocabulary_choices'],
        RECEIPT_FIELD: {'stats': stats, 'xp_awarded': xp, 'word_groups': groups},
    }
    db.session.commit()
    return progress, True
