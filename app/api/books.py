import gzip
import json
import logging
from datetime import datetime, timezone

from flask import Blueprint, jsonify, make_response, request, url_for
from flask.typing import ResponseReturnValue
from flask_login import current_user, login_required
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, ProgrammingError

from app import limiter
from app.api.decorators import api_auth_required
from app.api.errors import api_error
from app.api.book_policy import app_store_book_access, app_store_book_error, app_store_request, book_policy_endpoint
from app.books.access import app_store_books_filter, can_user_access_book
from app.books.chapter_revisions import ChapterRevisionRace, chapter_toc_query, confirmed_chapter_revisions
from app.books.models import Block, Book, Chapter, Task, UserChapterProgress
from app.books.short_readings import reading_summary
from app.books.text_access import chapter_text_revision, chapter_text_with_access
from app.curriculum.cache import cached
from app.study.models import QuizDeck, QuizDeckWord
from app.utils.db import db
from app.utils.rate_limit_helpers import get_authenticated_user_key
from app.words.models import CollectionWords

logger = logging.getLogger(__name__)

api_books = Blueprint('api_books', __name__)


def _draft_hidden(book) -> bool:
    """Draft books must look nonexistent to non-admins (404, not 403)."""
    return not book.is_published and not getattr(current_user, 'is_admin', False)


def _block_gate(block, not_found_message: str):
    """Book gate for block-scoped material (blocks, tasks).

    Returns an error response when the caller may not see the block's book, or
    None when access is allowed. A block without a reachable book is treated as
    nonexistent — there is no book to authorise against, so we fail closed.
    """
    book = block.book if block is not None else None
    return _book_gate(book, not_found_message)


def _book_gate(book, not_found_message: str):
    """Shared verdict once the owning book has been resolved (or has not)."""
    if app_store_request():
        return app_store_book_error(current_user, book)
    if book is None or _draft_hidden(book):
        return api_error('not_found', not_found_message, 404)
    if not can_user_access_book(current_user, book):
        return api_error('forbidden', 'Access denied', 403)
    return None


def _task_gate(task, not_found_message: str):
    """Book gate for a task, which may hang off a block or off a daily lesson.

    ``Task.block_id`` is nullable by design — daily-lesson tasks carry no block
    and reach their book through the lesson's chapter. Gating those on
    ``task.block`` alone made every one of them look nonexistent.
    """
    if task is None:
        return api_error('not_found', not_found_message, 404)
    if task.block is not None:
        return _block_gate(task.block, not_found_message)
    lesson = task.daily_lesson
    chapter = lesson.chapter if lesson is not None else None
    book = chapter.book if chapter is not None else None
    return _book_gate(book, not_found_message)


@api_books.route('/books', methods=['GET'])
@api_auth_required
@book_policy_endpoint
def get_books():
    from app.books.access import accessible_books_filter

    rights = app_store_books_filter(current_user) if app_store_request() else accessible_books_filter(current_user)
    books_query = db.select(Book).where(rights)
    if not getattr(current_user, 'is_admin', False):
        books_query = books_query.where(Book.is_published.is_(True))
    books = db.session.execute(books_query).scalars().all()

    book_list = [{
        'id': book.id,
        'title': book.title,
        'words_total': book.words_total,
        'unique_words': book.unique_words,
        'created_at': book.created_at.isoformat() if book.created_at else None
    } for book in books]

    return jsonify({'books': book_list})


@api_books.route('/books/<int:book_id>', methods=['GET'])
@api_auth_required
@book_policy_endpoint
def get_book(book_id):
    book = Book.query.get_or_404(book_id)
    if app_store_request() and (denial := app_store_book_error(current_user, book)):
        return denial
    if _draft_hidden(book):
        return api_error('not_found', 'Book not found', 404)
    if not can_user_access_book(current_user, book):
        return api_error('forbidden', 'Access denied', 403)

    # Get word stats for this book using the new UserWord model
    from app.study.models import UserWord
    from app.words.models import CollectionWords, word_book_link

    # Получаем статистику слов по статусам
    word_stats_query = db.select(
        UserWord.status,
        func.count().label('count')
    ).join(
        word_book_link,
        UserWord.word_id == word_book_link.c.word_id
    ).where(
        (word_book_link.c.book_id == book_id) &
        (UserWord.user_id == current_user.id)
    ).group_by(
        UserWord.status
    )

    word_stats_result = db.session.execute(word_stats_query).all()

    # Инициализируем словарь с возможными статусами
    word_stats = {
        'new': 0,
        'learning': 0,
        'review': 0,
        'mastered': 0
    }

    # Заполняем статистику по результатам запроса
    for status, count in word_stats_result:
        if status in word_stats:
            word_stats[status] = count

    # Считаем слова без статуса как "new"
    new_words_query = db.select(func.count()).select_from(
        word_book_link.join(
            CollectionWords,
            word_book_link.c.word_id == CollectionWords.id
        ).outerjoin(
            UserWord,
            (word_book_link.c.word_id == UserWord.word_id) &
            (UserWord.user_id == current_user.id)
        )
    ).where(
        (word_book_link.c.book_id == book_id) &
        (UserWord.id == None)
    )

    new_words_count = db.session.execute(new_words_query).scalar() or 0
    word_stats['new'] += new_words_count

    return jsonify({
        'id': book.id,
        'title': book.title,
        'words_total': book.words_total,
        'unique_words': book.unique_words,
        'created_at': book.created_at.isoformat() if book.created_at else None,
        'word_stats': word_stats,
        'author': book.author,
        'level': book.level,
        'summary': book.summary,
        'cover_image': book.cover_image,
        'chapters_cnt': book.chapters_cnt,
        'reading': reading_summary(book),
    })


