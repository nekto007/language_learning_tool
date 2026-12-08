"""Load the immutable author package for the optional local self-check."""
import json
from pathlib import Path
from typing import Any

PACKAGE_ID = 'school-a1.lost-property'
VERSION = '0.1.0-draft.1'
PACKAGE_PATH = Path(__file__).with_name('content') / 'school-a1' / f'school-lost-property.v{VERSION}.json'
KINDS = {'matching', 'single_choice', 'exact_text'}
STATIC = Path(__file__).resolve().parents[1] / 'static'
STYLE_PATH = STATIC / 'css' / 'landing' / 'school-a1-pilot.css'
SCRIPT_PATH = STATIC / 'js' / 'school-a1-pilot.js'


def load_package() -> dict[str, Any]:
    package = json.loads(PACKAGE_PATH.read_text(encoding='utf-8'))
    if (package['schema_version'], package['package_id'], package['version']) != (1, PACKAGE_ID, VERSION):
        raise ValueError('School A1 package identity mismatch')
    activities = [activity for stage in package['stages'] for activity in stage['activities']]
    if not activities or len({activity['id'] for activity in activities}) != len(activities):
        raise ValueError('School A1 package needs unique activity IDs')
    if any(activity['kind'] not in KINDS for activity in activities):
        raise ValueError('Unsupported School A1 activity')
    return package

def load_assets() -> tuple[str, str]:
    """Embed fixed first-party assets in the same versioned page response."""
    return STYLE_PATH.read_text(encoding='utf-8'), SCRIPT_PATH.read_text(encoding='utf-8')


STARTER_PATH = PACKAGE_PATH.parents[1] / 'starter'


def _starter_activity(row: dict[str, Any]) -> dict[str, Any]:
    activity = {'id': row['id'], 'prompt_ru': row['prompt'], 'goals': []}
    if row['kind'] == 'matching':
        pairs = row['pairs']
        return {
            **activity, 'kind': 'matching',
            'left': [{'id': left, 'label': left} for left, _ in pairs],
            'right': [{'id': right, 'label': right} for _, right in reversed(pairs)],
            'pairs': [
                {'left_id': left, 'right_id': right, 'explanation_ru': f'{left} → {right}'}
                for left, right in pairs
            ],
            'match_label': 'Пара для',
            'match_incomplete': 'Выберите букву для каждой пары.',
            'explanation_ru': 'Все пары совпали.',
        }
    if row['kind'] == 'choice':
        return {
            **activity, 'kind': 'single_choice',
            'options': [{'id': value, 'label': value} for value in row['options']],
            'correct_option_id': row['accepted'][0], 'explanation_ru': row['feedback'],
            'option_language': 'ru', 'default_feedback_in_explanation': True,
        }
    if row['kind'] == 'text' and row['check'] == 'ascii_word_ignore_case_trim':
        review = row['review']
        detail = f"{review['word']} — {review['meaning']}. " if 'word' in review else ''
        return {
            **activity, 'kind': 'exact_text', 'accepted': row['accepted'],
            'answer_format': 'single_word', 'recheck_examples': [],
            'explanation_ru': detail + review['feedback'],
        }
    raise ValueError(f"Unsupported Starter activity: {row['id']}")


def load_starter() -> dict[str, Any]:
    """Adapt the fixed alphabet module to the existing in-tab exercise renderer."""
    module = json.loads((STARTER_PATH / f'starter-alphabet.v{VERSION}.json').read_text(encoding='utf-8'))
    first = json.loads((STARTER_PATH / f'starter-lesson-1.v{VERSION}.json').read_text(encoding='utf-8'))
    if (module['id'], module['version'], first['module'], first['version']) != (
        'starter.alphabet', VERSION, 'starter.alphabet', VERSION,
    ):
        raise ValueError('Starter package identity mismatch')
    reference = module['reference']
    lessons = module['lessons']
    if (
        ''.join(entry['upper'] for entry in reference['entries']) != 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'
        or len(lessons) != 6
        or sorted(letter for lesson in lessons for letter in lesson['new_letters']) != list('ABCDEFGHIJKLMNOPQRSTUVWXYZ')
    ):
        raise ValueError('Starter needs six lessons and all 26 letters')
    stages = []
    for lesson in lessons:
        if lesson['id'] == 'lesson-1':
            rows = [activity for stage in first['stages'] for activity in stage['activities']]
        else:
            rows = lesson['activities']
        examples = [
            f"{row['spelling']} — {row['meaning']}" for row in lesson.get('worked_examples', [])
        ]
        if 'worked_example' in lesson:
            example = lesson['worked_example']
            examples = [f"{example['word']} → {' · '.join(example['spell_letters'])}"]
        activities = [_starter_activity(activity) for activity in rows]
        if examples:
            # Show only one example at a time, in a collapsible help panel.
            for index, activity in enumerate(activities):
                activity['worked_example'] = examples[index % len(examples)]
        stages.append({
            'id': lesson['id'], 'title_ru': lesson['title'],
            'activities': activities,
        })
    ids = [row['id'] for stage in stages for row in stage['activities']]
    if len(set(ids)) != len(ids):
        raise ValueError('Starter needs unique activity IDs')
    alphabet = [{
        'upper': row['upper'], 'lower': row['lower'], 'name': row['name_guide'],
        'grapheme': row['sound_example']['grapheme'], 'example': row['sound_example']['word'],
        'note': row.get('learner_note'),
    } for row in reference['entries']]
    return {
        'version': VERSION, 'starter': True, 'title_ru': module['title'],
        'intro_ru': 'Шесть коротких уроков перед A1. На каждый уйдёт примерно 3–5 минут.',
        'conclusion_ru': module['finish'], 'alphabet': alphabet, 'alphabet_note': reference['note'], 'stages': stages,
        'continue_a1': module['continue_to_a1'],
        'checking': {'unlisted_ru': 'Сверьте ответ.'},
    }
