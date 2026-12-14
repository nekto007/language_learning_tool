import logging

from flask import Blueprint, jsonify, request
from flask_login import current_user
from sqlalchemy import func, or_

from app.api.book_policy import app_store_request, book_policy_endpoint
from app.api.decorators import api_auth_required
from app.api.errors import api_error
from app.utils.db import db
from app.utils.validators import WordStatus, validate_enum
from app.words.models import CollectionWords, WordTranslation

from app.words.translations import (
    BASE_LOCALE, available_word_ids, dictionary_word_available, learner_word_locale, word_translation_rows,
)

logger = logging.getLogger(__name__)

api_words = Blueprint('api_words', __name__)


def _translation_fields(
    word: CollectionWords, translations: dict[int, WordTranslation], locale: str,
) -> dict[str, str]:
    if locale == BASE_LOCALE and (word.russian_word or '').strip():
        return {'translation': word.russian_word, 'translation_locale': BASE_LOCALE}
    row = translations.get(word.id)
    return {'translation': row.translation, 'translation_locale': row.locale} if row else {}


@api_words.route('/words', methods=['GET'])
@api_auth_required
@book_policy_endpoint
def get_words():
    # Get query parameters
    status = request.args.get('status', type=int)
    book_id = request.args.get('book_id', type=int)
    topic_id = request.args.get('topic_id', type=int)
    collection_id = request.args.get('collection_id', type=int)
    letter = request.args.get('letter')
    search = request.args.get('search')
    page = request.args.get('page', 1, type=int)
    per_page = min(request.args.get('per_page', 50, type=int), 200)

    # Base query
    query = db.select(CollectionWords)

    # Apply filters
    if status is not None:
        from app.srs.counting import mastered_word_ids_subquery
        from app.study.models import UserWord
        from app.utils.db import status_to_string

        status_str = status_to_string(status)

        if status_str == 'mastered':
            # Derived threshold, not a stored status — see the subquery's docstring.
            new_system_words = mastered_word_ids_subquery(current_user.id).subquery()
        else:
            new_system_words = db.session.query(UserWord.word_id).filter(
                UserWord.user_id == current_user.id,
                UserWord.status == status_str
            ).subquery()

        query = query.filter(CollectionWords.id.in_(new_system_words))

    if book_id is not None:
        from app.books.access import app_store_books_filter, visible_books_filter
        from app.books.models import Book
        from app.words.models import word_book_link
        if db.session.query(Book.id).filter(Book.id == book_id, (app_store_books_filter(current_user) if app_store_request() else visible_books_filter(current_user))).first() is None:
            return api_error('not_found', 'Book not found', 404)
        query = query.join(
            word_book_link,
            CollectionWords.id == word_book_link.c.word_id
        ).where(word_book_link.c.book_id == book_id)

    if topic_id is not None:
        from app.words.models import TopicWord
        query = query.join(
            TopicWord,
            CollectionWords.id == TopicWord.word_id
        ).where(TopicWord.topic_id == topic_id)

    if collection_id is not None:
        from app.words.models import CollectionWordLink
        query = query.join(
            CollectionWordLink,
            CollectionWords.id == CollectionWordLink.word_id
        ).where(CollectionWordLink.collection_id == collection_id)

    if letter:
        query = query.where(CollectionWords.english_word.ilike(f"{letter}%"))

    if search:
        search_term = f"%{search}%"
        query = query.where(
            or_(
                CollectionWords.english_word.ilike(search_term),
                CollectionWords.russian_word.ilike(search_term)
            )
        )

    # Get total count
    count_query = db.select(func.count()).select_from(query.subquery())
    total = db.session.execute(count_query).scalar()

    # Stable pages across repeated dictionary searches and devices.
    query = query.order_by(func.lower(CollectionWords.english_word), CollectionWords.id)

    # Apply pagination
    query = query.limit(per_page).offset((page - 1) * per_page)

    # Execute query
    words = db.session.execute(query).scalars().all()

    # Calculate total pages
    total_pages = (total + per_page - 1) // per_page

    # Format response
    locale = learner_word_locale(current_user.id)
    translations = word_translation_rows((word.id for word in words), locale)
    word_list = []
    for word in words:
        word_status = current_user.get_word_status(word.id)

        word_list.append({
            'id': word.id,
            'english_word': word.english_word,
            'russian_word': word.russian_word,
            'status': word_status,
            'get_download': word.get_download,
            'sentences': word.sentences,
            **_translation_fields(word, translations, locale),
        })

    return jsonify({
        'words': word_list,
        'total': total,
        'page': page,
        'per_page': per_page,
        'total_pages': total_pages
    })