# ============================================================================
# Chapter-based Reading API
# ============================================================================

def _chapter_list_response(book: Book, *, confirmed: bool) -> ResponseReturnValue:
    if denial := _book_gate(book, 'Book not found'):
        return denial
    if not confirmed:
        chapters = [dict(chapter) for chapter in db.session.execute(chapter_toc_query(book.id)).mappings()]
        if app_store_request():
            for chapter in chapters:
                chapter['audio_url'] = None
        return jsonify(chapters)
    if db.session.get_bind().dialect.name != 'postgresql':
        return api_error('chapter_revisions_unavailable', 'Chapter revisions are temporarily unavailable', 503)
    try:
        chapters = confirmed_chapter_revisions(book, admin=current_user.is_admin and not app_store_request())
    except ChapterRevisionRace:
        return api_error('chapter_revision_race', 'Chapter revisions changed; retry', 503)
    except ProgrammingError as exc:
        if getattr(exc.orig, 'pgcode', None) not in {'42P01', '42703'}:
            raise
        # The optional projection may hit a worker ahead of the schema rollout.
        db.session.rollback()
        logger.warning('Confirmed chapter revisions requested before their schema is available')
        return api_error('chapter_revisions_unavailable', 'Chapter revisions are temporarily unavailable', 503)
    if app_store_request():
        for chapter in chapters:
            chapter['audio_url'] = None
    response = jsonify(chapters)
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@api_books.route('/books/<slug>/chapters', methods=['GET'])
@api_auth_required
@book_policy_endpoint
def get_book_chapters_by_slug(slug: str) -> ResponseReturnValue:
    confirmed = request.args.get('text_revisions') == 'confirmed'
    query = Book.query.filter_by(slug=slug)
    if confirmed and db.session.get_bind().dialect.name == 'postgresql':
        # Hold the book policy stable until the projected revisions are resolved.
        query = query.with_for_update(read=True).populate_existing()
    return _chapter_list_response(query.first_or_404(), confirmed=confirmed)


@api_books.route('/books/<int:book_id>/chapters', methods=['GET'])
@api_auth_required
@book_policy_endpoint
def get_book_chapters(book_id: int) -> ResponseReturnValue:
    confirmed = request.args.get('text_revisions') == 'confirmed'
    if confirmed and db.session.get_bind().dialect.name == 'postgresql':
        book = Book.query.filter_by(id=book_id).with_for_update(read=True).populate_existing().first_or_404()
    else:
        book = Book.query.get_or_404(book_id)
    return _chapter_list_response(book, confirmed=confirmed)


