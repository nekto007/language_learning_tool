# app/books/routes.py

import logging
import os
import re
from datetime import datetime, timezone
from hashlib import sha256
from urllib.parse import urlsplit

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from flask.typing import ResponseReturnValue
from flask_login import current_user, login_required
from flask_wtf import FlaskForm
from sqlalchemy import desc, func, or_
from wtforms.fields.choices import SelectField
from wtforms.fields.simple import StringField, SubmitField
from wtforms.validators import DataRequired, Length, Optional

from app.admin.utils.decorators import admin_required
from app.books.access import (
    accessible_books_filter,
    books_section_visible,
    can_user_access_book,
)
from app.books.forms import BookContentForm
from app.premium.gates import require_premium
from app.books.chapter_indexing import chapter_index_status, enqueue_chapter_index
from app.books.grammar_example import grammar_book_example
from app.books.models import Book, Chapter, UserChapterProgress
from app.books.reader_preferences import reader_preferences_document
from app.books.readability import book_has_text, chapter_has_text
from app.books.reading_session import CHAPTER_COMPLETION_THRESHOLD
from app.books.text_access import book_allows_text, visible_chapter_text
from app.study.models import UserWord
from app.utils.db import db
from app.words.models import CollectionWords, word_book_link

books = Blueprint('books', __name__)

logger = logging.getLogger(__name__)


def _same_host_path(referrer: str) -> str | None:
    """Reduce a referrer to its same-host relative path, or None if it is external."""
    from urllib.parse import urlparse

    parsed = urlparse(referrer)
    if parsed.netloc and parsed.netloc != request.host:
        return None
    path = parsed.path or '/'
    return f'{path}?{parsed.query}' if parsed.query else path


def _safe_back_url(candidate: str | None, book_id: int) -> str:
    """Route a caller-supplied back URL through ``get_safe_redirect_url``.

    The reader renders ``back_url`` straight into three ``href`` attributes, so an
    unvalidated ``?from=`` is an open redirect (and a ``javascript:`` sink). The
    shared helper only takes an argument-less endpoint as its fallback, so we use
    it as a verdict: it returns the candidate unchanged when the candidate is a
    safe relative path, and anything else means it was rejected.
    """
    from app.auth.routes import get_safe_redirect_url

    default = url_for('books.book_details', book_id=book_id)
    if not candidate:
        return default
    return candidate if get_safe_redirect_url(candidate, 'books.book_list') == candidate else default

# Configuration for book cover images
COVER_UPLOAD_FOLDER = 'app/static/uploads/covers'
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif'}
MAX_COVER_WIDTH = 400
MAX_COVER_HEIGHT = 600
MAX_FILE_SIZE = 5 * 1024 * 1024  # 5MB


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def save_cover_image(file):
    os.makedirs(COVER_UPLOAD_FOLDER, exist_ok=True)
    from app.utils.file_security import process_and_save_cover_image

    result = process_and_save_cover_image(file)
    if result is None:
        flash('Ошибка при загрузке файла. Проверьте формат и размер изображения.', 'danger')
    return result


@books.route('/add', methods=['GET', 'POST'])
@login_required
@admin_required
def add_book_redirect():
    return redirect(url_for('book_admin.add_book'), code=303 if request.method == 'POST' else 302)


