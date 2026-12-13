"""Private choice bindings for graders that still accept legacy rows."""

import json
from copy import deepcopy


def _at(document, path):
    for part in path:
        document = document[part]
    return document


def reconcile_choice_bindings(authored, content, *, grammar):
    """Keep authored option identities while adopting an approved answer edit."""
    from app.curriculum.content_fields import ANSWER_MIRRORS, ROW_ANCHORS
    from app.curriculum.grading import legacy_choice_index

    for binding in authored.choices:
        before = _at(authored.content, binding['path'])
        after = _at(content, binding['path'])
        if all(before.get(name) == after.get(name) for name in ANSWER_MIRRORS):
            continue
        index = legacy_choice_index(after, grammar=grammar)
        if index < 0:
            raise ValueError(f"Исправленный ответ не соответствует варианту {binding['key']}.")
        binding['correct_key'] = binding['option_keys'][index]
        binding['anchors'] = {name: after[name] for name in (*ROW_ANCHORS, *ANSWER_MIRRORS) if name in after}


def binding_matches(row, binding):
    if not isinstance(row, dict) or row.get(binding.get('field', 'options')) != binding['source']:
        return False
    if 'option_keys' in binding:
        from app.curriculum.content_fields import ANSWER_MIRRORS, ROW_ANCHORS

        return binding['anchors'] == {
            name: row[name] for name in (*ROW_ANCHORS, *ANSWER_MIRRORS) if name in row
        }
    return all(name in row and row[name] == value for name, value in binding['anchors'].items())


def keyed_content(lesson, content=None):
    """Overlay grading metadata on a private copy of the exact source rows."""
    if content is None:
        content = lesson.content if isinstance(lesson.content, dict) else {}
    bindings = getattr(lesson, 'content_keys', None)
    if not bindings:
        return content
    result = deepcopy(content)
    for binding in bindings['choices']:
        try:
            row = _at(result, binding['path'])
        except (KeyError, IndexError, TypeError):
            continue
        if not binding_matches(row, binding):
            continue
        row.update(_content_key=binding['key'], _option_keys=binding['option_keys'],
                   _correct_option_key=binding['correct_key'])
    for binding in bindings['selections']:
        try:
            row = _at(result, binding['path'])
        except (KeyError, IndexError, TypeError):
            continue
        if binding_matches(row, binding):
            row.update(_content_key=binding['key'], _selection_keys=binding['items'])
    return result


def keyed_rows(lesson, rows):
    """Recover bindings after the legacy validators or filters copy the rows."""
    bindings = getattr(lesson, 'content_keys', None)
    if not bindings or not bindings['choices']:
        return rows
    content = keyed_content(lesson)
    candidates = []
    for binding in bindings['choices']:
        try:
            row = _at(content, binding['path'])
        except (KeyError, IndexError, TypeError):
            continue
        if isinstance(row, dict) and row.get('_content_key') == binding['key']:
            candidates.append(row)

    bound = []
    used = set()
    for row in rows:
        def matches(candidate):
            fields = ('id', 'question', 'prompt', 'sentence', 'correct', 'correct_answer', 'answer', 'correct_index')
            return (candidate['options'] == row.get('options')
                    and all(candidate[field] == row[field] for field in fields if field in candidate and field in row))

        source = next((candidate for candidate in candidates if candidate['_content_key'] not in used
                       and matches(candidate)), None)
        if source is not None:
            used.add(source['_content_key'])
            row = {**row, **{key: source[key] for key in ('_content_key', '_option_keys', '_correct_option_key')}}
        bound.append(row)
    return bound


def structured_answer_keys(rows, questions, answers):
    """Snapshot native order tiles and match pairs before labels are discarded."""
    result = {}
    for row, question in zip(rows, questions):
        keys = row.get('_selection_keys')
        kind = question.get('input')
        if not keys or kind not in {'match', 'order'}:
            continue
        try:
            selected = json.loads(answers[question['id']])
            if kind == 'match':
                identities = {keys[int(left)]: keys[int(right)] for left, right in selected.items()}
            else:
                identities = [keys[int(index)] for index in selected]
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            # The normal grader handles malformed input and its existing error response.
            continue
        result[row['_content_key']] = {'selected': identities}
    return result
