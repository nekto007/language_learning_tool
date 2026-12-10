"""The book indicator takes the persisted course-independent reading progress."""
from pathlib import Path

from bs4 import BeautifulSoup


def test_reader_book_progress_is_accessible_and_separate_from_offset_sampling() -> None:
    root = Path(__file__).resolve().parents[2]
    source = (root / 'app/templates/books/reader_simple.html').read_text(encoding='utf-8')
    markup = BeautifulSoup(source, 'html.parser')
    bar = markup.select_one('progress#book-progress')
    assert bar['max'] == '100' and bar['value'] == '{{ book_progress }}'
    assert bar['aria-label'] == 'Прогресс чтения книги'
    assert markup.select_one('#readingProgress') is None
    assert 'include_book_progress: true' in source
    assert 'Math.max(bookProgress.value, data.book_progress)' in source
    assert 'readingOffset = guardedReadingOffset(offset)' in source