@api_words.route('/words/<int:word_id>', methods=['GET'])
@api_auth_required
@book_policy_endpoint
def get_word(word_id):
    word = CollectionWords.query.get_or_404(word_id)

    # Get books containing this word
    from app.books.models import Book
    from app.books.access import app_store_books_filter, visible_books_filter
    from app.words.models import word_book_link

    books_query = db.select(Book, word_book_link.c.frequency) \
        .join(word_book_link, Book.id == word_book_link.c.book_id) \
        .where(word_book_link.c.word_id == word_id, (app_store_books_filter(current_user) if app_store_request() else visible_books_filter(current_user)))

    books_result = db.session.execute(books_query).all()

    books = [{
        'id': book.id,
        'title': book.title,
        'frequency': frequency
    } for book, frequency in books_result]

    # Get user's status for this word
    status = current_user.get_word_status(word_id)

    from app.words.models import Topic, TopicWord
    topics_query = db.select(Topic).join(
        TopicWord, Topic.id == TopicWord.topic_id
    ).where(
        TopicWord.word_id == word_id
    ).order_by(Topic.name)

    topics = db.session.execute(topics_query).scalars().all()

    topics_list = [{
        'id': topic.id,
        'name': topic.name
    } for topic in topics]

    from app.words.models import Collection, CollectionWordLink
    collections_query = db.select(Collection).join(
        CollectionWordLink, Collection.id == CollectionWordLink.collection_id
    ).where(
        CollectionWordLink.word_id == word_id
    ).order_by(Collection.name)

    collections = db.session.execute(collections_query).scalars().all()

    collections_list = [{
        'id': collection.id,
        'name': collection.name
    } for collection in collections]

    locale = learner_word_locale(current_user.id)
    return jsonify({
        **_translation_fields(word, word_translation_rows([word.id], locale), locale),
        'id': word.id,
        'english_word': word.english_word,
        'russian_word': word.russian_word,
        'listening': word.listening,
        'sentences': word.sentences,
        'level': word.level,
        'brown': word.brown,
        'get_download': word.get_download,
        'status': status,
        'books': books,
        'topics': topics_list,
        'collections': collections_list
    })


@api_words.route('/update-word-status', methods=['POST'])
# CSRF protection REQUIRED - called from web interface with CSRF token
@api_auth_required
def update_word_status():
    if not request.is_json:
        return api_error('invalid_json', 'Invalid JSON format', 400)

    data = request.get_json()
    word_id = data.get('word_id')
    status = data.get('status')

    if not word_id or status is None:
        return api_error('missing_fields', 'Missing word_id or status', 400)

    word = CollectionWords.query.get(word_id)
    if not word:
        return api_error('not_found', 'Word not found', 404)

    if status in (1, 2, 3) and not dictionary_word_available(word.id, current_user.id):
        return api_error('translation_unavailable', 'У слова пока нет перевода на вашем языке.', 409)
    try:
        # Return what was actually stored: the word status is derived from the
        # card states, so echoing the requested value made the UI badge and the
        # database disagree from the moment of the write.
        user_word = current_user.set_word_status(word_id, status)

        return jsonify({
            'success': True,
            'status': user_word.status if user_word else 'new'
        })
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error updating word status: {e}")
        return api_error('server_error', 'Внутренняя ошибка сервера', 500)


@api_words.route('/batch-update-status', methods=['POST'])
# CSRF protection REQUIRED - called from web interface with CSRF token
@api_auth_required
def batch_update_status():
    """
    Batch update status for multiple words.

    Body:
        - word_ids: list of word IDs
        - status: 'new', 'learning', 'review', 'mastered'
        - deck_id (optional): ID of deck to add all words to
    """
    if not request.is_json:
        return api_error('invalid_json', 'Invalid JSON format', 400)

    data = request.get_json()
    word_ids = data.get('word_ids', [])
    status = data.get('status')
    deck_id = data.get('deck_id')  # Optional: deck to add words to

    if not word_ids or status is None:
        return api_error('missing_fields', 'Missing word_ids or status', 400)

    try:
        # Verify all words exist
        words = CollectionWords.query.filter(CollectionWords.id.in_(word_ids)).all()
        existing_ids = [word.id for word in words]
        words_dict = {w.id: w for w in words}

        if len(existing_ids) != len(word_ids):
            missing_ids = set(word_ids) - set(existing_ids)
            return api_error('not_found', f'Some words not found: {missing_ids}', 404)

        # Преобразуем строковый статус в числовой
        status_mapping = {
            'new': 0,
            'learning': 1,
            'review': 2,
            'mastered': 3
        }

        if status not in status_mapping:
            return api_error('invalid_status', f'Invalid status: {status}', 400)

        numeric_status = status_mapping[status]
        if (numeric_status > 0 or deck_id) and len(available_word_ids(
            word_ids, learner_word_locale(current_user.id),
        )) != len(set(word_ids)):
            return api_error('translation_unavailable', 'У некоторых слов пока нет перевода на вашем языке.', 409)

        # Update statuses
        for word_id in word_ids:
            current_user.set_word_status(word_id, numeric_status)

        # If deck_id provided, also add words to that deck
        deck_added_count = 0
        if deck_id:
            from app.study.services import DeckService
            for word_id in word_ids:
                word = words_dict.get(word_id)
                if word:
                    deck_word, error = DeckService.add_word_to_deck(
                        deck_id=deck_id,
                        user_id=current_user.id,
                        word_id=word_id,
                        custom_english=word.english_word,
                        custom_russian=word.russian_word,
                        custom_sentences=word.sentences
                    )
                    if not error:
                        deck_added_count += 1

        response = {
            'success': True,
            'updated_count': len(word_ids),
            'total_count': len(word_ids)
        }

        if deck_id:
            response['deck_added_count'] = deck_added_count

        return jsonify(response)

    except Exception as e:
        db.session.rollback()
        logger.error(f"Database error in batch update: {e}")
        return api_error('db_error', 'Ошибка базы данных', 500)


