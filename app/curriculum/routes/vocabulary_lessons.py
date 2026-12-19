# app/curriculum/routes/vocabulary_lessons.py

import logging
import random
from pathlib import Path

import bleach
from flask_babel import gettext
from flask import Response, current_app, abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from marshmallow import ValidationError
from sqlalchemy.orm import joinedload

from app.curriculum.lesson_preview import is_admin_lesson_preview
from app.curriculum.localizations import BASE_LOCALE, learner_lesson, lesson_locale
from app.curriculum.models import (
    LessonProgress,
    Lessons,
    Module,
    VocabAnnotation,
    WordCollocation,
    save_annotation,
)
from app.curriculum.constants import PASSING_SCORE_DEFAULT
from app.curriculum.order_punctuation import legacy_order_display
from app.curriculum.reading_passage import reading_passage
from app.curriculum.routes.lessons import (
    _process_reading_submission,
    clear_lesson_retry,
    is_lesson_retry_requested,
    learner_page_progress,
    lessons_bp,
    maybe_reset_lesson_progress,
    retry_display_progress,
)
from app.curriculum.security import require_lesson_access, sanitize_html
from app.curriculum.service import get_next_lesson
from app.curriculum.services.progress_service import ProgressService
from app.curriculum.validators import LessonContentValidator
from app.curriculum.services.vocabulary_enrollment import dictionary_words, studied_words
from app.study.models import UserWord
from app.utils.audio import parse_audio_filename
from app.curriculum.card_service import get_audio_filename
from app.utils.db import db
from app.words.models import CollectionWords

logger = logging.getLogger(__name__)


_NULL_LIKE_STRINGS = frozenset({'', 'null', 'none', 'n/a', 'na', '-'})


def _clean_word_list(values) -> list[str]:
    """Drop ``None``, blank, and literal "null"/"none" string entries.

    CSV imports and bot scrapers occasionally save the string ``"null"`` into
    JSON list columns (synonyms / antonyms). Without this filter the card
    template renders ``Антонимы: null`` because ``["null"] | join(', ')`` is
    a perfectly valid Jinja expression that yields the literal word.
    """
    if not values:
        return []
    cleaned: list[str] = []
    for v in values:
        if v is None:
            continue
        text = str(v).strip()
        if not text or text.lower() in _NULL_LIKE_STRINGS:
            continue
        cleaned.append(text)
    return cleaned


def _load_annotations(user_id: int, word_ids: list[int]) -> dict[int, str]:
    """Return {word_id: note} for all annotated words in word_ids for user."""
    if not word_ids:
        return {}
    rows = (
        db.session.query(VocabAnnotation)
        .filter(
            VocabAnnotation.user_id == user_id,
            VocabAnnotation.word_id.in_(word_ids),
        )
        .all()
    )
    return {row.word_id: row.note for row in rows}


# =============================================================================
# RENDER FUNCTIONS - called from main.py without redirects
# =============================================================================

# Lesson audit item 9 (2026-09-05): vocabulary deck UX. The Cyrillic
# transliteration ("крос зэ рубикэн") is authored for every word; on B2+ it
# only cements wrong phonetics, so it is shown by level: always on A0-A2,
# on B1 only where the word has no IPA, never above. Auto-play of the word
# clip defaults on for A1-A2; the learner's explicit choice lives in the browser.
_TRANSLIT_ALWAYS_LEVELS = frozenset({'A0', 'A1', 'A2'})
_TRANSLIT_FALLBACK_LEVELS = frozenset({'B1'})
_AUTOPLAY_DEFAULT_LEVELS = frozenset({'A1', 'A2'})  # owner decision: A1-A2 only


def _vocab_level_code(lesson) -> str:
    """CEFR code of the lesson's module ('' when the relationship is missing)."""
    level = getattr(getattr(lesson, 'module', None), 'level', None)
    return str(getattr(level, 'code', '') or '').upper()


def _transliteration_mode(level_code: str) -> str:
    """'always' (A0-A2 and unknown), 'fallback' (B1: only without IPA), 'never' (B2+)."""
    code = (level_code or '').upper()
    if not code or code in _TRANSLIT_ALWAYS_LEVELS:
        return 'always'
    if code in _TRANSLIT_FALLBACK_LEVELS:
        return 'fallback'
    return 'never'


def _autoplay_default(level_code: str) -> bool:
    return (level_code or '').upper() in _AUTOPLAY_DEFAULT_LEVELS


def _vocabulary_audio(item: dict, word: CollectionWords | None = None) -> str | None:
    from app.api.native_content import media_url

    english = item.get('english') or item.get('front') or item.get('word') or ''
    if len(english.split()) >= 2 and (source := media_url(item.get('audio_url'))):
        return source
    audio_dir = Path(current_app.static_folder) / 'audio'
    for name in (get_audio_filename(word), parse_audio_filename(item.get('audio'))):
        if name and Path(name).name == name and (audio_dir / name).is_file():
            return name
    return None


def vocabulary_word_list(cleaned_content: dict | list) -> list:
    """The authored word list a vocabulary/flashcards lesson shows, in display order."""
    if isinstance(cleaned_content, dict):
        return cleaned_content.get(
            'words', cleaned_content.get('items', cleaned_content.get('cards', cleaned_content.get('vocabulary', [])))
        )
    return cleaned_content