@api_books.route('/books/<int:book_id>/chapters/<int:chapter_num>', methods=['GET'])
@api_auth_required
@book_policy_endpoint
def get_chapter_content(book_id, chapter_num):
    """
    Get chapter content with navigation info
    Returns: {"id": 12, "num": 1, "text": "...", "next": 2, "prev": null}
    """
    book = Book.query.get_or_404(book_id)
    if app_store_request() and (denial := app_store_book_error(current_user, book)):
        return denial
    if _draft_hidden(book):
        return api_error('not_found', 'Book not found', 404)
    if not can_user_access_book(current_user, book):
        response, status = api_error('forbidden', 'Access denied', 403)
        return jsonify(response.get_json() | {'text_access': {
            'book_id': book.id, 'policy_revision': str(book.text_policy_revision), 'decision': 'denied',
        }}), status
    chapter = Chapter.query.filter_by(
        book_id=book_id,
        chap_num=chapter_num
    ).first_or_404()

    # Get next and previous chapter numbers
    next_chapter = Chapter.query.filter_by(
        book_id=book_id,
        chap_num=chapter_num + 1
    ).first()

    prev_chapter = Chapter.query.filter_by(
        book_id=book_id,
        chap_num=chapter_num - 1
    ).first()

    text, text_truncated, text_access = chapter_text_with_access(book, chapter.text_raw, admin=current_user.is_admin and not app_store_request())
    response_data = {
        'id': chapter.id,
        'num': chapter.chap_num,
        'title': chapter.title,
        'text': text,
        'text_truncated': text_truncated,
        'text_access': text_access,
        'text_revision': chapter_text_revision(text, text_access),
        # Formative practice only, not an assessment: hints and model answers
        # deliberately travel with the text and remain available offline.
        'reading': book.reading if book.is_short_reading else None,
        'next': next_chapter.chap_num if next_chapter else None,
        'prev': prev_chapter.chap_num if prev_chapter else None
    }

    if app_store_request():
        response_data['book_access'] = app_store_book_access(current_user, book, book.id)

    # Check if client accepts gzip
    if 'gzip' in request.headers.get('Accept-Encoding', ''):
        # Compress response
        json_str = json.dumps(response_data)
        compressed = gzip.compress(json_str.encode('utf-8'))

        response = make_response(compressed)
        response.headers['Content-Encoding'] = 'gzip'
        response.headers['Content-Type'] = 'application/json'
        return response

    return jsonify(response_data)


# CSRF protection REQUIRED
@api_books.post('/books/<int:book_id>/chapters/<int:chapter_num>/translate-sentence')
@login_required
@limiter.limit('30 per minute', key_func=get_authenticated_user_key)
def translate_sentence(book_id: int, chapter_num: int) -> ResponseReturnValue:
    from app.books.sentence_translation import (
        MAX_SOURCE, TranslationUnavailable, cached_translation, chapter_sentences, normalize_sentence,
        openai_translation, reserve_translation_miss, sentence_hash, store_translation,
        translation_allowed, translation_configured,
    )
    from app.books.text_access import visible_chapter_text

    book = db.session.get(Book, book_id)
    if book is None or not translation_allowed(book, current_user):
        return api_error('not_found', 'Перевод недоступен для этой книги.', 404)
    chapter = Chapter.query.filter_by(book_id=book_id, chap_num=chapter_num).first()
    if chapter is None:
        return api_error('not_found', 'Глава не найдена.', 404)
    body = request.get_json(silent=True)
    offset = body.get('offset') if isinstance(body, dict) else None
    submitted = body.get('text') if isinstance(body, dict) else None
    if (not isinstance(submitted, str) or not 1 <= len(submitted) <= MAX_SOURCE
            or not isinstance(offset, dict)
            or any(type(offset.get(key)) is not int or offset[key] < 0 for key in ('paragraph', 'start'))):
        return api_error('invalid_input', 'Выберите предложение из открытой главы.', 400)
    visible, truncated = visible_chapter_text(book, chapter.text_raw)
    source = next((normalize_sentence(row.text) for row in chapter_sentences(visible, truncated=truncated)
                   if (row.paragraph, row.start) == (offset['paragraph'], offset['start'])), None)
    if not source or len(source) > MAX_SOURCE or source != normalize_sentence(submitted):
        return api_error('invalid_input', 'Выберите предложение из открытой главы.', 400)

    fingerprint = sentence_hash(source)
    if cached := cached_translation(fingerprint):
        db.session.commit()
        return jsonify(success=True, translation=cached[0], origin=cached[1], cached=True)
    if body.get('cached_only') is True or not translation_configured():
        # Short readings are translated by hand in the admin; a gap there is not a provider failure.
        return api_error('translation_not_ready', 'Перевод этого предложения ещё не добавлен.', 404)
    if not reserve_translation_miss(current_user.id):
        return api_error('sentence_translation_limit',
                         'На сегодня лимит переводов исчерпан, продолжить можно завтра.', 429)  # noqa: RUF001
    # Release the DB transaction before waiting on the provider.
    db.session.commit()
    try:
        translation = openai_translation(source)
    except TranslationUnavailable:
        return api_error('translation_unavailable', 'Перевод сейчас недоступен', 502)
    from flask import current_app

    store_translation(source, translation, origin='openai', model=current_app.config['SENTENCE_TRANSLATION_OPENAI_MODEL'])
    # An administrator could have saved a manual translation while HTTP was in flight.
    saved = cached_translation(fingerprint)
    db.session.commit()
    value, origin = saved or (translation, 'openai')
    return jsonify(success=True, translation=value, origin=origin, cached=False)


