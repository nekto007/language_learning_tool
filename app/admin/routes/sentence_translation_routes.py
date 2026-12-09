"""Manage the shared sentence translation catalogue."""

import json
import time
from collections.abc import Iterator
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

from flask import (
    Blueprint, Response, abort, current_app, flash, redirect, render_template, request, stream_with_context, url_for,
)
from flask.typing import ResponseReturnValue
from flask_login import current_user
from itsdangerous import BadData, URLSafeTimedSerializer

from app.admin.audit import log_admin_action
from app.admin.utils.decorators import admin_required
from app.books.models import Book, Chapter, SentenceTranslation
from app.books.sentence_translation import (
    MAX_SOURCE, MAX_TRANSLATION, chapter_sentences, normalize_sentence, sentence_hash, store_translation,
)
from app.utils.db import db
from app.utils.db_utils import chunk_ids

sentence_translation_bp = Blueprint('sentence_translations_admin', __name__, url_prefix='/sentence-translations')
_UPLOAD_LIMIT = 2 * 1024 * 1024


def _books() -> Any:
    return Book.query.filter_by(machine_translation_allowed=True).order_by(Book.title, Book.id)


def _records(book: Book) -> Iterator[dict]:
    chapters = Chapter.query.filter_by(book_id=book.id).order_by(Chapter.chap_num, Chapter.id)
    for chapter in chapters.yield_per(8):
        rows = list(chapter_sentences(chapter.text_raw))
        for index, row in enumerate(rows):
            yield {
                'source_hash': sentence_hash(row.text), 'source_text': normalize_sentence(row.text),
                'book_id': book.id, 'book_title': book.title, 'chapter': chapter.chap_num,
                'context': ' '.join(s.text for s in rows[max(0, index - 1):index + 2] if s != row),
            }


def _translations(hashes: Any) -> dict[str, SentenceTranslation]:
    return {row.source_hash: row for batch in chunk_ids(list(dict.fromkeys(hashes)))
            for row in SentenceTranslation.query.filter(SentenceTranslation.source_hash.in_(batch))}


def _book_rows(book: Book) -> list[dict]:
    rows = list(_records(book))
    saved = _translations(row['source_hash'] for row in rows)
    for row in rows:
        result = saved.get(row['source_hash'])
        row.update(translation=result.translation if result else '', origin=result.origin if result else '')
    return rows


@sentence_translation_bp.get('/')
@admin_required
def index() -> str:
    q = request.args.get('q', '').strip()[:255]
    kind = request.args.get('kind', '')
    only_missing = request.args.get('missing') == '1'
    books = _books()
    if q:
        from app.admin.utils.request_validators import escape_like

        books = books.filter(Book.title.ilike('%' + escape_like(q) + '%', escape='\\'))
    summary = []
    for book in books:
        if (kind == 'short' and not book.is_short_reading) or (kind == 'books' and book.is_short_reading):
            continue
        rows = _book_rows(book)
        manual = sum(row['origin'] == 'manual' for row in rows)
        machine = sum(row['origin'] == 'openai' for row in rows)
        missing = len(rows) - manual - machine
        if not only_missing or missing:
            summary.append((book, len(rows), manual, machine, missing))
    return render_template('admin/sentence_translations/index.html', summary=summary, q=q, kind=kind,
                           only_missing=only_missing)


@sentence_translation_bp.get('/<int:book_id>')
@admin_required
def detail(book_id: int) -> str:
    book = _books().filter(Book.id == book_id).first_or_404()
    return render_template('admin/sentence_translations/detail.html', book=book, rows=_book_rows(book))


@sentence_translation_bp.get('/download')
@sentence_translation_bp.get('/<int:book_id>/download')
@admin_required
def download(book_id: int | None = None) -> Response:
    books = [_books().filter(Book.id == book_id).first_or_404()] if book_id else _books()
    include_all = request.args.get('all') == '1'

    def lines() -> Iterator[str]:
        seen: set[str] = set()
        for book in books:
            for row in _book_rows(book):
                key = row['source_hash']
                if key in seen or (row['translation'] and not include_all):
                    continue
                seen.add(key)
                row.pop('origin')
                yield json.dumps(row, ensure_ascii=False) + '\n'

    return Response(stream_with_context(lines()), content_type='application/x-ndjson; charset=utf-8', headers={
        'Content-Disposition': 'attachment; filename="sentence-translations.jsonl"',
        'Cache-Control': 'private, no-store',
    })