def vocabulary_english_terms(word_list: list) -> list[str]:
    """Lower-cased English terms the lesson looks up in the dictionary."""
    terms = []
    for word_data in word_list:
        english_word = word_data.get('english', word_data.get('word', word_data.get('front', '')))
        if english_word:
            terms.append(english_word.strip().lower())
    return terms


def vocabulary_lesson_audio_items(lesson: Lessons) -> list[dict]:
    """Items a learner sees in a vocabulary/flashcards lesson, with the audio they would play.

    Uses the renderer's own resolution (`vocabulary_word_list`, `dictionary_words`
    and `_vocabulary_audio`), so ``playable`` is the learner's answer, not a copy of it.
    """
    from app.curriculum.routes.card_lessons import authored_audio_playable

    try:
        is_valid, _, cleaned_content = LessonContentValidator.validate('vocabulary', lesson.content)
    except ValidationError:
        return []
    if not is_valid:
        return []
    word_list = vocabulary_word_list(cleaned_content)
    db_words = dictionary_words(vocabulary_english_terms(word_list))
    items = []
    for word_data in word_list:
        english = word_data.get('english', word_data.get('word', word_data.get('front', '')))
        if not english:
            continue
        word = db_words.get(english.strip().lower())
        audio = _vocabulary_audio(word_data, word)
        items.append({
            'english': english.strip(),
            'russian': _lesson_russian(word_data, word if lesson_locale(lesson) == BASE_LOCALE else None),
            'word': word,
            'playable': authored_audio_playable(audio),
            'declared': any(word_data.get(key) for key in ('audio_url', 'audio_file', 'audio')),
        })
    return items


def _lesson_russian(word_data: dict, word=None) -> str:
    """A shared dictionary headword cannot identify the lesson's intended sense."""
    for key in ('russian', 'translation', 'back'):
        value = word_data.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return (getattr(word, 'russian_word', None) or '') if word is not None else ''