@api_books.route('/progress', methods=['PATCH'])
@api_auth_required
@book_policy_endpoint
def update_chapter_progress():
    """
    Update reading progress
    Expects: {"book_id": 1, "chapter_id": 12, "offset_pct": 0.5}
    """
    data = request.get_json()

    if not data:
        return api_error('no_data', 'No data provided', 400)

    book_id = data.get('book_id')
    chapter_id = data.get('chapter_id')
    offset_pct = data.get('offset_pct')

    if book_id is None or chapter_id is None or offset_pct is None:
        return api_error('missing_fields', 'Missing required fields: book_id, chapter_id, offset_pct', 400)

    # Validate offset percentage
    if not 0 <= offset_pct <= 1:
        return api_error('invalid_value', 'offset_pct must be between 0 and 1', 400)

    # Verify chapter exists and belongs to book
    chapter = Chapter.query.get_or_404(chapter_id)
    if chapter.book_id != book_id:
        return api_error('chapter_book_mismatch', 'Chapter does not belong to the specified book', 400)

    book = chapter.book
    if app_store_request() and (denial := app_store_book_error(current_user, book)):
        return denial
    if book is None or _draft_hidden(book):
        return api_error('not_found', 'Chapter not found', 404)
    if not can_user_access_book(current_user, book):
        return api_error('forbidden', 'Access denied', 403)

    try:
        from app.books.reading_session import CHAPTER_COMPLETION_THRESHOLD

        # Lock the row to serialize concurrent saves from two tabs — same
        # protocol as /api/save-reading-position.
        progress = (
            db.session.query(UserChapterProgress)
            .filter_by(user_id=current_user.id, chapter_id=chapter_id)
            .with_for_update()
            .first()
        )

        was_incomplete = not progress or (progress.offset_pct or 0.0) < CHAPTER_COMPLETION_THRESHOLD
        previous_offset = progress.offset_pct if progress else 0.0

        if progress:
            # Monotonic max: скролл вверх или открытие главы на другом
            # устройстве не должны откатывать offset — иначе «прочитанная»
            # глава выпадает из completed и счётчики инкрементятся повторно.
            progress.offset_pct = max(progress.offset_pct or 0.0, offset_pct)
            progress.updated_at = datetime.now(timezone.utc)
        else:
            try:
                with db.session.begin_nested():
                    progress = UserChapterProgress(
                        user_id=current_user.id,
                        chapter_id=chapter_id,
                        offset_pct=offset_pct
                    )
                    db.session.add(progress)
            except IntegrityError:
                progress = (
                    db.session.query(UserChapterProgress)
                    .filter_by(user_id=current_user.id, chapter_id=chapter_id)
                    .with_for_update()
                    .first()
                )
                previous_offset = progress.offset_pct if progress else 0.0
                was_incomplete = not progress or (progress.offset_pct or 0.0) < CHAPTER_COMPLETION_THRESHOLD
                if progress:
                    progress.offset_pct = max(progress.offset_pct or 0.0, offset_pct)
                    progress.updated_at = datetime.now(timezone.utc)
        db.session.flush()

        effective_offset = progress.offset_pct if progress else offset_pct

        # Chapter completion side effects (XP, counters, milestone). Этот
        # эндпоинт — основной save-путь десктоп-ридера; раньше chapter XP
        # начислялся только в /api/save-reading-position (mobile), и в
        # основном флоу чтения глава не давала ни XP, ни счётчиков.
        chapter_completed = was_incomplete and effective_offset >= CHAPTER_COMPLETION_THRESHOLD
        chapter_xp_award = None
        book_completion_state = None
        if chapter_completed:
            from app.books.progress import (
                apply_chapter_completion_effects,
                get_book_completion_state,
            )
            chapter_xp_award = apply_chapter_completion_effects(
                current_user.id, book_id, chapter, db,
            )
            book_completion_state = get_book_completion_state(
                current_user.id, book_id, db,
            )

        db.session.commit()

        # Linear plan: award the book-reading slot XP once per day when the
        # user crosses READ_PROGRESS_THRESHOLD in their chosen book. Mirrors
        # the logic in ``/api/save-reading-position`` so the chapter-based
        # reader template also flips the slot to ``completed``.
        reading_slot_completed = False
        try:
            from app.daily_plan.linear.slots.reading_slot import (
                READ_PROGRESS_THRESHOLD,
                get_user_reading_preference,
            )
            from app.daily_plan.linear.xp import (
                maybe_award_book_reading_xp,
                maybe_award_linear_perfect_day,
            )

            # See note in app/books/api.py — auto-save deltas are tiny so
            # the per-save delta check would never fire. Gate on the same
            # aggregated daily-target check as /api/save-reading-position
            # (5 мин активного чтения, суммируя pause-cycled сессии). Старый
            # гейт «одна закрытая сессия >=300s и >=5% delta» был недостижим
            # при 60-секундном heartbeat-цикле сессий ридера.
            advanced = offset_pct - previous_offset
            if offset_pct >= READ_PROGRESS_THRESHOLD and advanced > 0:
                pref = get_user_reading_preference(current_user.id, db)
                if pref is not None and pref.book_id == book_id:
                    from app.books.reading_session import is_daily_reading_target_met_today
                    if is_daily_reading_target_met_today(current_user.id, book_id, db):
                        if maybe_award_book_reading_xp(current_user.id, db_session=db) is not None:
                            maybe_award_linear_perfect_day(current_user.id, db_session=db)
                            db.session.commit()
                            reading_slot_completed = True
        except Exception:
            logger.warning(
                "linear_xp: book-reading award failed user=%s",
                current_user.id, exc_info=True,
            )
            db.session.rollback()

        response_data = {
            'success': True,
            'chapter_id': chapter_id,
            'offset_pct': effective_offset,
            'reading_slot_completed': reading_slot_completed,
        }
        if data.get('include_book_progress') is True:
            from app.books.progress import compute_book_progress_percent

            response_data['book_progress'] = compute_book_progress_percent(current_user.id, book_id, db)
        if chapter_completed:
            response_data['chapter_completed'] = True
            response_data['xp_earned'] = chapter_xp_award.xp_awarded if chapter_xp_award else 0
            if book_completion_state is not None:
                response_data['book_completed'] = book_completion_state['is_completed']
                response_data['completed_chapters'] = book_completion_state['completed_chapters']
                response_data['total_chapters'] = book_completion_state['total_chapters']

            # Book achievements — best-effort, fired after the outer commit.
            try:
                from app.achievements.services import AchievementService, StatisticsService
                _stats = StatisticsService.get_or_create_statistics(current_user.id)
                AchievementService.check_book_achievements(current_user.id, _stats)
            except Exception:
                logger.warning(
                    "book achievement check failed user=%s book=%s",
                    current_user.id, book_id, exc_info=True,
                )

        return jsonify(response_data)

    except Exception as e:
        db.session.rollback()
        logger.error(f"Error updating chapter progress: {str(e)}")
        return api_error('server_error', 'Внутренняя ошибка сервера', 500)