@books.route('/content/<int:book_id>', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_book_content(book_id: int) -> ResponseReturnValue:
    book = Book.query.get_or_404(book_id)
    if request.method == 'POST':
        flash('Откройте нужный редактор и внесите изменения заново.', 'warning')
    if book.is_short_reading:
        endpoint = 'short_reading_admin.edit'
    elif Chapter.query.filter_by(book_id=book_id).first() is None:
        endpoint = 'book_admin.upload_book_text'
    else:
        endpoint = 'book_admin.chapter_list'
    return redirect(url_for(endpoint, book_id=book_id), code=303 if request.method == 'POST' else 302)


@books.route('/reprocess-words/<int:book_id>', methods=['POST'])
@login_required
@admin_required
def reprocess_book_words(book_id: int) -> ResponseReturnValue:
    Book.query.filter_by(id=book_id).with_for_update().populate_existing().first_or_404()
    if db.session.query(book_has_text(book_id)).scalar():
        try:
            queued = enqueue_chapter_index(book_id)
            db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception('Could not queue chapter indexing for book %s', book_id)
            flash('Не удалось поставить обработку слов в очередь.', 'danger')
        else:
            flash('Обработка слов поставлена в очередь.' if queued else 'Обработка слов уже запланирована.', 'info')
    else:
        flash('В книге пока нет текста для обработки.', 'warning')
    return redirect(url_for('books.book_details', book_id=book_id), code=303)


@books.route('/upload-cover/<int:book_id>', methods=['POST'])
@login_required
@admin_required
def upload_cover(book_id):
    os.makedirs(COVER_UPLOAD_FOLDER, exist_ok=True)
    book = Book.query.get_or_404(book_id)

    if 'cover_image' not in request.files:
        flash('Файл не выбран', 'danger')
        return redirect(url_for('books.book_details', book_id=book_id))

    file = request.files['cover_image']

    if file.filename == '':
        flash('Файл не выбран', 'danger')
        return redirect(url_for('books.book_details', book_id=book_id))

    if not hasattr(file, 'filename'):
        flash('Неверный объект файла', 'danger')
        return redirect(url_for('books.book_details', book_id=book_id))

    cover_filename = save_cover_image(file)

    if cover_filename:
        # Удаляем старую обложку, если она существует
        if book.cover_image:
            old_cover_path = os.path.join(COVER_UPLOAD_FOLDER, book.cover_image)
            if os.path.exists(old_cover_path):
                try:
                    os.remove(old_cover_path)
                except Exception as e:
                    logger.error(f"Error removing old cover: {str(e)}")

        # Обновляем обложку книги в базе данных
        book.cover_image = cover_filename
        db.session.commit()
        flash('Обложка книги успешно обновлена!', 'success')

    return redirect(url_for('books.book_details', book_id=book_id))


@books.route('/read')
@login_required
def read_selection():
    from app.books.models import UserChapterProgress
    from app.books.short_readings import reading_catalogue_order

    if not books_section_visible(current_user):
        flash('У вас нет доступа к этому разделу. Обратитесь к администратору.', 'error')
        abort(403)

    books_query = Book.query.join(Chapter).filter(accessible_books_filter(current_user))
    if not current_user.is_admin:
        books_query = books_query.filter(Book.is_published == True)
    all_books = books_query.distinct().order_by(*reading_catalogue_order()).all()

    user_progress = db.session.query(
        UserChapterProgress, Chapter
    ).join(
        Chapter, UserChapterProgress.chapter_id == Chapter.id
    ).filter(
        UserChapterProgress.user_id == current_user.id
    ).all()

    from app.books.progress import _progress_from_records, get_completed_book_ids

    book_chapter_counts = {}
    for book in all_books:
        book_chapter_counts[book.id] = book.chapters_cnt or len(book.chapters)
    completed_book_ids = get_completed_book_ids(current_user.id, book_chapter_counts.keys(), db)

    book_progress_map = {}
    for ucp, chapter in user_progress:
        bid = chapter.book_id
        if bid not in book_progress_map:
            book_progress_map[bid] = {
                'records': [],
                'last_chapter_num': chapter.chap_num,
                'last_read': ucp.updated_at,
            }
        entry = book_progress_map[bid]
        entry['records'].append(ucp)
        if ucp.updated_at and (entry['last_read'] is None or ucp.updated_at > entry['last_read']):
            entry['last_read'] = ucp.updated_at
            entry['last_chapter_num'] = chapter.chap_num

    book_progress = {}
    for bid, entry in book_progress_map.items():
        total_chapters = book_chapter_counts.get(bid, 1) or 1
        pct = int(_progress_from_records(entry['records'], total_chapters))
        book_progress[bid] = {
            'progress_pct': min(pct, 100),
            'last_chapter_num': entry['last_chapter_num'],
            'last_read': entry['last_read'],
            'is_completed': bid in completed_book_ids,
        }

    recent_books = []
    for book in all_books:
        if book.id in book_progress and book.id not in completed_book_ids:
            recent_books.append((book, book_progress[book.id]))
    recent_books.sort(key=lambda x: x[1]['last_read'] or datetime.min, reverse=True)

    books_started = len(book_progress)

    return render_template('books/read_selection.html',
                           recent_books=recent_books,
                           all_books=all_books,
                           books_started=books_started,
                           book_progress=book_progress)


@books.route('/read/<int:book_id>')
@login_required
def read_book(book_id):
    book = Book.query.get_or_404(book_id)
    if not book.is_published and not current_user.is_admin:
        abort(404)
    require_premium(current_user, 'books', book=book)
    if not can_user_access_book(current_user, book):
        flash('У вас нет доступа к этой книге. Обратитесь к администратору.', 'error')
        abort(403)
    forwarded_args = {k: v for k, v in request.args.items() if k not in {'book_id'}}
    return redirect(url_for('books.read_book_chapters', book_id=book_id, **forwarded_args))


@books.route('/books/<string:book_slug>/chapter/<int:chapter_num>')
@books.route('/books/<string:book_slug>/reader')
@books.route('/reader/<string:book_slug>/<int:chapter_num>')
@books.route('/read/<int:book_id>/chapters')
@books.route('/books/<int:book_id>/read', endpoint='book_read')
@login_required
def read_book_chapters(book_id=None, book_slug=None, chapter_num=None):
    if book_slug:
        book = Book.query.filter_by(slug=book_slug).first_or_404()
        book_id = book.id
    else:
        book = Book.query.get_or_404(book_id)

    if not book.is_published and not current_user.is_admin:
        abort(404)

    require_premium(current_user, 'books', book=book)
    if not can_user_access_book(current_user, book):
        flash('У вас нет доступа к этой книге. Обратитесь к администратору.', 'error')
        abort(403)

    chapters = Chapter.query.filter(Chapter.book_id == book_id, chapter_has_text()).order_by(Chapter.chap_num).all()

    if not chapters:
        return redirect(url_for('books.book_details', book_id=book_id))

    from app.books.reader_positions import current_position, position_document

    learner_preview = current_user.is_admin and request.args.get('preview') == 'learner'
    position = None if learner_preview else current_position(current_user.id, book_id)
    if not chapter_num:
        chapter_num = request.args.get('chapter', type=int)

    if not chapter_num and position:
        active_chapter = next((chapter for chapter in chapters if chapter.id == position.chapter_id), None)
        if active_chapter:
            text, _ = visible_chapter_text(book, active_chapter.text_raw)
            if text and (not position.revision or position.revision == sha256(text.encode()).hexdigest()):
                chapter_num = active_chapter.chap_num

    if not chapter_num:
        latest_progress = UserChapterProgress.query.filter_by(
            user_id=current_user.id
        ).join(Chapter).filter(
            Chapter.book_id == book_id, chapter_has_text()
        ).order_by(UserChapterProgress.updated_at.desc()).first()
        chapter_num = latest_progress.chapter.chap_num if latest_progress else 1

    current_chapter = next((chapter for chapter in chapters if chapter.chap_num == chapter_num), chapters[0])

    progress_by_chapter = {}
    if not learner_preview:
        progress_rows = db.session.query(UserChapterProgress).join(Chapter).filter(
            Chapter.book_id == book_id,
            UserChapterProgress.user_id == current_user.id,
            or_(
                UserChapterProgress.chapter_id == current_chapter.id,
                UserChapterProgress.offset_pct >= CHAPTER_COMPLETION_THRESHOLD,
            ),
        )
        progress_by_chapter = {row.chapter_id: row for row in progress_rows}
    completed_ids = {
        chapter_id for chapter_id, row in progress_by_chapter.items()
        if row.offset_pct is not None and row.offset_pct >= CHAPTER_COMPLETION_THRESHOLD
    }

    back_url = request.args.get('from')
    if back_url in ('daily_plan', 'linear_plan'):
        back_url = None  # tracking flag, not a URL
    if not back_url and request.endpoint != 'books.book_read' and request.referrer:
        referrer = _same_host_path(request.referrer)
        if referrer:
            referrer_path = urlsplit(referrer).path
            if referrer_path in {url_for('books.book_list'), url_for('books.book_details', book_id=book_id)}:
                back_url = referrer
            elif 'curriculum' in referrer_path or 'module' in referrer_path:
                back_url = referrer
    back_url = _safe_back_url(back_url, book_id)

    source = request.args.get('from')
    plan_mode = not learner_preview and (
        source == 'daily_plan'
        or (source == 'linear_plan' and request.args.get('slot') in ('reading', 'book'))
    )
    back_path = urlsplit(back_url).path
    return_label = 'Назад'
    if back_path == url_for('books.book_list'):
        return_label = 'К книгам'
    elif back_path == url_for('books.book_details', book_id=book_id):
        return_label = 'К книге'
    reader_query = {'from': back_url}
    if plan_mode:
        back_url = url_for('words.dashboard')
        return_label = 'К плану'
        reader_query = {'from': 'linear_plan', 'slot': 'reading'}
    if learner_preview:
        back_url = url_for('book_admin.edit_book', book_id=book_id)
        return_label = 'К редактору'
        reader_query = {'preview': 'learner'}
    chapter_text, text_truncated = visible_chapter_text(
        book, current_chapter.text_raw, admin=current_user.is_admin and not learner_preview,
    )

    from app.books.reader_vocabulary import book_context_allowed
    from app.modules.service import ModuleService

    chapter_revision = sha256(chapter_text.encode()).hexdigest() if chapter_text and not learner_preview else None
    phrase_url = None
    if chapter_revision and book_context_allowed(book) and ModuleService.is_module_enabled_for_user(current_user.id, 'study'):
        study_text, _ = visible_chapter_text(book, current_chapter.text_raw)
        if study_text == chapter_text:
            phrase_url = url_for('reader_words.save_selection', book_id=book.id, chapter=current_chapter.chap_num)

    from app.books.sentence_translation import MAX_SOURCE, chapter_sentences, translation_allowed

    sentence_url, sentence_ranges = None, []
    # Manual translations are served from the cache even without a configured provider.
    if translation_allowed(book, current_user):
        learner_text, learner_truncated = visible_chapter_text(book, current_chapter.text_raw)
        if learner_text and learner_text == chapter_text:
            sentence_ranges = [[row.paragraph, row.start, row.end]
                               for row in chapter_sentences(learner_text, truncated=learner_truncated)
                               if len(row.text) <= MAX_SOURCE]
            if sentence_ranges:
                sentence_url = url_for('api_books.translate_sentence', book_id=book.id,
                                       chapter_num=current_chapter.chap_num)

    requested_revision = request.args.get('reader_revision')
    requested_paragraph = request.args.get('reader_paragraph', type=int)
    context_paragraph = requested_paragraph if chapter_revision and requested_revision == chapter_revision else None
    context_missing = request.args.get('reader_quote_missing') == '1' or (
        requested_paragraph is not None and context_paragraph is None
    )
    example = grammar_book_example(current_user, book=book, chapter=current_chapter.chap_num)
    if example and example.revision == chapter_revision:
        if request.args.get('grammar_example') == example.topic.slug:
            context_paragraph = example.paragraph
            context_missing = False
        if back_path == url_for('grammar_lab.practice', topic_id=example.topic.id):
            return_label = 'К практике'  # noqa: RUF001 -- Russian reader label.
        elif back_path == url_for('grammar_lab.topic_detail', slug=example.topic.slug):
            return_label = 'К правилу'  # noqa: RUF001 -- Russian reader label.
    else:
        example = None

    index = chapters.index(current_chapter)
    first_named_chapter = next((
        chapter for chapter in chapters
        if re.match(r'^chapter\s+(?:I|1)(?=$|[\s.:—–-])', (chapter.title or '').strip(), re.IGNORECASE)
    ), None)
    from app.books.progress import compute_book_progress_percent
    from app.books.reader_word_lookup import chapter_word_highlights

    highlights = chapter_word_highlights(chapter_text, current_user.id) if chapter_revision else {}
    book_progress = compute_book_progress_percent(current_user.id, book_id, db) if not learner_preview else 0
    return render_template(
        'books/reader_simple.html', book=book, chapters=chapters, current_chapter=current_chapter,
        previous_chapter=chapters[index - 1] if index else None,
        next_chapter=chapters[index + 1] if index + 1 < len(chapters) else None,
        chapter_text=chapter_text, text_truncated=text_truncated,
        chapter_progress=progress_by_chapter.get(current_chapter.id), completed_ids=completed_ids,
        part_number=index + 1, book_progress=book_progress,
        learner_preview=learner_preview, can_track_reading=bool(chapter_text) and not learner_preview, back_url=back_url,
        plan_mode=plan_mode, reader_query=reader_query, return_label=return_label,
        first_named_chapter=first_named_chapter,
        chapter_revision=chapter_revision, phrase_url=phrase_url,
        reader_preferences=reader_preferences_document(current_user.reader_preferences), reader_highlights=highlights,
        reader_position=position_document(position),
        reader_position_url=(url_for('books_api.save_reader_position', book_id=book_id, chapter_num=current_chapter.chap_num)
                             if chapter_revision and visible_chapter_text(book, current_chapter.text_raw)[0] == chapter_text else None),
        sentence_url=sentence_url, sentence_ranges=sentence_ranges,
        context_paragraph=context_paragraph, context_missing=context_missing,
        context_offset=request.args.get('reader_offset', type=int) if context_paragraph is not None else None,
        grammar_example=example,
    )


@books.route('/books/<int:book_id>/finish-reading', methods=['POST'])
@login_required
def finish_book_reading(book_id):
    """Mark the submitted chapter as fully read and return to book details."""
    book = Book.query.get_or_404(book_id)

    if not book.is_published and not current_user.is_admin:
        abort(404)

    require_premium(current_user, 'books', book=book)
    if not can_user_access_book(current_user, book):
        flash('У вас нет доступа к этой книге. Обратитесь к администратору.', 'error')
        abort(403)

    chapter_id = request.form.get('chapter_id', type=int)
    chapter = None
    if chapter_id is not None:
        chapter = Chapter.query.filter_by(id=chapter_id, book_id=book_id).first()
        if chapter is None:
            abort(404)
    if chapter is None:
        chapter = (
            Chapter.query
            .filter_by(book_id=book_id)
            .order_by(Chapter.chap_num.desc())
            .first()
        )
    if chapter is None:
        flash('В этой книге пока нет глав для чтения.', 'warning')
        return redirect(url_for('books.book_details', book_id=book_id))

    from app.achievements.services import AchievementService, StatisticsService
    from app.books.models import UserChapterProgress
    from app.books.progress import apply_chapter_completion_effects, get_book_completion_state
    from app.books.reading_session import CHAPTER_COMPLETION_THRESHOLD

    last_chapter = (
        Chapter.query
        .filter_by(book_id=book_id)
        .order_by(Chapter.chap_num.desc())
        .first()
    )
    chapters_to_finish = [chapter]
    if last_chapter is not None and chapter.id == last_chapter.id:
        chapters_to_finish = (
            Chapter.query
            .filter(
                Chapter.book_id == book_id,
                Chapter.chap_num <= chapter.chap_num,
            )
            .order_by(Chapter.chap_num)
            .all()
        )

    completed_now = []
    for finish_chapter in chapters_to_finish:
        progress = (
            db.session.query(UserChapterProgress)
            .filter_by(user_id=current_user.id, chapter_id=finish_chapter.id)
            .with_for_update()
            .first()
        )
        was_incomplete = not progress or (progress.offset_pct or 0.0) < CHAPTER_COMPLETION_THRESHOLD
        if progress is None:
            progress = UserChapterProgress(
                user_id=current_user.id,
                chapter_id=finish_chapter.id,
                offset_pct=1.0,
            )
            db.session.add(progress)
        else:
            progress.offset_pct = 1.0
            progress.updated_at = datetime.now(timezone.utc)
        db.session.flush()

        if was_incomplete:
            apply_chapter_completion_effects(current_user.id, book_id, finish_chapter, db)
            completed_now.append(finish_chapter.id)

    completion_state = get_book_completion_state(current_user.id, book_id, db)
    db.session.commit()

    if completed_now:
        try:
            stats = StatisticsService.get_or_create_statistics(current_user.id)
            AchievementService.check_book_achievements(current_user.id, stats)
        except Exception:
            logger.warning(
                "book achievement check failed user=%s book=%s",
                current_user.id, book_id, exc_info=True,
            )

    if completion_state['is_completed']:
        flash('Книга прочитана. Выберите следующую книгу для плана дня.', 'success')
    else:
        flash('Глава отмечена как прочитанная.', 'success')
    logger.info(
        "finish-reading user=%s book=%s chapter=%s completed_now=%s book_completed=%s",
        current_user.id, book_id, chapter.id, len(completed_now), completion_state['is_completed'],
    )
    return redirect(url_for('books.book_details', book_id=book_id))


@books.route('/books')
@login_required
def book_list():
    from app.books.short_readings import reading_catalogue_order

    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 10, type=int)

    sort_by = request.args.get('sort', 'learning')
    sort_order = request.args.get('order', 'asc')

    search_query = request.args.get('search', '')
    level_filter = request.args.get('level', '')
    letter_filter = request.args.get('letter', '')

    query = db.select(Book)

    if not current_user.is_admin:
        query = query.where(Book.is_published == True)

    query = query.where(accessible_books_filter(current_user))

    if search_query:
        search_term = f"%{search_query}%"
        # Search in both title and author
        query = query.where(
            db.or_(
                Book.title.ilike(search_term),
                Book.author.ilike(search_term)
            )
        )

    if level_filter:
        query = query.where(Book.level == level_filter)

    if letter_filter:
        # Filter by first letter of title
        query = query.where(Book.title.ilike(f"{letter_filter}%"))

    if sort_by == 'learning':
        query = query.order_by(*reading_catalogue_order())
    elif sort_by == 'title':
        query = query.order_by(Book.title.desc() if sort_order == 'desc' else Book.title)
    elif sort_by == 'author':
        query = query.order_by(Book.author.desc() if sort_order == 'desc' else Book.author)
    elif sort_by == 'level':
        query = query.order_by(Book.level.desc() if sort_order == 'desc' else Book.level)
    elif sort_by == 'unique_words':
        query = query.order_by(Book.unique_words.desc() if sort_order == 'desc' else Book.unique_words)
    else:
        # Default sorting
        query = query.order_by(Book.title)
        sort_by = 'title'
        sort_order = 'asc'

    pagination = db.paginate(
        query,
        page=page,
        per_page=per_page,
        error_out=False
    )

    book_items = pagination.items

    book_stats = {}

    if book_items and current_user.is_authenticated:
        book_ids = [book.id for book in book_items]

        # Один запрос для всех книг
        bulk_stats_query = db.select(
            word_book_link.c.book_id,
            UserWord.status,
            func.count().label('count')
        ).select_from(
            word_book_link
        ).join(
            UserWord,
            (word_book_link.c.word_id == UserWord.word_id) &
            (UserWord.user_id == current_user.id)
        ).where(
            word_book_link.c.book_id.in_(book_ids)
        ).group_by(
            word_book_link.c.book_id,
            UserWord.status
        )

        bulk_results = db.session.execute(bulk_stats_query).all()

        # Инициализируем статистику для всех книг
        for book in book_items:
            book_stats[book.id] = {
                'total': book.unique_words or 0,
                'new': book.unique_words or 0,
                'learning': 0,
                'review': 0,
                'mastered': 0
            }

        # Обновляем статистику на основе результатов запроса
        for book_id, status, count in bulk_results:
            if book_id in book_stats and status in book_stats[book_id]:
                book_stats[book_id][status] = count
                # Вычитаем из 'new' если есть статус
                if status != 'new':
                    book_stats[book_id]['new'] -= count
    else:
        # Для неавторизованных пользователей или пустого списка
        for book in book_items:
            book_stats[book.id] = {
                'total': book.unique_words or 0,
                'new': book.unique_words or 0,
                'learning': 0,
                'review': 0,
                'mastered': 0
            }

    chapter_counts = {}
    book_reading_progress = {}
    if book_items:
        book_ids = [book.id for book in book_items]
        chapter_count_query = db.select(
            Chapter.book_id,
            func.count(Chapter.id).label('chapter_count')
        ).where(
            Chapter.book_id.in_(book_ids), chapter_has_text()
        ).group_by(Chapter.book_id)

        chapter_results = db.session.execute(chapter_count_query).all()
        for book_id, count in chapter_results:
            chapter_counts[book_id] = count

        if current_user.is_authenticated:
            from app.books.models import UserChapterProgress
            from app.books.progress import _progress_from_records, get_completed_book_ids

            completed_book_ids = get_completed_book_ids(current_user.id, book_ids, db)
            progress_rows = db.session.query(
                UserChapterProgress, Chapter
            ).join(
                Chapter, UserChapterProgress.chapter_id == Chapter.id
            ).filter(
                UserChapterProgress.user_id == current_user.id,
                Chapter.book_id.in_(book_ids),
            ).all()

            progress_map = {}
            for progress_record, chapter in progress_rows:
                entry = progress_map.setdefault(chapter.book_id, {
                    'records': [],
                    'last_chapter_num': chapter.chap_num,
                    'last_read': progress_record.updated_at,
                })
                entry['records'].append(progress_record)
                if (
                    progress_record.updated_at
                    and (entry['last_read'] is None or progress_record.updated_at > entry['last_read'])
                ):
                    entry['last_read'] = progress_record.updated_at
                    entry['last_chapter_num'] = chapter.chap_num

            for book_id, entry in progress_map.items():
                total_chapters = chapter_counts.get(book_id, 1) or 1
                pct = int(_progress_from_records(entry['records'], total_chapters))
                book_reading_progress[book_id] = {
                    'progress_pct': min(pct, 100),
                    'last_chapter_num': entry['last_chapter_num'],
                    'last_read': entry['last_read'],
                    'is_completed': book_id in completed_book_ids,
                }

    use_optimized = request.args.get('optimized', 'true').lower() == 'true'

    template = 'books/list_optimized.html' if use_optimized else 'books/list.html'

    return render_template(
        template,
        books=book_items,
        pagination=pagination,
        book_stats=book_stats,
        chapter_counts=chapter_counts,
        book_reading_progress=book_reading_progress,
        sort_by=sort_by,
        sort_order=sort_order
    )