def _is_index(value, total: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < total


def _vocabulary_resume_state(progress, total_cards: int) -> dict | None:
    """Card position saved mid-lesson by the deck's snapshot; None when unusable.

    Only ``in_progress`` rows resume (a completed deck opens from the first
    card, ``not_started`` has nothing to resume). A snapshot taken against a
    deck of a different size is stale: its indices point at other words. The
    current card must itself have been presented; otherwise the last presented
    card wins. Flipped cards ride along (only when any) so the final
    ``flipped_count`` survives a reload.
    """
    if progress is None or getattr(progress, 'status', None) != 'in_progress':
        return None
    data = progress.data if isinstance(getattr(progress, 'data', None), dict) else {}
    presented_raw = data.get('presented')
    if not isinstance(presented_raw, list):
        return None
    saved_total = data.get('total_cards')
    if saved_total is not None and saved_total != total_cards:
        return None
    presented = sorted({i for i in presented_raw if _is_index(i, total_cards)})
    if not presented:
        return None
    index = data.get('card_index')
    if not (_is_index(index, total_cards) and index in presented):
        index = presented[-1]
    state: dict = {'index': index, 'presented': presented}
    flipped_raw = data.get('flipped')
    if isinstance(flipped_raw, list):
        flipped = sorted({i for i in flipped_raw if _is_index(i, total_cards)})
        if flipped:
            state['flipped'] = flipped
    return state


def _vocabulary_display_context(lesson, progress, words: list) -> dict:
    """Render-only extras for vocabulary.html shared by both vocabulary handlers."""
    level_code = _vocab_level_code(lesson)
    return {
        'transliteration_mode': _transliteration_mode(level_code),
        'autoplay_default': _autoplay_default(level_code),
        'resume_state': _vocabulary_resume_state(progress, len(words)),
    }


def _render_completed_vocabulary(lesson: Lessons, progress: LessonProgress) -> str:
    from app.curriculum.services.vocabulary_completion import completion_result

    return render_template(
        'curriculum/lessons/vocabulary.html', lesson=lesson, progress=progress,
        saved_vocabulary_result=completion_result(
            current_user.id, lesson, progress,
            from_param=request.args.get('from', ''), slot_param=request.args.get('slot', ''),
        ),
        words=[], resume_state=None,
    )


def render_vocabulary_lesson(lesson):
    """Рендер vocabulary урока"""
    if lesson.type not in ['vocabulary', 'flashcards']:
        abort(400, "This is not a vocabulary lesson")

    progress = learner_page_progress(lesson.id)

    display_progress = retry_display_progress(progress)
    if display_progress and display_progress.status == 'completed':
        return _render_completed_vocabulary(lesson, progress)
    words = []
    russian_lesson = lesson_locale(lesson) == BASE_LOCALE

    try:
        is_valid, error_msg, cleaned_content = LessonContentValidator.validate(
            'vocabulary', lesson.content
        )
    except ValidationError as e:
        error_msg = str(e.messages)
        logger.error(f"Invalid vocabulary content for lesson {lesson.id}: {error_msg}")
        flash(gettext('Ошибка в содержимом урока'), 'error')
        return redirect('/learn/')

    if not is_valid:
        logger.error(f"Invalid vocabulary content for lesson {lesson.id}: {error_msg}")
        flash(gettext('Ошибка в содержимом урока'), 'error')
        return redirect('/learn/')

    word_list = vocabulary_word_list(cleaned_content)
    db_words = dictionary_words(vocabulary_english_terms(word_list))

    user_words_dict = {}
    db_word_ids = [w.id for w in db_words.values()]
    if current_user.is_authenticated and db_words:
        user_words = UserWord.query.filter(
            UserWord.user_id == current_user.id,
            UserWord.word_id.in_(db_word_ids)
        ).all()
        user_words_dict = {uw.word_id: uw for uw in user_words}

    studied = studied_words(current_user.id, db_word_ids)
    annotations = _load_annotations(current_user.id, db_word_ids)
    collocations_by_word: dict[int, list] = {}
    cultural_notes_by_word: dict[int, list] = {}
    if db_word_ids:
        for row in WordCollocation.query.filter(
            WordCollocation.word_id.in_(db_word_ids)
        ).order_by(WordCollocation.id).all():
            collocations_by_word.setdefault(row.word_id, []).append(row)
        from app.curriculum.models import CulturalNote as _CulturalNote
        for row in _CulturalNote.query.filter(_CulturalNote.word_id.in_(db_word_ids)).order_by(_CulturalNote.id).all():
            cultural_notes_by_word.setdefault(row.word_id, []).append(row)

    for idx, word_data in enumerate(word_list):
        english_word = word_data.get('english', word_data.get('word', word_data.get('front', '')))
        if english_word:
            word = db_words.get(english_word.strip().lower())

            if word:
                user_word = user_words_dict.get(word.id)
                collocations = collocations_by_word.get(word.id, []) if russian_lesson else []
                cultural_notes = cultural_notes_by_word.get(word.id, []) if russian_lesson else []
                word_dict = {
                    'id': word.id,
                    'studied': word.id in studied,
                    'term_key': english_word.strip().lower(),
                    'english': sanitize_html(word.english_word),
                    'russian': sanitize_html(_lesson_russian(word_data, word if russian_lesson else None)),
                    'pronunciation': word_data.get('pronunciation', '') if russian_lesson else '',
                    'ipa_transcription': word.ipa_transcription or '',
                    'example': sanitize_html(word_data.get('example', '')),
                    'usage': sanitize_html(word_data.get('usage', word_data.get('example_translation', ''))),
                    'hint': sanitize_html(word_data.get('hint', '')),
                    'status': user_word.status if user_word else 'new',
                    'audio_url': _vocabulary_audio(word_data, word),
                    'get_download': 1 if word.get_download == 1 else 0,
                    'collocations': [
                        {'phrase': c.collocation_phrase, 'translation': c.translation}
                        for c in collocations
                    ],
                    'cultural_notes': [
                        {'note': n.note, 'context': n.context or ''}
                        for n in cultural_notes
                    ],
                    'synonyms': _clean_word_list(word.synonyms),
                    'antonyms': _clean_word_list(word.antonyms),
                    'frequency_band': word.frequency_band,
                    'etymology': bleach.clean(word.etymology or '', tags=[], strip=True) if russian_lesson else '',
                    'annotation': annotations.get(word.id, ''),
                    'examples': [
                        {
                            'english': sanitize_html(ex.get('english', '')),
                            'russian': sanitize_html(ex.get('russian', '')),
                        }
                        for ex in word_data.get('examples', [])
                        if isinstance(ex, dict) and (ex.get('english') or ex.get('russian'))
                    ],
                }
                words.append(word_dict)
            else:
                russian_word = _lesson_russian(word_data)
                word_dict = {
                    'id': 10000 + idx,
                    'term_key': english_word.strip().lower(),
                    'english': sanitize_html(english_word),
                    'russian': sanitize_html(russian_word),
                    'pronunciation': word_data.get('pronunciation', '') if russian_lesson else '',
                    'ipa_transcription': '',
                    'example': sanitize_html(word_data.get('example', '')),
                    'usage': sanitize_html(word_data.get('usage', word_data.get('example_translation', ''))),
                    'hint': sanitize_html(word_data.get('hint', '')),
                    'status': word_data.get('status', 'new'),
                    'audio_url': _vocabulary_audio(word_data),
                    'get_download': 0,
                    'collocations': [],
                    'cultural_notes': [],
                    'synonyms': [],
                    'antonyms': [],
                    'frequency_band': None,
                    'etymology': '',
                    'annotation': '',
                    'examples': [
                        {
                            'english': sanitize_html(ex.get('english', '')),
                            'russian': sanitize_html(ex.get('russian', '')),
                        }
                        for ex in word_data.get('examples', [])
                        if isinstance(ex, dict) and (ex.get('english') or ex.get('russian'))
                    ],
                }
                words.append(word_dict)

    next_lesson = get_next_lesson(lesson.id)

    return render_template(
        'curriculum/lessons/vocabulary.html',
        lesson=lesson,
        vocabulary_repeat=bool(progress and progress.status == 'completed'),
        **_vocabulary_display_context(lesson, display_progress, words),
        words=words,
        progress=display_progress,
        next_lesson=next_lesson,
    )



@lessons_bp.route('/api/lesson/<int:lesson_id>/vocabulary/result', methods=['GET', 'POST'])
@login_required
@require_lesson_access
def vocabulary_result(lesson_id: int) -> Response | tuple[Response, int]:
    from app.curriculum.services.vocabulary_completion import completion_result, finish_vocabulary

    lesson = learner_lesson(Lessons.query.get_or_404(lesson_id))
    if lesson.type not in ('vocabulary', 'flashcards'):
        abort(404)
    if request.method != 'POST':
        progress = LessonProgress.query.filter_by(user_id=current_user.id, lesson_id=lesson_id,
                                                  status='completed').first_or_404()
        if request.method == 'HEAD':
            # Check result availability without assembling the daily plan snapshot.
            response = Response(mimetype='application/json')
            response.automatically_set_content_length = False
            response.cache_control.no_store = True
            return response
    else:
        try:
            progress, first = finish_vocabulary(current_user.id, lesson, request.get_json(silent=True))
        except (ValueError, ValidationError) as error:
            db.session.rollback()
            return jsonify(success=False, error=str(error)), 409
        clear_lesson_retry(lesson.id)
        if first:
            try:
                from app.achievements.services import process_lesson_completion

                process_lesson_completion(current_user.id, lesson_id, 100)
                db.session.commit()
            except Exception:
                db.session.rollback()
                logger.exception('Vocabulary completion statistics failed for lesson %s', lesson_id)
    response = jsonify(success=True, result=completion_result(
        current_user.id, lesson, progress,
        from_param=request.args.get('from'), slot_param=request.args.get('slot'),
    ))
    response.cache_control.no_store = True
    return response

def render_matching_lesson(lesson: Lessons) -> str | Response:
    """Рендер matching урока"""
    if lesson.type != 'matching':
        abort(400, "This is not a matching lesson")

    try:
        is_valid, error_msg, cleaned_content = LessonContentValidator.validate(
            'matching', lesson.content
        )
    except ValidationError as e:
        error_msg = str(e.messages)
        logger.error(f"Invalid matching content for lesson {lesson.id}: {error_msg}")
        flash(gettext('Ошибка в содержимом урока'), 'error')
        return redirect('/learn/')

    if not is_valid:
        logger.error(f"Invalid matching content for lesson {lesson.id}: {error_msg}")
        flash(gettext('Ошибка в содержимом урока'), 'error')
        return redirect('/learn/')

    pairs = cleaned_content['pairs']
    for pair in pairs:
        pair['left'] = sanitize_html(pair.get('left') or pair['english'])
        pair['right'] = sanitize_html(pair.get('right') or pair['russian'])
        if 'hint' in pair:
            pair['hint'] = sanitize_html(pair['hint'])

    progress = learner_page_progress(lesson.id)
    next_lesson = get_next_lesson(lesson.id)
    preview_words = None
    if is_admin_lesson_preview():
        preview_words = [
            {'id': index, 'word': pair['left'], 'translation': pair['right'], 'explanation': pair.get('hint')}
            for index, pair in enumerate(pairs)
        ]

    return render_template(
        'curriculum/lessons/matching.html',
        lesson=lesson,
        pairs=pairs,
        preview_words=preview_words,
        settings=cleaned_content,
        progress=retry_display_progress(progress),
        next_lesson=next_lesson
    )


def _prepare_reading_questions_for_display(cleaned_content: dict) -> None:
    """Swap the comprehension questions for render copies.

    Options are shuffled on every render (lesson audit 2026-09-05, A9: the
    correct option came first in 55 % of reading MC questions and nothing
    reshuffled them) and a matching question gets ``right_order``, a
    permutation of pair indices for its right column. Copies, not in-place:
    the validator's ``load`` shares nested lists with ``lesson.content``, so a
    ``random.shuffle`` on ``question['options']`` would persist the new order
    on the next commit. The answer key is never rendered — grading and the
    per-question reveal go through the server (A10).
    """
    if not isinstance(cleaned_content, dict):
        return
    for key in ('comprehension_questions', 'exercises'):
        questions = cleaned_content.get(key)
        if not isinstance(questions, list):
            continue
        prepared: list[dict] = []
        for question in questions:
            if not isinstance(question, dict):
                continue
            copy = legacy_order_display(dict(question))
            options = copy.get('options')
            if isinstance(options, list) and len(options) > 1:
                perm = list(range(len(options)))
                random.shuffle(perm)
                new_pos = {old: new for new, old in enumerate(perm)}
                for field in ('correct', 'correct_index'):
                    value = copy.get(field)
                    if isinstance(value, bool):
                        continue
                    if isinstance(value, int) and 0 <= value < len(options):
                        copy[field] = new_pos[value]
                copy['options'] = [options[i] for i in perm]
            pairs = copy.get('pairs')
            if copy.get('type') == 'matching' and isinstance(pairs, list) and len(pairs) > 1:
                order = list(range(len(pairs)))
                random.shuffle(order)
                copy['right_order'] = order
            prepared.append(copy)
        cleaned_content[key] = prepared


def render_text_lesson(lesson):
    """Рендер text урока"""
    if lesson.type not in ['text', 'reading', 'listening_immersion_quiz']:
        abort(400, "This is not a text lesson")

    try:
        is_valid, error_msg, cleaned_content = LessonContentValidator.validate(
            'text', lesson.content
        )
    except ValidationError as e:
        error_msg = str(e.messages)
        logger.error(f"Invalid text content for lesson {lesson.id}: {error_msg}")
        flash(gettext('Ошибка в содержимом урока'), 'error')
        return redirect('/learn/')

    if not is_valid:
        logger.error(f"Invalid text content for lesson {lesson.id}: {error_msg}")
        flash(gettext('Ошибка в содержимом урока'), 'error')
        return redirect('/learn/')

    text_content = cleaned_content.get('content', cleaned_content.get('text', ''))

    if isinstance(text_content, dict) and 'lines' in text_content:
        cleaned_content['text'] = text_content
        cleaned_content['is_reading_with_lines'] = True
    else:
        cleaned_content['content'] = sanitize_html(text_content)
        if 'text' not in cleaned_content and text_content:
            cleaned_content['text'] = cleaned_content['content']

    if 'title' in cleaned_content:
        cleaned_content['title'] = sanitize_html(cleaned_content['title'])

    if 'comprehension_questions' in cleaned_content:
        for question in cleaned_content['comprehension_questions']:
            if 'question' in question:
                question['question'] = sanitize_html(question['question'])
            if 'correct_answer' in question:
                if isinstance(question['correct_answer'], str):
                    question['correct_answer'] = sanitize_html(question['correct_answer'])
            if 'alternative_answers' in question:
                question['alternative_answers'] = [
                    sanitize_html(ans) if isinstance(ans, str) else ans
                    for ans in question['alternative_answers']
                ]

    progress = learner_page_progress(lesson.id)

    next_lesson = get_next_lesson(lesson.id)

    if request.method == 'POST':
        # Server-graded completion (lesson audit 2026-09-05, A10): the client
        # posts its raw answers, never a score. Shared with /api/lesson/<id>/submit.
        payload = request.get_json(silent=True) if request.is_json else None
        result = _process_reading_submission(lesson, current_user.id, payload or {})
        if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify(result), (200 if result.get('success') else 400)
        if not result.get('success'):
            flash(result.get('message') or gettext('Ответьте на все вопросы, чтобы завершить урок.'), 'error')
            return redirect(url_for('learn.lesson_by_id', lesson_id=lesson.id,
                                    ui=request.args.get('ui'), slot=request.args.get('slot'),
                                    **{'from': request.args.get('from')}))

        flash(gettext('Урок отмечен как прочитанный!'), 'success')
        return redirect(f'/learn/{lesson.id}/')

    book = None
    if lesson.book_id:
        from app.books.models import Book
        book = Book.query.get(lesson.book_id)

    saved_comprehension = None
    if progress and progress.data:
        saved_comprehension = progress.data.get('comprehension')

    vocab_js_data = _build_vocab_js_data(cleaned_content.get('vocabulary') or [])
    _prepare_reading_questions_for_display(cleaned_content)

    return render_template(
        'curriculum/lessons/text.html',
        lesson=lesson,
        text_content=cleaned_content,
        reading_passage=reading_passage(lesson, cleaned_content, legacy_audio=True),
        book=book,
        progress=retry_display_progress(progress),
        next_lesson=next_lesson,
        saved_comprehension=saved_comprehension,
        vocab_js_data=vocab_js_data,
    )


# =============================================================================
# ROUTE HANDLERS
# =============================================================================

@lessons_bp.route('/lesson/<int:lesson_id>/vocabulary')
@login_required
@require_lesson_access
def vocabulary_lesson(lesson_id):
    """Display vocabulary lesson with sanitized content"""
    lesson = learner_lesson(Lessons.query.get_or_404(lesson_id))

    if lesson.type not in ['vocabulary', 'flashcards']:
        abort(400, "This is not a vocabulary lesson")

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id
    ).first()
    maybe_reset_lesson_progress(progress)
    display_progress = retry_display_progress(progress)
    if display_progress and display_progress.status == 'completed':
        return _render_completed_vocabulary(lesson, progress)

    words = []
    russian_lesson = lesson_locale(lesson) == BASE_LOCALE

    try:
        is_valid, error_msg, cleaned_content = LessonContentValidator.validate(
            'vocabulary', lesson.content
        )
    except ValidationError as e:
        error_msg = str(e.messages)
        logger.error(f"Invalid vocabulary content for lesson {lesson_id}: {error_msg}")
        flash(gettext('Ошибка в содержимом урока'), 'error')
        return redirect('/learn/')

    if not is_valid:
        logger.error(f"Invalid vocabulary content for lesson {lesson_id}: {error_msg}")
        flash(gettext('Ошибка в содержимом урока'), 'error')
        return redirect('/learn/')

    logger.info(f"Lesson {lesson_id} cleaned_content type: {type(cleaned_content)}")
    if isinstance(cleaned_content, dict):
        logger.info(f"Lesson {lesson_id} cleaned_content keys: {list(cleaned_content.keys())}")

    if isinstance(cleaned_content, dict):
        word_list = cleaned_content.get(
            'words', cleaned_content.get('items', cleaned_content.get('cards', cleaned_content.get('vocabulary', [])))
        )
    else:
        word_list = cleaned_content

    logger.info(f"Lesson {lesson_id} word_list length: {len(word_list) if word_list else 0}")

    english_words = []
    for word_data in word_list:
        english_word = word_data.get('english', word_data.get('word', word_data.get('front', '')))
        if english_word:
            english_words.append(english_word.strip().lower())

    db_words = dictionary_words(english_words)

    db_word_ids_route = [w.id for w in db_words.values()]
    user_words_dict = {}
    if current_user.is_authenticated and db_words:
        user_words = UserWord.query.filter(
            UserWord.user_id == current_user.id,
            UserWord.word_id.in_(db_word_ids_route)
        ).all()
        user_words_dict = {uw.word_id: uw for uw in user_words}

    studied = studied_words(current_user.id, db_word_ids_route)
    annotations = _load_annotations(current_user.id, db_word_ids_route)
    collocations_by_word_r: dict[int, list] = {}
    cultural_notes_by_word_r: dict[int, list] = {}
    if db_word_ids_route:
        for row in WordCollocation.query.filter(
            WordCollocation.word_id.in_(db_word_ids_route)
        ).order_by(WordCollocation.id).all():
            collocations_by_word_r.setdefault(row.word_id, []).append(row)
        from app.curriculum.models import CulturalNote as _CulturalNote2
        for row in _CulturalNote2.query.filter(
            _CulturalNote2.word_id.in_(db_word_ids_route)
        ).order_by(_CulturalNote2.id).all():
            cultural_notes_by_word_r.setdefault(row.word_id, []).append(row)

    for idx, word_data in enumerate(word_list):
        english_word = word_data.get('english', word_data.get('word', word_data.get('front', '')))
        if english_word:
            word = db_words.get(english_word.strip().lower())

            if word:
                user_word = user_words_dict.get(word.id)
                collocations = collocations_by_word_r.get(word.id, [])
                cultural_notes = cultural_notes_by_word_r.get(word.id, [])
                word_dict = {
                    'id': word.id,
                    'studied': word.id in studied,
                    'term_key': english_word.strip().lower(),
                    'english': sanitize_html(word.english_word),
                    'russian': sanitize_html(_lesson_russian(word_data, word if russian_lesson else None)),
                    'pronunciation': word_data.get('pronunciation', '') if russian_lesson else '',
                    'ipa_transcription': word.ipa_transcription or '',
                    'example': sanitize_html(word_data.get('example', '')),
                    'usage': sanitize_html(word_data.get('usage', word_data.get('example_translation', ''))),
                    'hint': sanitize_html(word_data.get('hint', '')),
                    'status': user_word.status if user_word else 'new',
                    'audio_url': _vocabulary_audio(word_data, word),
                    'get_download': 1 if word.get_download == 1 else 0,
                    'collocations': [
                        {'phrase': c.collocation_phrase, 'translation': c.translation}
                        for c in collocations
                    ],
                    'cultural_notes': [
                        {'note': n.note, 'context': n.context or ''}
                        for n in cultural_notes
                    ],
                    'synonyms': _clean_word_list(word.synonyms),
                    'antonyms': _clean_word_list(word.antonyms),
                    'frequency_band': word.frequency_band,
                    'etymology': bleach.clean(word.etymology or '', tags=[], strip=True) if russian_lesson else '',
                    'annotation': annotations.get(word.id, ''),
                    'examples': [
                        {
                            'english': sanitize_html(ex.get('english', '')),
                            'russian': sanitize_html(ex.get('russian', '')),
                        }
                        for ex in word_data.get('examples', [])
                        if isinstance(ex, dict) and (ex.get('english') or ex.get('russian'))
                    ],
                }
                words.append(word_dict)
            else:
                russian_word = _lesson_russian(word_data)

                word_dict = {
                    'id': 10000 + idx,
                    'term_key': english_word.strip().lower(),
                    'english': sanitize_html(english_word),
                    'russian': sanitize_html(russian_word),
                    'pronunciation': word_data.get('pronunciation', '') if russian_lesson else '',
                    'ipa_transcription': '',
                    'example': sanitize_html(word_data.get('example', '')),
                    'usage': sanitize_html(word_data.get('usage', word_data.get('example_translation', ''))),
                    'hint': sanitize_html(word_data.get('hint', '')),
                    'status': word_data.get('status', 'new'),
                    'audio_url': _vocabulary_audio(word_data),
                    'get_download': 0,
                    'collocations': [],
                    'cultural_notes': [],
                    'synonyms': [],
                    'antonyms': [],
                    'frequency_band': None,
                    'etymology': '',
                    'annotation': '',
                    'examples': [
                        {
                            'english': sanitize_html(ex.get('english', '')),
                            'russian': sanitize_html(ex.get('russian', '')),
                        }
                        for ex in word_data.get('examples', [])
                        if isinstance(ex, dict) and (ex.get('english') or ex.get('russian'))
                    ],
                }
                words.append(word_dict)

    next_lesson = get_next_lesson(lesson.id)

    return render_template(
        'curriculum/lessons/vocabulary.html',
        lesson=lesson,
        **_vocabulary_display_context(lesson, display_progress, words),
        words=words,
        progress=display_progress,
        next_lesson=next_lesson,
    )


