"""Preview and apply v2 course dictionary CSV files."""
import csv
import io
import json
from dataclasses import dataclass
from datetime import UTC, datetime

from app.utils.db import db
from app.words.course_vocabulary import CourseWord
from app.words.models import CollectionWords, WordTranslation
from app.words.translations import extract_word_example, word_locale_chain, word_translation_rows

COLUMNS = ('word_id', 'english', 'part_of_speech', 'russian', 'example', 'translation', 'example_translation', 'note')
MAX_CSV_BYTES = 192_000


@dataclass
class TranslationChange:
    term: CourseWord
    values: tuple[str, str, str]
    old: WordTranslation | None
    action: str


def _formula(text: str) -> bool:
    return text.lstrip("' \t\r\n").startswith(('=', '+', '@', '-'))


def _sheet_text(value: object) -> str:
    text = str(value) if value is not None else ''
    return "'" + text if _formula(text) else text


def _saved_rows(vocabulary: list[CourseWord], locale: str) -> dict[int, WordTranslation]:
    return {row.word_id: row for row in WordTranslation.query.filter(
        WordTranslation.word_id.in_(entry.word.id for entry in vocabulary if entry.word is not None),
        WordTranslation.locale == locale,
    ).all()}


def _existing_english_example(word: CollectionWords | None) -> str:
    return extract_word_example(word)[0].strip() if word is not None else ''


def _save_english_example(word: CollectionWords, english: str) -> None:
    raw = (word.sentences or '').strip()
    if not raw:
        word.sentences = english
        return
    if raw.startswith(('[', '{')):
        original = json.loads(raw)
        records = original if isinstance(original, list) else [original]
    else:
        _, russian = extract_word_example(word)
        records = [{'ru': russian}] if russian else []
    # Keep the new English example separate from the existing examples, since
    # their glosses may be for a different sentence.
    word.sentences = json.dumps([{'en': english}, *records], ensure_ascii=False)


def export_csv(vocabulary: list[CourseWord], locale: str) -> str:
    output = io.StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow(COLUMNS)
    saved = _saved_rows(vocabulary, locale)
    for entry in vocabulary:
        existing = saved.get(entry.word.id) if entry.word else None
        example = _existing_english_example(entry.word)
        writer.writerow(map(_sheet_text, (
            entry.word.id if entry.word else '',
            entry.english, entry.part_of_speech,
            entry.russian or (entry.word.russian_word if entry.word else ''), example or entry.example,
            existing.translation if existing else '',
            existing.example_translation if existing else '',
            existing.note if existing else '',
        )))
    return output.getvalue()


def preview_csv(data: bytes, vocabulary: list[CourseWord], locale: str) -> tuple[list[TranslationChange], list[str]]:
    entries = {row.english.casefold(): row for row in vocabulary}
    ids = {row.word.id: row for row in vocabulary if row.word is not None}
    saved = _saved_rows(vocabulary, locale)
    chain = word_locale_chain(locale)
    inherited = word_translation_rows(ids, chain[1]) if len(chain) > 1 else {}
    changes: list[TranslationChange] = []
    errors: list[str] = []
    seen = set()
    try:
        table = csv.DictReader(io.StringIO(data.decode('utf-8-sig'), newline=''), strict=True)
        if not table.fieldnames or tuple(table.fieldnames) != COLUMNS:
            return [], ['Столбцы CSV должны совпадать с выгрузкой.']
        for values in table:
            number = table.line_num
            if None in values or any(text is None for text in values.values()):
                errors.append(f'Строка {number}. Неверное число столбцов.')
                continue
            if any(_formula(values[name]) and not values[name].startswith("'") for name in COLUMNS[:-3]):
                errors.append(f'Строка {number}. В справочных столбцах найдена формула.')
                continue
            raw_id = values['word_id'].strip()
            english = values['english'].strip()
            term = entries.get(english.casefold()) or entries.get(english.removeprefix("'").casefold())
            if raw_id:
                match = ids.get(int(raw_id)) if raw_id.isascii() and raw_id.isdecimal() and len(raw_id) <= 10 else None
                if match is None or match is not term:
                    errors.append(f'Строка {number}. Неизвестный word_id или слово не совпадает с ID.')
                    continue
            if term is None:
                errors.append(f'Строка {number}. Слово отсутствует в выбранных модулях.')
                continue
            key = term.english.casefold()
            if key in seen:
                errors.append(f'Строка {number}. Слово повторяется.')
                continue
            seen.add(key)
            translated = tuple(values[name].strip() for name in COLUMNS[-3:])
            if not translated[0]:
                errors.append(f'Строка {number}. Заполните перевод.')
                continue
            if any(_formula(value) or '\x00' in value or len(value) > 2000 for value in translated):
                errors.append(f'Строка {number}. Недопустимый символ, формула или слишком длинный текст.')
                continue
            example = _existing_english_example(term.word)
            if translated[1]:
                if not (example or term.example):
                    errors.append(f'Строка {number}. У слова нет английского примера для перевода.')
                    continue
                if values['example'].strip() not in (example or term.example, _sheet_text(example or term.example)):
                    errors.append(f'Строка {number}. Английский пример изменился. Скачайте свежий CSV.')
                    continue
            old = saved.get(term.word.id) if term.word else None
            base = inherited.get(term.word.id) if term.word else None
            same_as_base = base and translated == (
                base.translation, base.example_translation or '', base.note or '',
            )
            if same_as_base:
                action = 'inherit' if old else 'unchanged'
            elif old is None:
                action = 'new'
            elif old.status == 'published' and (not translated[1] or example) and translated == (
                old.translation, old.example_translation or '', old.note or '',
            ):
                action = 'unchanged'
            else:
                action = 'changed'
            changes.append(TranslationChange(term, translated, old, action))
    except (UnicodeDecodeError, csv.Error):
        errors.append('Не удалось прочитать CSV в кодировке UTF-8.')
    return changes, errors


def preview_signature(changes: list[TranslationChange]) -> list:
    return [
        [item.term.english, item.term.word.id if item.term.word else None, item.action,
         item.old.updated_at.isoformat() if item.old else None]
        for item in changes
    ]


def apply_csv(changes: list[TranslationChange], locale: str, admin_id: int, level_code: str) -> int:
    applied = 0
    for change in changes:
        if change.action == 'unchanged':
            continue
        if change.action == 'inherit':
            db.session.delete(change.old)
        else:
            word = change.term.word
            if word is None:
                word = CollectionWords(
                    english_word=change.term.english.strip().lower(),
                    level=level_code, sentences=change.term.example or None,
                )
                db.session.add(word)
                db.session.flush()
            row = change.old or WordTranslation(word_id=word.id, locale=locale)
            row.translation, example, note = change.values
            if example and change.term.example and not _existing_english_example(word):
                _save_english_example(word, change.term.example)
            row.example_translation = example or None
            row.note = note or None
            row.status = 'published'
            row.updated_at = datetime.now(UTC)
            row.updated_by = admin_id
            db.session.add(row)
        applied += 1
    return applied
