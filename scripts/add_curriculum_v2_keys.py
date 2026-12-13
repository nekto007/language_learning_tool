#!/usr/bin/env python3
"""Assign stable keys to authored lessons. Run against a directory or JSON file."""

import argparse
import json
import os
import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path
from tempfile import NamedTemporaryFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.curriculum.content_fields import CONTENT_KEY, CORRECT_OPTION_KEY, read_authored_lesson
from app.curriculum.grading import legacy_choice_index

_PREFIXES = {
    'content': 'lesson', 'exercises': 'exercise', 'questions': 'question',
    'comprehension_questions': 'question', 'test_sections': 'section',
    'options': 'option', 'examples': 'example', 'pairs': 'pair', 'cards': 'card',
    'sentences': 'sentence', 'dialogue': 'line', 'vocabulary': 'word',
    'items': 'item', 'lines': 'line', 'sections': 'section',
}


def _existing(value):
    if isinstance(value, dict):
        if CONTENT_KEY in value:
            yield value[CONTENT_KEY]
        for item in value.values():
            yield from _existing(item)
    elif isinstance(value, list):
        for item in value:
            yield from _existing(item)


def add_keys(lesson):
    used = set(_existing(lesson))
    counters = Counter()
    count = 0

    def allocate(field, ref=None):
        nonlocal count
        prefix = _PREFIXES.get(field, re.sub(r'[^a-z0-9]+', '-', field.lower()).strip('-'))
        if not prefix or not prefix[0].isalpha():
            prefix = 'item'
        prefix = prefix[:35]
        if isinstance(ref, (int, str)) and not isinstance(ref, bool):
            slug = unicodedata.normalize('NFKD', str(ref)).encode('ascii', 'ignore').decode().lower()
            slug = re.sub(r'[^a-z0-9]+', '-', slug).strip('-')[:24]
            if slug and (candidate := f'{prefix}-{slug}') not in used:
                used.add(candidate)
                count += 1
                return candidate
        while True:
            counters[prefix] += 1
            candidate = prefix if prefix == 'lesson' and counters[prefix] == 1 else f'{prefix}-{counters[prefix]}'
            if candidate not in used:
                used.add(candidate)
                count += 1
                return candidate

    def walk(value, field, *, array_item=False):
        nonlocal count
        if isinstance(value, list):
            return [walk(item, field, array_item=True) for item in value]
        if isinstance(value, dict):
            if set(value) == {CONTENT_KEY, 'value'} and array_item:
                return value
            if CONTENT_KEY not in value:
                value[CONTENT_KEY] = allocate(field, value.get('id', value.get('ref')))
            for name, item in list(value.items()):
                if name not in {CONTENT_KEY, CORRECT_OPTION_KEY}:
                    value[name] = walk(item, name)
            if value.get('options') and CORRECT_OPTION_KEY not in value:
                options = value['options']
                index = legacy_choice_index(
                    {**value, 'options': [option['value'] for option in options]},
                    grammar=lesson.get('lesson_type', lesson.get('type')) == 'grammar',
                )
                if index >= 0:
                    value[CORRECT_OPTION_KEY] = options[index][CONTENT_KEY]
                    count += 1
            return value
        if array_item and value is not None:
            return {CONTENT_KEY: allocate(field), 'value': value}
        return value

    walk(lesson['content'], 'content')
    if isinstance(lesson.get('settings'), dict):
        walk(lesson['settings'], 'settings')
    read_authored_lesson(lesson)
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--check', action='store_true', help='Validate without writing files')
    args = parser.parse_args()
    paths = sorted(args.source.glob('*.json')) if args.source.is_dir() else [args.source]
    if not paths:
        parser.error('No module JSON files found')
    pending = []
    total = 0
    for path in paths:
        data = json.loads(path.read_text(encoding='utf-8'))
        added = 0
        for lesson in data['module']['lessons']:
            try:
                if args.check:
                    read_authored_lesson(lesson)
                else:
                    added += add_keys(lesson)
            except ValueError as error:
                parser.error(f'{path.name}, lesson {lesson.get("number")}: {error}')
        if added:
            pending.append((path, json.dumps(data, ensure_ascii=False, indent=2) + '\n'))
            total += added
    for path, content in pending:
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as output:
            temp_path = Path(output.name)
            try:
                output.write(content)
                output.close()
                temp_path.chmod(path.stat().st_mode & 0o777)
                os.replace(temp_path, path)
            finally:
                temp_path.unlink(missing_ok=True)
    print(f'{len(paths)} files checked, {len(pending)} changed, {total} keys added')


if __name__ == '__main__':
    main()