@lessons_bp.route('/lesson/<int:lesson_id>/matching')
@login_required
@require_lesson_access
def matching_lesson(lesson_id):
    """Display matching lesson with sanitized pairs"""
    lesson = learner_lesson(Lessons.query.get_or_404(lesson_id))

    if lesson.type != 'matching':
        abort(400, "This is not a matching lesson")

    try:
        is_valid, error_msg, cleaned_content = LessonContentValidator.validate(
            'matching', lesson.content
        )
    except ValidationError as e:
        error_msg = str(e.messages)
        logger.error(f"Invalid matching content for lesson {lesson_id}: {error_msg}")
        flash(gettext('Ошибка в содержимом урока'), 'error')
        return redirect('/learn/')

    if not is_valid:
        logger.error(f"Invalid matching content for lesson {lesson_id}: {error_msg}")
        flash(gettext('Ошибка в содержимом урока'), 'error')
        return redirect('/learn/')

    for pair in cleaned_content['pairs']:
        pair['left'] = sanitize_html(pair['left'])
        pair['right'] = sanitize_html(pair['right'])
        if 'hint' in pair:
            pair['hint'] = sanitize_html(pair['hint'])

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id
    ).first()
    maybe_reset_lesson_progress(progress)

    next_lesson = get_next_lesson(lesson.id)

    return render_template(
        'curriculum/lessons/matching.html',
        lesson=lesson,
        pairs=cleaned_content['pairs'],
        settings=cleaned_content,
        progress=retry_display_progress(progress),
        next_lesson=next_lesson
    )


