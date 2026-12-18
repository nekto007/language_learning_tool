"""Per-book access control built on top of the ``books`` module gate.

Rules:

* Admins always pass.
* ``rights_status='public_domain'`` books are accessible to every registered
  user, regardless of whether the optional ``books`` module is enabled for
  them. Public-domain titles have no expiration concept.
* Publisher-granted free ``licensed`` titles require a non-expired licence.
* Other ``licensed`` and ``companion_only`` titles require the admin-granted
  ``books`` module *and* a non-expired licence.

Use :func:`can_user_access_book` for ad-hoc checks and
:func:`accessible_books_filter` to build a query expression that prunes a
``Book`` listing down to what the current user is allowed to see.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import and_, or_

from app.books.models import Book
from app.modules.service import ModuleService

# Books module code lives in ``app/modules/migrations.py`` initial seed.
BOOKS_MODULE_CODE = 'books'


def visible_books_filter(user) -> Any:
    """Publication AND rights gate for every user-facing book projection.

    Accept an explicit user so background jobs use the recipient's rights,
    never a request-local identity. Admins keep their draft preview access.
    """
    from sqlalchemy import and_

    rights = accessible_books_filter(user)
    if getattr(user, 'is_admin', False):
        return rights
    return and_(Book.is_published.is_(True), rights)


def books_section_visible(user) -> bool:
    """Should the user see the /books navigation link / catalog at all?

    A user with the ``books`` module is the obvious case. Users without the
    module still see the section if at least one published book is accessible
    under its public-domain or publisher-granted free licence.
    """
    if getattr(user, 'is_admin', False):
        return True
    if _user_has_books_module(user):
        return True
    return Book.query.filter(Book.is_published.is_(True), accessible_books_filter(user)).first() is not None


def _user_has_books_module(user) -> bool:
    if not getattr(user, 'is_authenticated', False):
        return False
    return ModuleService.is_module_enabled_for_user(user.id, BOOKS_MODULE_CODE)


def can_user_access_book(user, book: Book) -> bool:
    """Return True if ``user`` is allowed to read ``book``.

    Does NOT consider ``Book.is_published`` — drafts are still hidden via
    the existing ``is_published`` check on the route layer. This function
    only answers the rights / module question.
    """
    if book is None:
        return False
    if not getattr(user, 'is_authenticated', False):
        return False
    if getattr(user, 'is_admin', False):
        return True
    if book_premium_blocked(user, book):
        return False
    if book.rights_status == 'public_domain':
        return True
    # licensed / companion_only paths
    if book.license_is_expired:
        return False
    if book.rights_status == 'licensed' and getattr(book, 'is_free_access', False):
        return True
    return _user_has_books_module(user)


def accessible_books_filter(user) -> Any:
    """SQLAlchemy ``where`` expression matching books ``user`` can access.

    Combine with an ``is_published`` filter at the call site when listing for
    non-admins. Always returns an expression — never ``None`` — so the caller
    can ``query.where(accessible_books_filter(user))`` unconditionally.
    """
    if getattr(user, 'is_admin', False):
        # Admin: every row.
        return Book.id == Book.id

    # Anonymous users have no book access — mirror can_user_access_book so a
    # listing without @login_required can't expose the catalog (audit E-050).
    if not getattr(user, 'is_authenticated', False):
        return Book.id.is_(None)

    public_domain = Book.rights_status == 'public_domain'
    licensed_ok = or_(
        Book.expiration_date.is_(None),
        Book.expiration_date >= datetime.now(timezone.utc).date(),
    )
    if _user_has_books_module(user):
        rights = or_(public_domain, licensed_ok)
    else:
        rights = or_(public_domain, and_(Book.is_free_access.is_(True), Book.rights_status == 'licensed', licensed_ok))
    return and_(rights, premium_books_clause(user))


def book_premium_blocked(user: Any, book: Book | None) -> bool:
    """Premium «books» gate (inert while premium is off)."""
    if book is None:
        return False
    from app.premium.gates import premium_required_for

    return premium_required_for(user, 'books', book=book)


def premium_books_clause(user: Any) -> Any:
    """SQL twin of :func:`book_premium_blocked`, so listings match the open gate."""
    from app.premium.gates import books_scope, premium_required_for

    if not premium_required_for(user, 'books'):
        return Book.id == Book.id
    if books_scope() == 'all':
        return Book.id.is_(None)
    return Book.rights_status == 'public_domain'


def app_store_book_denial(user: Any, book: Book | None) -> str | None:
    """Apply the published learner policy even for administrative accounts."""
    if book is None or not book.is_published or not getattr(user, 'is_authenticated', False):
        return 'unavailable'
    if book_premium_blocked(user, book):
        return 'premium_required'
    if book.rights_status == 'public_domain':
        return None
    if book.rights_status != 'licensed':
        return 'channel_restricted'
    if book.license_is_expired:
        return 'expired'
    if not book.is_free_access and not _user_has_books_module(user):
        return 'access_revoked'
    if book.allowed_text_percent == 0:
        return 'text_unavailable'
    return None


def app_store_books_filter(user: Any) -> Any:
    if not getattr(user, 'is_authenticated', False):
        return Book.id.is_(None)
    licensed = and_(
        Book.rights_status == 'licensed',
        or_(Book.expiration_date.is_(None), Book.expiration_date >= datetime.now(timezone.utc).date()),
        or_(Book.allowed_text_percent.is_(None), Book.allowed_text_percent > 0),
    )
    if not _user_has_books_module(user):
        licensed = and_(licensed, Book.is_free_access.is_(True))
    return and_(Book.is_published.is_(True), or_(Book.rights_status == 'public_domain', licensed),
                premium_books_clause(user))


def app_store_book_audio_allowed(user: Any, book: Book) -> bool:
    if app_store_book_denial(user, book):
        return False
    if book.audio_rights_status == 'public_domain':
        return True
    return book.audio_rights_status == 'licensed' and (
        book.expiration_date is None or book.expiration_date >= datetime.now(timezone.utc).date()
    )