@api_books.route('/books/<int:book_id>/progress', methods=['GET'])
@api_auth_required
@book_policy_endpoint
def get_book_chapter_progress(book_id):
    """
    Get user's reading progress for a book
    Returns current chapter and offset
    """
    book = Book.query.get_or_404(book_id)
    if app_store_request() and (denial := app_store_book_error(current_user, book)):
        return denial
    if _draft_hidden(book):
        return api_error('not_found', 'Book not found', 404)

    # Get all progress for this book's chapters
    progress_records = db.session.query(
        UserChapterProgress, Chapter
    ).join(
        Chapter, UserChapterProgress.chapter_id == Chapter.id
    ).filter(
        Chapter.book_id == book_id,
        UserChapterProgress.user_id == current_user.id
    ).order_by(
        UserChapterProgress.updated_at.desc()
    ).all()

    if not progress_records:
        # No progress yet, start from beginning
        first_chapter = Chapter.query.filter_by(
            book_id=book_id
        ).order_by(Chapter.chap_num).first()

        return jsonify({
            'current_chapter': first_chapter.chap_num if first_chapter else 1,
            'offset_pct': 0,
            'chapters_read': []
        })

    # Get most recent progress
    latest_progress, latest_chapter = progress_records[0]

    # Get list of chapters with progress
    chapters_progress = [{
        'chapter_num': ch.chap_num,
        'offset_pct': p.offset_pct,
        'updated_at': p.updated_at.isoformat()
    } for p, ch in progress_records]

    return jsonify({
        'current_chapter': latest_chapter.chap_num,
        'offset_pct': latest_progress.offset_pct,
        'chapters_read': chapters_progress
    })