@lessons_bp.route('/lesson/<int:lesson_id>/listening-immersion')
@login_required
@require_lesson_access
def listening_immersion_lesson(lesson_id):
    """Display a dedicated listening immersion lesson."""
    lesson = (
        db.session.query(Lessons)
        .options(joinedload(Lessons.module).joinedload(Module.level))
        .filter(Lessons.id == lesson_id)
        .first_or_404()
    )
    lesson = learner_lesson(lesson)

    if lesson.type != 'listening_immersion':
        abort(400, "This is not a listening immersion lesson")

    if not isinstance(lesson.content, dict) or not lesson.content.get('comprehension_questions'):
        from app.curriculum.routes.listening_playback import render_listening_playback

        progress = LessonProgress.query.filter_by(user_id=current_user.id, lesson_id=lesson.id).first()
        return render_listening_playback(lesson, get_next_lesson(lesson.id), progress,
                                         is_lesson_retry_requested())

    try:
        is_valid, error_msg, cleaned_content = LessonContentValidator.validate(
            'text', lesson.content
        )
    except ValidationError as e:
        error_msg = str(e.messages)
        logger.error(f"Invalid listening_immersion content for lesson {lesson.id}: {error_msg}")
        flash(gettext('Ошибка в содержимом урока'), 'error')
        return redirect('/learn/')

    if not is_valid:
        logger.error(f"Invalid listening_immersion content for lesson {lesson.id}: {error_msg}")
        flash(gettext('Ошибка в содержимом урока'), 'error')
        return redirect('/learn/')

    text_content = cleaned_content.get('content', cleaned_content.get('text', ''))
    if isinstance(text_content, dict):
        if 'lines' in text_content:
            joined = '\n'.join(
                str(line.get('text', '')) for line in text_content['lines']
                if isinstance(line, dict)
            )
            cleaned_content['text'] = joined
        else:
            cleaned_content['text'] = ''
    else:
        cleaned_content['text'] = sanitize_html(text_content)

    if 'title' in cleaned_content:
        cleaned_content['title'] = sanitize_html(cleaned_content['title'])
    if 'translation' in cleaned_content:
        cleaned_content['translation'] = sanitize_html(cleaned_content['translation'])
    if 'instruction' in cleaned_content:
        cleaned_content['instruction'] = sanitize_html(cleaned_content['instruction'])

    progress = learner_page_progress(lesson.id)
    maybe_reset_lesson_progress(progress)
    if not progress and not is_admin_lesson_preview():
        try:
            from datetime import UTC, datetime
            progress = LessonProgress(
                user_id=current_user.id,
                lesson_id=lesson.id,
                status='in_progress',
                started_at=datetime.now(UTC),
                last_activity=datetime.now(UTC),
            )
            db.session.add(progress)
            db.session.commit()
        except Exception as e:
            logger.error(f"Error creating listening_immersion progress: {e}")
            db.session.rollback()

    display_progress = retry_display_progress(progress)
    is_completed = bool(display_progress and display_progress.status == 'completed')
    next_lesson = get_next_lesson(lesson.id)

    listening_result = None
    saved = display_progress.data if display_progress and isinstance(display_progress.data, dict) else {}
    if saved.get('total_questions'):
        questions = (lesson.content or {}).get('comprehension_questions') or []
        feedback = {}
        for index, item in (saved.get('feedback') or {}).items():
            if not isinstance(item, dict):
                continue
            row = dict(item)
            if str(index).isdigit() and int(index) < len(questions):
                question = questions[int(index)]
                for field in ('explanation', 'evidence'):
                    row[field] = question.get(field, '')
            feedback[str(index)] = row
        listening_result = {key: saved.get(key) for key in ('score', 'correct_answers', 'total_questions')}
        listening_result['feedback'] = feedback

    from app.curriculum.language_support import language_support_mode, localized_option, question_translation

    language_mode = language_support_mode(lesson)
    listening_questions = []
    for question in cleaned_content.get('comprehension_questions') or []:
        if not isinstance(question, dict):
            continue
        options = [str(option) for option in (question.get('options') or [])]
        display_question = {
            'question': str(question.get('question') or question.get('prompt') or ''),
            'type': str(question.get('type') or 'multiple_choice'),
            'options': options,
            'option_labels': [localized_option(option, lesson) for option in options],
        }
        if language_mode != 'off':
            # This is task wording only. Never repurpose the audio transcript,
            # its translation, an answer, explanation, or evidence as a hint.
            display_question['question_ru'] = bleach.clean(question_translation(question), tags=[], strip=True)
        listening_questions.append(display_question)

    return render_template(
        'curriculum/lessons/listening_immersion.html',
        lesson=lesson,
        text_content=cleaned_content,
        listening_questions=listening_questions,
        listening_language_mode=language_mode,
        listening_boolean_options=[('true', localized_option('True', lesson)),
                                   ('false', localized_option('False', lesson))],
        progress=display_progress,
        is_completed=is_completed,
        listening_result=listening_result,
        next_lesson=next_lesson,
    )