@books.route('/books/<int:book_id>')
@login_required
def book_details(book_id):
    book = Book.query.get_or_404(book_id)

    if not book.is_published and not current_user.is_admin:
        abort(404)

    require_premium(current_user, 'books', book=book)
    if not can_user_access_book(current_user, book):
        flash('У вас нет доступа к этой книге. Обратитесь к администратору.', 'error')
        abort(403)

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

    status_counts = db.session.execute(word_stats_query).all()

    unique_words = book.unique_words or 0  # Handle None values
    word_stats = {
        'total': unique_words,
        'new': unique_words,  # По умолчанию все слова считаем новыми, потом вычтем изученные
        'learning': 0,
        'review': 0,  # Добавляем статус 'review'
        'mastered': 0
    }

    tracked_count = 0
    for status, count in status_counts:
        if status in word_stats and status != 'new':
            word_stats[status] = count
            tracked_count += count

    word_stats['new'] = max(0, unique_words - tracked_count)

    if book.unique_words and book.unique_words > 0:
        word_progress = int(((word_stats['mastered']) / book.unique_words) * 100)
    else:
        word_progress = 0

    from app.books.models import Chapter, UserChapterProgress
    from app.books.progress import compute_book_progress_percent, get_book_completion_state

    total_chapters = Chapter.query.filter_by(book_id=book_id).count()
    reading_progress = 0
    last_read_chapter = None
    book_completed = False

    if total_chapters > 0:
        user_chapters = db.session.query(
            UserChapterProgress, Chapter
        ).join(
            Chapter, UserChapterProgress.chapter_id == Chapter.id
        ).filter(
            Chapter.book_id == book_id,
            UserChapterProgress.user_id == current_user.id
        ).order_by(Chapter.chap_num).all()

        if user_chapters:
            latest_updated = None
            for progress_record, chapter in user_chapters:
                if latest_updated is None or (progress_record.updated_at and progress_record.updated_at > latest_updated):
                    latest_updated = progress_record.updated_at
                    last_read_chapter = chapter.chap_num

            reading_progress = int(compute_book_progress_percent(current_user.id, book_id, db))
            book_completed = get_book_completion_state(current_user.id, book_id, db)['is_completed']

    frequent_words_query = db.select(
        CollectionWords,
        word_book_link.c.frequency
    ).join(
        word_book_link,
        CollectionWords.id == word_book_link.c.word_id
    ).where(
        word_book_link.c.book_id == book_id
    ).order_by(
        desc(word_book_link.c.frequency)
    ).limit(20)

    frequent_words = db.session.execute(frequent_words_query).all()

    word_statuses = {}
    if frequent_words:
        word_ids = [word.id for word, _ in frequent_words]
        # Bulk query for user word statuses
        user_words = UserWord.query.filter(
            UserWord.user_id == current_user.id,
            UserWord.word_id.in_(word_ids)
        ).all()

        # Create status mapping
        for user_word in user_words:
            word_statuses[user_word.word_id] = user_word.status

        # Fill missing words with 'new' status
        for word_id in word_ids:
            if word_id not in word_statuses:
                word_statuses[word_id] = 'new'

    use_optimized = request.args.get('optimized', 'true').lower() in ['true', '1', 'yes']

    chapters = Chapter.query.filter(Chapter.book_id == book_id, chapter_has_text()).order_by(Chapter.chap_num).all()

    source_url = None
    if book.source_url:
        try:
            source = urlsplit(book.source_url)
            if source.scheme in ('http', 'https') and source.netloc:
                source_url = book.source_url
        except ValueError:
            pass

    from app.curriculum.book_courses import BookCourse

    book_courses = BookCourse.active_for_books([book.id]).all()
    template = 'books/details_optimized.html' if use_optimized else 'books/details.html'

    return render_template(
        template,
        book=book,
        word_stats=word_stats,
        progress=reading_progress,
        word_progress=word_progress,
        frequent_words=frequent_words,
        word_statuses=word_statuses,
        chapters=chapters,
        last_read_chapter=last_read_chapter,
        book_completed=book_completed,
        can_read_text=bool(chapters) and book_allows_text(book, admin=current_user.is_admin),
        source_url=source_url,
        book_courses=book_courses,
        index_status=chapter_index_status(book_id) if current_user.is_admin else None,
    )


