"""Explicit, restrictive book policy for the App Store reader."""
from datetime import datetime, time, timedelta, timezone
from functools import wraps
from typing import Any, Callable

from flask import Response, after_this_request, request

from app.api.errors import api_error
from app.books.access import app_store_book_denial
from app.books.models import Book

HEADER = 'X-LLT-Book-Policy'
APP_STORE_V1 = 'app_store_v1'


def app_store_request() -> bool:
    return request.headers.get(HEADER) == APP_STORE_V1


def book_policy_endpoint(function: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        version = request.headers.get(HEADER)

        @after_this_request
        def vary_book_policy(response: Response) -> Response:
            response.vary.update([HEADER, 'Authorization'])
            if version == APP_STORE_V1:
                response.headers[HEADER] = APP_STORE_V1
                response.headers['Cache-Control'] = 'private, no-store'
            return response

        if version is not None and version != APP_STORE_V1:
            return api_error('book_policy_unsupported', 'Book policy is unsupported', 400)
        return function(*args, **kwargs)

    return wrapped


def app_store_book_access(user: Any, book: Book | None, book_id: int) -> dict[str, Any]:
    reason = app_store_book_denial(user, book)
    visible = book is not None and book.is_published
    allowed = reason is None
    expires = None
    if allowed and book.rights_status == 'licensed' and book.expiration_date is not None:
        expires = datetime.combine(book.expiration_date, time.max, tzinfo=timezone.utc)
        try:
            expires += timedelta(microseconds=1)
        except OverflowError:
            pass
    return {
        'book_id': book_id,
        'decision': 'allowed' if allowed else 'denied',
        'reason': reason,
        'rights_status': book.rights_status if allowed else None,
        'policy_revision': str(book.text_policy_revision) if visible else None,
        'expires_at': expires.isoformat().replace('+00:00', 'Z') if expires else None,
        'offline_allowed': allowed and (book.is_public_domain or book.allowed_text_percent in (100, None)),
    }


def app_store_book_error(user: Any, book: Book | None, *, selection: bool = False) -> Any:
    reason = app_store_book_denial(user, book)
    if reason is None:
        return None
    if reason == 'unavailable':
        return api_error('book_not_found' if selection else 'not_found', 'Книга недоступна', 404)
    response, status = api_error('book_access_denied' if selection else 'forbidden', 'Книга недоступна', 403)
    payload = response.get_json()
    payload.update(reason=reason, text_access={
        'book_id': book.id, 'policy_revision': str(book.text_policy_revision), 'decision': 'denied',
    })
    return payload, status


def project_app_store_plan(plan: dict[str, Any], user: Any) -> dict[str, Any]:
    """Redact unreadable books from a response while keeping the plan obligations."""
    from app.daily_plan.linear.models import UserReadingPreference
    from app.utils.db import db

    sections = ('required', 'optional', 'setup', 'slots', 'baseline_slots')
    book_kinds = {'reading', 'book_course_lesson', 'book_course_practice', 'book_course'}
    book_ids = {
        item['data']['book_id'] for section in sections for item in (plan.get(section) or [])
        if item.get('kind') == 'reading' and isinstance((item.get('data') or {}).get('book_id'), int)
    }
    by_id = {book.id: book for book in Book.query.filter(Book.id.in_(book_ids))} if book_ids else {}
    denied = {book_id for book_id in book_ids if app_store_book_denial(user, by_id.get(book_id))}
    projected = dict(plan)
    for section in sections:
        if section not in plan:
            continue
        items = []
        for index, item in enumerate(plan[section] or []):
            kind = item.get('kind')
            book_id = (item.get('data') or {}).get('book_id')
            if kind not in book_kinds or (kind == 'reading' and book_id not in denied):
                items.append(item)
                continue
            completed = bool(item.get('completed'))
            items.append({
                'id': f'{section}:book-access:{index}',
                'kind': 'reading',
                'section': item.get('section', section),
                'title': 'Чтение завершено' if completed else 'Выбрать чтение',
                'subtitle': None,
                'url': None,
                'eta_minutes': 0 if completed else item.get('eta_minutes', 0),
                'completed': completed,
                'completion_signal': 'reading_gate',
                'data': {} if completed else {'book_selection_required': True},
            })
        projected[section] = items
    for field in ('book_to_read', 'suggested_books', 'book_course_lesson', 'book_course_practice'):
        if field in projected:
            projected[field] = None

    pref = db.session.execute(db.select(Book.id).join(
        UserReadingPreference, UserReadingPreference.book_id == Book.id,
    ).filter(UserReadingPreference.user_id == user.id)).scalar_one_or_none()
    if pref is not None and not any(
        (item.get('data') or {}).get('book_selection_required')
        for section in sections for item in projected.get(section, [])
    ):
        preferred = by_id.get(pref) if pref in by_id else db.session.get(Book, pref)
        if app_store_book_denial(user, preferred):
            from app.daily_plan.items.setup import build_setup_book_item
            if projected.get('mode') == 'unified' and not any(
                item.get('kind') == 'setup_book' for item in projected.get('setup', [])
            ):
                projected['setup'] = [*projected.get('setup', []), build_setup_book_item().to_dict()]
    return projected


def project_app_store_summary(summary: dict[str, Any], user: Any) -> dict[str, Any]:
    """The legacy activity summary contains titles without their source IDs."""
    from app.books.access import app_store_books_filter

    titles = summary.get('books_read') or []
    visible = {title for title, in Book.query.with_entities(Book.title).filter(
        Book.title.in_(titles), app_store_books_filter(user),
    )} if titles else set()
    return {**summary, 'books_read': [title for title in titles if title in visible],
            'books_read_count': len(titles), 'book_chapter_title': None}