@lessons_bp.route('/lesson/<int:lesson_id>/text', methods=['GET', 'POST'])
@login_required
@require_lesson_access
def text_lesson(lesson_id):
    """Display text lesson with sanitized content"""
    lesson = (
        db.session.query(Lessons)
        .options(joinedload(Lessons.module).joinedload(Module.level))
        .filter(Lessons.id == lesson_id)
        .first_or_404()
    )
    lesson = learner_lesson(lesson)

    if lesson.type not in ['text', 'reading', 'listening_immersion_quiz']:
        abort(400, "This is not a text lesson")

    try:
        is_valid, error_msg, cleaned_content = LessonContentValidator.validate(
            'text', lesson.content
        )
    except ValidationError as e:
        error_msg = str(e.messages)
        logger.error(f"Invalid text content for lesson {lesson_id}: {error_msg}")
        flash(gettext('Ошибка в содержимом урока'), 'error')
        return redirect('/learn/')

    if not is_valid:
        logger.error(f"Invalid text content for lesson {lesson_id}: {error_msg}")
        flash(gettext('Ошибка в содержимом урока'), 'error')
        return redirect('/learn/')

    text_content = cleaned_content.get('content', cleaned_content.get('text', ''))

    if isinstance(text_content, dict) and 'lines' in text_content:
        cleaned_content['text'] = text_content
        cleaned_content['is_reading_with_lines'] = True
    else:
        cleaned_content['content'] = sanitize_html(text_content)
        if 'text' not in cleaned_content and text_content:
            cleaned_content['text'] = cleaned_content['content']

    if 'title' in cleaned_content:
        cleaned_content['title'] = sanitize_html(cleaned_content['title'])

    if 'comprehension_questions' in cleaned_content:
        for question in cleaned_content['comprehension_questions']:
            if 'question' in question:
                question['question'] = sanitize_html(question['question'])
            if 'correct_answer' in question:
                if isinstance(question['correct_answer'], str):
                    question['correct_answer'] = sanitize_html(question['correct_answer'])
            if 'alternative_answers' in question:
                question['alternative_answers'] = [
                    sanitize_html(ans) if isinstance(ans, str) else ans
                    for ans in question['alternative_answers']
                ]

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id
    ).first()
    maybe_reset_lesson_progress(progress)

    next_lesson = get_next_lesson(lesson.id)

    if request.method == 'POST':
        # Server-graded completion (lesson audit 2026-09-05, A10): the client
        # posts its raw answers, never a score. Shared with /api/lesson/<id>/submit.
        payload = request.get_json(silent=True) if request.is_json else None
        result = _process_reading_submission(lesson, current_user.id, payload or {})
        if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify(result), (200 if result.get('success') else 400)
        if not result.get('success'):
            flash(result.get('message') or gettext('Ответьте на все вопросы, чтобы завершить урок.'), 'error')
            return redirect(url_for('learn.lesson_by_id', lesson_id=lesson.id,
                                    ui=request.args.get('ui'), slot=request.args.get('slot'),
                                    **{'from': request.args.get('from')}))

        flash(gettext('Урок отмечен как прочитанный!'), 'success')
        return redirect(url_for('learn.lesson_by_id', lesson_id=lesson.id,
                                ui=request.args.get('ui'), slot=request.args.get('slot'),
                                **{'from': request.args.get('from')}))

    book = None
    if lesson.book_id:
        from app.books.models import Book
        book = Book.query.get(lesson.book_id)

    display_progress = retry_display_progress(progress)
    saved_comprehension = None
    if display_progress and display_progress.data:
        saved_comprehension = display_progress.data.get('comprehension')

    vocab_js_data = _build_vocab_js_data(cleaned_content.get('vocabulary') or [])
    _prepare_reading_questions_for_display(cleaned_content)

    return render_template(
        'curriculum/lessons/text.html',
        lesson=lesson,
        text_content=cleaned_content,
        reading_passage=reading_passage(lesson, cleaned_content, legacy_audio=True),
        book=book,
        progress=display_progress,
        next_lesson=next_lesson,
        saved_comprehension=saved_comprehension,
        vocab_js_data=vocab_js_data,
    )