@api_words.route('/search')
@api_auth_required
def search_words():
    """API для поиска слов (используется в административном интерфейсе)"""
    term = request.args.get('term', '')

    # Отладочная информация

    if not term or len(term) < 2:
        return jsonify([])

    try:
        # Поиск слов по частичному совпадению
        search_term = f"%{term}%"
        words = CollectionWords.query.filter(
            or_(
                CollectionWords.english_word.ilike(search_term),
                CollectionWords.russian_word.ilike(search_term)
            )
        ).order_by(CollectionWords.english_word).limit(50).all()

        # Форматируем результат
        locale = learner_word_locale(current_user.id)
        translations = word_translation_rows((word.id for word in words), locale)
        result = [{
            **_translation_fields(word, translations, locale),
            'id': word.id,
            'english_word': word.english_word,
            'russian_word': word.russian_word,
            'level': word.level
        } for word in words]

        return jsonify(result)
    except Exception as e:
        logger.error(f"Error searching words: {e}")
        return api_error('server_error', 'Внутренняя ошибка сервера', 500)


# Добавьте этот endpoint в файл app/api/words.py

@api_words.route('/words/<int:word_id>/status', methods=['POST'])
# CSRF protection REQUIRED - called from web interface with CSRF token
@api_auth_required
def update_single_word_status(word_id):
    """
    Update status for a single word - endpoint used by templates.

    Body:
        - status: 'new', 'learning', 'review', 'mastered'
        - deck_id (optional): ID of deck to add word to
    """
    if not request.is_json:
        return api_error('invalid_json', 'Invalid JSON format', 400)

    data = request.get_json()
    status = data.get('status')
    deck_id = data.get('deck_id')  # Optional: deck to add word to

    if not status:
        return api_error('missing_fields', 'Missing status', 400)

    word = CollectionWords.query.get_or_404(word_id)

    if not validate_enum(status, WordStatus):
        return api_error('invalid_status', f'Invalid status: {status}', 400)

    try:
        # Преобразуем строковый статус в числовой
        status_mapping = {
            'new': 0,
            'learning': 1,
            'review': 2,
            'mastered': 3
        }

        numeric_status = status_mapping[status]

        if (numeric_status > 0 or deck_id) and not dictionary_word_available(word.id, current_user.id):
            return api_error('translation_unavailable', 'У слова пока нет перевода на вашем языке.', 409)

        # Use the updated method User.set_word_status
        current_user.set_word_status(word_id, numeric_status)

        # If deck_id provided, also add word to that deck
        deck_added = False
        deck_error = None
        if deck_id:
            from app.study.services import DeckService
            deck_word, error = DeckService.add_word_to_deck(
                deck_id=deck_id,
                user_id=current_user.id,
                word_id=word_id,
                custom_english=word.english_word,
                custom_russian=word.russian_word,
                custom_sentences=word.sentences
            )
            if error:
                # Not a critical error - word status was updated
                deck_error = error
            else:
                deck_added = True

        response = {
            'success': True,
            'status': status
        }

        if deck_id:
            response['deck_added'] = deck_added
            if deck_error:
                response['deck_message'] = deck_error

        return jsonify(response)
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error updating word status: {e}")
        return api_error('db_error', 'Database error', 500)


@api_words.route('/user-words-status', methods=['POST'])
# CSRF protection REQUIRED - called from web interface with CSRF token
@api_auth_required
def get_user_words_status():
    """Получить статусы слов пользователя для списка word_ids"""
    if not request.is_json:
        return api_error('invalid_json', 'Invalid JSON format', 400)

    data = request.get_json()
    word_ids = data.get('word_ids', [])

    if not word_ids:
        return jsonify({
            'success': True,
            'words': []
        })

    # Получаем статусы слов для пользователя
    from app.study.models import UserWord

    # Получаем все UserWord записи для данного пользователя и слов
    user_words = UserWord.query.filter(
        UserWord.user_id == current_user.id,
        UserWord.word_id.in_(word_ids)
    ).all()

    # Создаем словарь для быстрого доступа
    word_status_map = {}
    for uw in user_words:
        # Преобразуем строковый статус в строку для JS
        word_status_map[uw.word_id] = uw.status

    # Формируем ответ
    result = []
    for word_id in word_ids:
        status = word_status_map.get(word_id, 'new')
        result.append({
            'word_id': word_id,
            'status': status
        })

    return jsonify({
        'success': True,
        'words': result
    })