@api_books.route('/word-translation/<word>', methods=['GET'])
@api_auth_required
def get_word_translation(word):
    """
    API для получения перевода слова с определением его формы
    """
    logger.info(f"API word-translation called for word: {word}")

    word = word.lower().strip()
    original_word = word

    # Expand dialect contractions (e.g., "orf" -> "off", "'arry" -> "harry")
    from app.nlp.processor import expand_contractions
    expanded = expand_contractions(word)
    if expanded != word:
        logger.debug(f"Expanded contraction: {word} -> {expanded}")
        word = expanded.strip()

    # Dictionary of irregular verbs
    irregular_verbs = {
        'was': 'be', 'were': 'be', 'been': 'be',
        'went': 'go', 'saw': 'see', 'ate': 'eat', 'drank': 'drink',
        'spoke': 'speak', 'drove': 'drive', 'flew': 'fly', 'grew': 'grow',
        'knew': 'know', 'ran': 'run', 'came': 'come', 'took': 'take',
        'gave': 'give', 'found': 'find', 'thought': 'think', 'told': 'tell',
        'became': 'become', 'felt': 'feel', 'stood': 'stand', 'heard': 'hear',
        'brought': 'bring', 'bought': 'buy', 'caught': 'catch', 'taught': 'teach',
        'sold': 'sell', 'built': 'build', 'sent': 'send', 'spent': 'spend',
        'fell': 'fall', 'met': 'meet', 'paid': 'pay', 'said': 'say',
        'understood': 'understand', 'kept': 'keep', 'left': 'leave',
        'gone': 'go', 'seen': 'see', 'eaten': 'eat', 'drunk': 'drink',
        'spoken': 'speak', 'driven': 'drive', 'flown': 'fly', 'grown': 'grow',
        'known': 'know', 'taken': 'take', 'given': 'give', 'written': 'write',
        'done': 'do', 'made': 'make', 'had': 'have', 'got': 'get',
        'began': 'begin', 'begun': 'begin', 'broke': 'break', 'broken': 'break',
        'chose': 'choose', 'chosen': 'choose', 'came': 'come', 'did': 'do'
    }

    # Ищем слово в базе
    word_entry = CollectionWords.query.filter_by(english_word=word).first()

    # Отслеживаем информацию о форме слова
    word_form_info = None

    # Если слово не найдено, пробуем найти его базовую форму
    if not word_entry:
        logger.debug(f"Слово '{word}' не найдено в базе, пробуем определить форму")

        # Проверяем на неправильные глаголы
        if word in irregular_verbs:
            base_form = irregular_verbs[word]
            logger.debug(f"Найден неправильный глагол: {word} -> {base_form}")
            word_entry = CollectionWords.query.filter_by(english_word=base_form).first()
            if word_entry:
                word_form_info = {'type': 'past_tense', 'base_form': base_form}

        # Если всё ещё не нашли, проверяем другие формы
        if not word_entry:
            # Проверка на -ing форму
            if word.endswith('ing') and len(word) > 4:
                base_form = word[:-3]
                word_entry = CollectionWords.query.filter_by(english_word=base_form).first()

                if not word_entry:
                    base_form_e = base_form + 'e'
                    word_entry = CollectionWords.query.filter_by(english_word=base_form_e).first()
                    if word_entry:
                        base_form = base_form_e

                if not word_entry and len(base_form) >= 2 and base_form[-1] == base_form[-2]:
                    base_form_single = base_form[:-1]
                    word_entry = CollectionWords.query.filter_by(english_word=base_form_single).first()
                    if word_entry:
                        base_form = base_form_single

                if word_entry:
                    word_form_info = {'type': 'continuous', 'base_form': base_form}

            # Проверка на -ed форму
            if not word_entry and word.endswith('ed') and len(word) > 3:
                base_form = word[:-2]
                word_entry = CollectionWords.query.filter_by(english_word=base_form).first()

                if not word_entry:
                    base_form_e = word[:-1]
                    word_entry = CollectionWords.query.filter_by(english_word=base_form_e).first()
                    if word_entry:
                        base_form = base_form_e

                if not word_entry and len(base_form) >= 2 and base_form[-1] == base_form[-2]:
                    base_form_single = base_form[:-1]
                    word_entry = CollectionWords.query.filter_by(english_word=base_form_single).first()
                    if word_entry:
                        base_form = base_form_single

                if word_entry:
                    word_form_info = {'type': 'past_tense', 'base_form': base_form}

            # Проверка на множественное число
            if not word_entry and word.endswith('s') and not word.endswith('ss') and len(word) > 2:
                base_form = word[:-1]
                word_entry = CollectionWords.query.filter_by(english_word=base_form).first()

                if not word_entry and word.endswith('es'):
                    base_form_es = word[:-2]
                    word_entry = CollectionWords.query.filter_by(english_word=base_form_es).first()
                    if word_entry:
                        base_form = base_form_es

                if not word_entry and word.endswith('ies'):
                    base_form_ies = word[:-3] + 'y'
                    word_entry = CollectionWords.query.filter_by(english_word=base_form_ies).first()
                    if word_entry:
                        base_form = base_form_ies

                if word_entry:
                    word_form_info = {'type': 'plural', 'base_form': base_form}

    if word_entry:
        # Получаем статус слова для пользователя
        status = current_user.get_word_status(word_entry.id)

        # Проверяем наличие аудио - должно быть и listening и get_download = 1
        has_audio = False
        audio_url = None

        if word_entry.listening and word_entry.get_download == 1:
            audio_filename = word_entry.listening

            # Обрабатываем формат [sound:filename.mp3]
            if audio_filename.startswith('[sound:') and audio_filename.endswith(']'):
                audio_filename = audio_filename[7:-1]  # Убираем [sound: и ]
                has_audio = True
                audio_url = url_for('static', filename=f'audio/{audio_filename}')

            # Обрабатываем формат audio/filename.mp3
            elif audio_filename.startswith('audio/') and audio_filename.endswith('.mp3'):
                audio_filename = audio_filename[6:-4]
                has_audio = True
                audio_url = url_for('static', filename=f'audio/{audio_filename}.mp3')

            # Обрабатываем прямой формат filename.mp3
            elif audio_filename.endswith('.mp3'):
                has_audio = True
                audio_url = url_for('static', filename=f'audio/{audio_filename}')

        # Определяем текст для отображения информации о форме
        form_text = None
        if word_form_info:
            form_type = word_form_info['type']
            if form_type == 'past_tense':
                form_text = 'прошедшее время от'
            elif form_type == 'continuous':
                form_text = 'длительная форма от'
            elif form_type == 'plural':
                form_text = 'множественное число от'

        # Проверяем, есть ли слово в колоде "Слова из чтения"
        in_reading_deck = False
        reading_deck = QuizDeck.query.filter_by(
            user_id=current_user.id,
            title="Слова из чтения"
        ).first()
        if reading_deck:
            in_reading_deck = QuizDeckWord.query.filter_by(
                deck_id=reading_deck.id,
                word_id=word_entry.id
            ).first() is not None

        response = {
            'word': original_word,
            'translation': word_entry.russian_word,
            'ipa_transcription': word_entry.ipa_transcription,
            'in_dictionary': True,
            'id': word_entry.id,
            'status': status,
            'has_audio': has_audio,
            'audio_url': audio_url,
            'is_form': word_form_info is not None,
            'form_text': form_text,
            'base_form': word_form_info['base_form'] if word_form_info else None,
            'in_reading_deck': in_reading_deck
        }

        return jsonify(response)
    else:
        return jsonify({
            'word': original_word,
            'translation': None,
            'in_dictionary': False
        })