@lessons_bp.route('/api/words/<int:word_id>/annotation', methods=['POST'])
@login_required
def save_word_annotation(word_id: int):
    """Upsert a personal note on a vocabulary word for the current user."""
    from app.words.models import CollectionWords
    if not db.session.get(CollectionWords, word_id):
        return jsonify({'error': 'word not found'}), 404
    data = request.get_json(silent=True) or {}
    note = data.get('note', '').strip()
    if not note:
        return jsonify({'error': 'note is required'}), 400
    note = bleach.clean(note, tags=[], strip=True)
    if not note:
        return jsonify({'error': 'note is required'}), 400
    if len(note) > 2000:
        return jsonify({'error': 'note too long'}), 400
    annotation = save_annotation(current_user.id, word_id, note, db)
    db.session.commit()
    return jsonify({'ok': True, 'word_id': word_id, 'note': annotation.note})


def _build_vocab_js_data(vocabulary: list) -> list:
    """Build vocab map with word IDs for click-to-define feature."""
    if not vocabulary:
        return []
    from app.words.models import CollectionWords
    word_texts = [item.get('word', '').lower() for item in vocabulary if item.get('word')]
    word_id_map: dict[str, int] = {}
    if word_texts:
        word_records = (
            CollectionWords.query
            .filter(db.func.lower(CollectionWords.english_word).in_(word_texts))
            .all()
        )
        word_id_map = {w.english_word.lower(): w.id for w in word_records}
    result = []
    for item in vocabulary:
        word_text = item.get('word', '')
        result.append({
            'word': word_text,
            'word_id': word_id_map.get(word_text.lower()) if word_text else None,
            'translation': item.get('translation', ''),
            'audio': item.get('audio', ''),
        })
    return result
