"""Adapter for moderated alternatives on objective web Translation items."""
from __future__ import annotations

from app.curriculum.grading import grade_translation_multi
from app.curriculum.models import Lessons


def supported_items(lesson: Lessons) -> list[dict]:
    content = lesson.content
    if lesson.type != 'translation' or not isinstance(content, dict) or content.get('mode') != 'guided':
        return []
    items = content.get('items')
    if not isinstance(items, list) or not items:
        return []
    # The existing projector drops malformed rows. An editable index must always
    # refer to the same authored row that generated the recorded rejection.
    if any(not isinstance(row, dict)
           or any(not isinstance(row.get(key), str) or not row[key].strip() for key in ('russian', 'english'))
           or not isinstance(row.get('alternatives', []), list)
           or any(not isinstance(value, str) for value in row.get('alternatives', []))
           for row in items):
        return []
    return items


def dispute_row(lesson: Lessons, question_id: str) -> dict | None:
    items = supported_items(lesson)
    if not question_id.isascii() or not question_id.isdecimal() or len(question_id) > 8:
        return None
    index = int(question_id)
    if not 0 <= index < len(items):
        return None
    row = items[index]
    if (lesson.content.get('learning_steps') or row.get('guided_key')
            or any(row.get(key) or lesson.content.get(key)
                   for key in ('target_construction', 'constraints', 'required_words'))):
        return None
    return row


def grade_item(row: dict, answer: str) -> dict:
    from app.curriculum.routes.lessons import _translation_items_from_content

    projected = _translation_items_from_content({'items': [row]})
    item = grade_translation_multi([answer], projected)['item_results'][0]
    return {'correct': item['correct'], 'expected': item['answer'], 'answer': item['user_answer']}