@api_books.route('/book/<int:book_id>/content', methods=['GET'])
@api_auth_required
@book_policy_endpoint
def get_book_content(book_id):
    """Get book content for reading assignment"""
    start_position = request.args.get('start_position', type=int, default=0)
    end_position = request.args.get('end_position', type=int)

    # Resolved outside the try: `get_or_404` raises an HTTPException, and the
    # blanket `except Exception` below would turn a missing book into a 500.
    book = Book.query.get(book_id)
    # Every route that serves book material goes through the rights gate
    # (audit SEC-001). This one returns the title and would return the text
    # once the mock below is real, so the gate has to run before either.
    denied = _book_gate(book, 'Book not found')
    if denied is not None:
        return denied

    try:
        # In a real implementation, this would extract the actual book content
        # For now, return mock content structure
        mock_content = {
            'book_id': book_id,
            'title': book.title,
            'start_position': start_position,
            'end_position': end_position,
            'content_html': '<p>Sample book content would go here...</p>',
            'vocabulary_highlights': [
                {'word': 'marlin', 'position': 50, 'definition': 'large marine fish'},
                {'word': 'struggle', 'position': 150, 'definition': 'difficult effort'}
            ],
            'interactive_elements': [
                {
                    'position': 100,
                    'type': 'comprehension_check',
                    'question': 'How long has Santiago been without a fish?',
                    'answer': '84 days'
                }
            ]
        }

        return jsonify({
            'success': True,
            'content': mock_content
        })

    except Exception as e:
        logger.error(f"Error getting book content: {str(e)}")
        return api_error('server_error', 'Внутренняя ошибка сервера', 500)