def _parse_rows(data: bytes) -> tuple[dict[str, tuple[str, str]], list[tuple[int, str]], int]:
    entries: dict[str, tuple[str, str]] = {}
    rejected, skipped = [], 0
    for number, line in enumerate(data.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            item = json.loads(line.decode('utf-8-sig' if number == 1 else 'utf-8'))
            if not isinstance(item, dict):
                raise ValueError('Ожидается объект JSON.')
            source, translation = item.get('source_text'), item.get('translation')
            if not isinstance(source, str) or '\x00' in source or not normalize_sentence(source):
                raise ValueError('Заполните source_text.')
            source = normalize_sentence(source)
            key = sentence_hash(source)
            if item.get('source_hash') != key:
                raise ValueError('Хеш не совпадает с исходным текстом.')  # noqa: RUF001
            if not isinstance(translation, str) or len(translation.strip()) > MAX_TRANSLATION or '\x00' in translation:
                raise ValueError('Некорректное поле translation.')
            translation = translation.strip()
            if not translation:
                skipped += 1
                continue
            if key in entries and entries[key] != (source, translation):
                raise ValueError('В файле уже есть другой перевод этого предложения.')  # noqa: RUF001
            entries[key] = (source, translation)
        except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
            rejected.append((number, 'Строка не является UTF-8 JSON.'))
        except ValueError as exc:
            rejected.append((number, str(exc)))
    return entries, rejected, skipped


_STAGING_TTL = 1800


def _staging_dir() -> Path:
    folder = Path(current_app.instance_path) / 'sentence-translation-uploads'
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _stage(data: bytes) -> str:
    """Keep the previewed file server-side so Apply does not ask for it again."""
    folder = _staging_dir()
    cutoff = time.time() - _STAGING_TTL
    for stale in folder.glob('*.jsonl'):
        try:
            if stale.stat().st_mtime < cutoff:
                stale.unlink()
        except OSError:
            pass
    upload_id = uuid4().hex
    (folder / f'{upload_id}.jsonl').write_bytes(data)
    return upload_id


def _import(data: bytes, *, apply: bool) -> tuple[tuple[int, int, int, int, int], list[tuple[int, str]]]:
    entries, rejected, skipped = _parse_rows(data)
    saved = _translations(entries)
    inserted = updated = unchanged = 0
    for key, (source, translation) in entries.items():
        old = saved.get(key)
        if old is not None and old.origin == 'manual' and old.translation == translation:
            unchanged += 1
        else:
            inserted += int(old is None)
            updated += int(old is not None)
            if apply:
                store_translation(source, translation, origin='manual')
    return (inserted, updated, len(rejected), skipped, unchanged), rejected


_LABELS = ('Вставлено / будет вставлено', 'Обновлено / будет обновлено', 'Отклонено',
           'Пустых переводов', 'Без изменений')


@sentence_translation_bp.route('/upload', methods=['GET', 'POST'])
@admin_required
def upload() -> ResponseReturnValue:
    if request.method == 'GET':
        return render_template('admin/sentence_translations/upload.html')
    action = request.form.get('action')
    if action not in ('preview', 'apply'):
        abort(400)
    signer = URLSafeTimedSerializer(current_app.secret_key, salt='sentence-translation-import')
    if action == 'preview':
        file = request.files.get('file')
        if not file:
            abort(400, 'Выберите файл JSONL.')
        data = file.stream.read(_UPLOAD_LIMIT + 1)
        if len(data) > _UPLOAD_LIMIT:
            abort(413, 'Размер файла превышает 2 МБ.')
        counts, rejected = _import(data, apply=False)
        token = signer.dumps([current_user.id, sha256(data).hexdigest(), _stage(data)])
        return render_template('admin/sentence_translations/upload.html', counts=counts,
                               zip_labels=zip(_LABELS, counts, strict=True), rejected=rejected[:100],
                               preview_token=token)
    # Apply the exact file that was previewed: the token binds admin, digest and the staged copy.
    try:
        user_id, digest, upload_id = signer.loads(request.form.get('preview_token', ''), max_age=_STAGING_TTL)
    except (BadData, ValueError, TypeError):
        abort(409, 'Предпросмотр устарел. Загрузите файл ещё раз.')
    staged = _staging_dir() / f'{upload_id}.jsonl'
    if user_id != current_user.id or not isinstance(upload_id, str) or not upload_id.isalnum() or not staged.is_file():
        abort(409, 'Предпросмотр устарел. Загрузите файл ещё раз.')
    data = staged.read_bytes()
    if sha256(data).hexdigest() != digest:
        abort(409, 'Файл изменился. Загрузите файл ещё раз.')
    (inserted, updated, rejected_count, skipped, unchanged), _ = _import(data, apply=True)
    if inserted or updated:
        log_admin_action(current_user.id, 'sentence_translation.import', 'sentence_translation', required=True)
    if rejected_count:
        log_admin_action(current_user.id, 'sentence_translation.import_rejected', 'sentence_translation',
                         required=True)
    db.session.commit()
    staged.unlink(missing_ok=True)
    flash(f'Переводы загружены: добавлено {inserted}, обновлено {updated}, без изменений {unchanged}, '
          f'отклонено {rejected_count}, пустых {skipped}.', 'success' if not rejected_count else 'warning')
    return redirect(url_for('.index'))