@books.route('/books/<int:book_id>/words')
@login_required
def book_words(book_id):
    book = Book.query.get_or_404(book_id)

    if not book.is_published and not current_user.is_admin:
        abort(404)

    if not can_user_access_book(current_user, book):
        abort(403)

    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 50, type=int)
    status = request.args.get('status', type=int)

    query = db.session.query(CollectionWords, word_book_link.c.frequency).join(
        word_book_link,
        CollectionWords.id == word_book_link.c.word_id
    ).filter(
        word_book_link.c.book_id == book_id
    )

    if status is not None:
        from app.utils.db import status_to_string

        status_str = status_to_string(status)

        if status == 0:  # Новые слова
            # Слова без записи в UserWord
            subquery = db.select(UserWord.word_id).where(
                UserWord.user_id == current_user.id
            ).scalar_subquery()

            query = query.where(CollectionWords.id.not_in(subquery))
        elif status_str == 'mastered':
            # Derived threshold, not a stored status — a status equality filter
            # here could never match a row.
            from app.srs.counting import mastered_word_ids_subquery
            query = query.where(
                CollectionWords.id.in_(mastered_word_ids_subquery(current_user.id).subquery())
            )
        else:
            # Слова с определенным статусом
            query = query.join(
                UserWord,
                (CollectionWords.id == UserWord.word_id) &
                (UserWord.user_id == current_user.id)
            ).where(UserWord.status == status_str)

    sort_by = request.args.get('sort', 'frequency')
    sort_order = request.args.get('order', 'desc')

    if sort_by == 'frequency':
        query = query.order_by(
            desc(word_book_link.c.frequency) if sort_order == 'desc'
            else word_book_link.c.frequency
        )
    elif sort_by == 'english_word':
        query = query.order_by(
            CollectionWords.english_word.desc() if sort_order == 'desc'
            else CollectionWords.english_word
        )
    elif sort_by == 'level':
        query = query.order_by(
            CollectionWords.level.desc() if sort_order == 'desc'
            else CollectionWords.level
        )

    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    book_words = pagination.items

    word_ids = [item[0].id for item in book_words]
    from app.utils.db_utils import query_by_ids
    user_words = query_by_ids(
        UserWord.query.filter(UserWord.user_id == current_user.id),
        UserWord.word_id,
        word_ids,
    ) if word_ids else []

    from app.utils.db import string_to_status
    word_statuses = {uw.word_id: string_to_status(uw.status) for uw in user_words}

    for word_id in word_ids:
        if word_id not in word_statuses:
            word_statuses[word_id] = 0

    word_stats = {
        'total': book.unique_words or 0,
        'new': book.unique_words or 0,
        'learning': 0,
        'review': 0,
        'mastered': 0
    }

    stats_query = db.select(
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

    status_counts = db.session.execute(stats_query).all()

    tracked_count = 0
    for status_name, count in status_counts:
        if status_name in word_stats and status_name != 'new':
            word_stats[status_name] = count
            tracked_count += count

    word_stats['new'] = max(0, (book.unique_words or 0) - tracked_count)

    use_optimized = request.args.get('optimized', 'true').lower() in ['true', '1', 'yes']

    template = 'books/words_optimized.html' if use_optimized else 'books/words.html'

    return render_template(
        template,
        book=book,
        book_words=book_words,
        pagination=pagination,
        word_statuses=word_statuses,
        word_stats=word_stats,
        status=status,
        sort_by=sort_by,
        sort_order=sort_order
    )


@books.route('/books/<int:book_id>/add-to-queue', methods=['POST'])
@login_required
def add_book_to_queue(book_id):
    book = Book.query.get_or_404(book_id)

    if not book.is_published and not current_user.is_admin:
        abort(404)

    if not can_user_access_book(current_user, book):
        abort(403)

    words_query = db.select(
        CollectionWords.id
    ).join(
        word_book_link,
        CollectionWords.id == word_book_link.c.word_id
    ).where(
        word_book_link.c.book_id == book_id
    ).outerjoin(
        UserWord,
        (CollectionWords.id == UserWord.word_id) &
        (UserWord.user_id == current_user.id)
    ).where(
        UserWord.id.is_(None)  # Слова без записи в UserWord
    )

    word_ids = [row[0] for row in db.session.execute(words_query).all()]

    for word_id in word_ids:
        current_user.set_word_status(word_id, 1)

    flash(f'Added {len(word_ids)} words from "{book.title}" to your learning queue.', 'success')
    return redirect(url_for('books.book_details', book_id=book_id))


@books.route('/edit-info/<int:book_id>', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_book_info(book_id):
    book = Book.query.get_or_404(book_id)

    class BookInfoForm(FlaskForm):
        title = StringField('Title', validators=[DataRequired(), Length(max=255)])
        author = StringField('Author', validators=[Optional(), Length(max=255)])
        level = SelectField('Book Level', choices=[
            ('', 'Not specified'),
            ('A1', 'A1 - Beginner'),
            ('A2', 'A2 - Elementary'),
            ('B1', 'B1 - Intermediate'),
            ('B2', 'B2 - Upper Intermediate'),
            ('C1', 'C1 - Advanced')
        ], default='')
        submit = SubmitField('Save Changes')

    form = BookInfoForm()
    # Preserve legacy CEFR values (e.g. C2) so unrelated edits don't downgrade them.
    canonical_level_values = {choice[0] for choice in form.level.choices}
    if book.level and book.level not in canonical_level_values:
        form.level.choices = [(book.level, f'{book.level} (legacy)')] + list(form.level.choices)

    if request.method == 'GET':
        # Pre-populate the form with existing values
        form.title.data = book.title
        form.author.data = book.author
        form.level.data = book.level

    if form.validate_on_submit():
        try:
            # Update basic book info
            book.title = form.title.data
            book.author = form.author.data
            book.level = form.level.data

            # Save changes
            db.session.commit()
            flash('Информация о книге успешно обновлена!', 'success')
            return redirect(url_for('books.book_details', book_id=book.id))

        except Exception as e:
            db.session.rollback()
            flash(f'Ошибка обновления информации о книге: {str(e)}', 'danger')

    return render_template('books/edit_info.html', form=form, book=book)


@books.route('/edit-info-with-cover/<int:book_id>', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_book_info_with_cover(book_id):
    book = Book.query.get_or_404(book_id)
    form = BookContentForm(obj=book)
    # Preserve legacy CEFR values (e.g. C2) so unrelated edits don't downgrade them.
    canonical_level_values = {choice[0] for choice in form.level.choices}
    if book.level and book.level not in canonical_level_values:
        form.level.choices = [(book.level, f'{book.level} (legacy)')] + list(form.level.choices)

    if request.method == 'GET':
        # Pre-populate the form with existing values
        form.title.data = book.title
        form.author.data = book.author
        form.level.data = book.level

    if form.validate_on_submit():
        try:
            # Update basic book info
            book.title = form.title.data
            book.author = form.author.data
            book.level = form.level.data

            # Process cover image if uploaded
            if form.cover_image.data and hasattr(form.cover_image.data, 'filename') and form.cover_image.data.filename:
                cover_filename = save_cover_image(form.cover_image.data)
                if cover_filename:
                    # Remove old cover if exists
                    if book.cover_image:
                        old_cover_path = os.path.join('app/static', book.cover_image)
                        if os.path.exists(old_cover_path):
                            try:
                                os.remove(old_cover_path)
                            except Exception as e:
                                logger.error(f"Error removing old cover: {str(e)}")

                    book.cover_image = cover_filename

            # Save changes
            db.session.commit()
            flash('Информация о книге успешно обновлена!', 'success')
            return redirect(url_for('books.book_details', book_id=book.id))

        except Exception as e:
            db.session.rollback()
            flash(f'Ошибка обновления информации о книге: {str(e)}', 'danger')

    return render_template('books/edit_info_with_cover.html', form=form, book=book)


@books.route('/books/<int:book_id>/edit')
@login_required
@admin_required
def book_edit(book_id):
    return redirect(url_for('books.edit_book_info', book_id=book_id))