@api_books.route('/tasks/<int:task_id>', methods=['GET'])
@api_auth_required
@book_policy_endpoint
def get_task(task_id):
    """
    Get task by ID with its payload
    Returns task data for frontend consumption
    """
    from werkzeug.exceptions import NotFound

    try:
        task = Task.query.get_or_404(task_id)

        denied = _task_gate(task, 'Task not found')
        if denied is not None:
            return denied

        return jsonify({
            'success': True,
            'task': {
                'id': task.id,
                'block_id': task.block_id,
                'task_type': task.task_type.value if hasattr(task.task_type, 'value') else task.task_type,
                'payload': task.payload,
                'created_at': task.created_at.isoformat() if task.created_at else None
            }
        })

    except NotFound:
        return api_error('not_found', 'Task not found', 404)

    except Exception as e:
        logger.error(f"Error getting task {task_id}: {str(e)}")
        return api_error('server_error', 'Внутренняя ошибка сервера', 500)


@api_books.route('/blocks/<int:block_id>/tasks', methods=['GET'])
@api_auth_required
@book_policy_endpoint
def get_block_tasks(block_id):
    """
    Get all tasks for a specific block
    Returns list of tasks with their types and IDs
    """
    from werkzeug.exceptions import NotFound

    try:
        # First verify block exists and the caller may see its book
        block = Block.query.get_or_404(block_id)

        denied = _block_gate(block, 'Block not found')
        if denied is not None:
            return denied

        tasks = Task.query.filter_by(block_id=block_id).all()

        task_list = []
        for task in tasks:
            task_list.append({
                'id': task.id,
                'task_type': task.task_type.value if hasattr(task.task_type, 'value') else task.task_type,
                'created_at': task.created_at.isoformat() if task.created_at else None
            })

        return jsonify({
            'success': True,
            'block_id': block_id,
            'tasks': task_list
        })

    except NotFound:
        return api_error('not_found', 'Block not found', 404)

    except Exception as e:
        logger.error(f"Error getting tasks for block {block_id}: {str(e)}")
        return api_error('server_error', 'Внутренняя ошибка сервера', 500)


@api_books.route('/blocks/<int:block_id>', methods=['GET'])
@api_auth_required
@book_policy_endpoint
def get_block(block_id):
    """
    Get block information with task types
    Returns block title and available task types
    """
    from werkzeug.exceptions import NotFound

    try:
        block = Block.query.get_or_404(block_id)

        denied = _block_gate(block, 'Block not found')
        if denied is not None:
            return denied

        # Get task types for this block
        tasks = Task.query.filter_by(block_id=block_id).all()
        task_types = [task.task_type.value if hasattr(task.task_type, 'value') else task.task_type for task in tasks]

        return jsonify({
            'success': True,
            'block': {
                'id': block.id,
                'block_num': block.block_num,
                'grammar_key': block.grammar_key,
                'focus_vocab': block.focus_vocab,
                'task_types': task_types,
                'created_at': block.created_at.isoformat() if block.created_at else None
            }
        })

    except NotFound:
        return api_error('not_found', 'Block not found', 404)

    except Exception as e:
        logger.error(f"Error getting block {block_id}: {str(e)}")
        return api_error('server_error', 'Внутренняя ошибка сервера', 500)


@api_books.route('/chapters/<int:chapter_id>', methods=['GET'])
@api_auth_required
@book_policy_endpoint
def get_chapter_by_id(chapter_id):
    """
    Get chapter by ID with text and audio URL
    Returns text_raw and audio_url
    """
    from werkzeug.exceptions import NotFound

    try:
        chapter = Chapter.query.get_or_404(chapter_id)

        book = chapter.book
        if denial := _book_gate(book, 'Chapter not found'):
            return denial

        text, text_truncated, text_access = chapter_text_with_access(book, chapter.text_raw, admin=current_user.is_admin and not app_store_request())
        return jsonify({
            'success': True,
            'chapter': {
                'id': chapter.id,
                'num': chapter.chap_num,
                'title': chapter.title,
                'text_raw': text,
                'text_truncated': text_truncated,
                'text_access': text_access,
                'text_revision': chapter_text_revision(text, text_access),
                'audio_url': None if app_store_request() else chapter.audio_url,
                'words': chapter.words,
                'book_id': chapter.book_id,
                **({'book_access': app_store_book_access(current_user, book, book.id)} if app_store_request() else {}),
            }
        })

    except NotFound:
        return api_error('not_found', 'Chapter not found', 404)

    except Exception as e:
        logger.error(f"Error getting chapter {chapter_id}: {str(e)}")
        return api_error('server_error', 'Внутренняя ошибка сервера', 500)
