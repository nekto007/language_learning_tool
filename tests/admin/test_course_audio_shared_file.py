"""One recording for several audio places of a lesson (file mode)."""
# ruff: noqa: F811 -- imported pytest fixtures are discovered by name.
from copy import deepcopy
from io import BytesIO

import pytest

from app.admin.services.curriculum_audio import course_audio_report
from app.admin.services.curriculum_publication import module_publication_check
from app.curriculum.models import CourseAudioAsset, Module
from tests.admin.test_course_audio_by_file import ROOT, import_module, lesson, upload
from tests.admin.test_curriculum_v2_import import authored_module, final_lesson, mp3_frames
from tests.admin.test_curriculum_v2_import import course_media as course_media

NAME = 'A2.14_s2_message.mp3'
TEXT = 'The salad is on the table by the door. Our bill is fourteen pounds.'


def question(prompt: str, options: list[str], *, text: str | None = None, name: str | None = NAME) -> dict:
    item = {'type': 'listening_choice', 'question': prompt, 'options': options, 'correct': options[0],
            'audio': None, 'audio_url': None}
    if text is not None:
        item['audio_text'] = text
    if name is not None:
        item['audio_file'] = name
    return item


def shared_doc(text: str = TEXT, *, second_text: str | None = None, first_lesson_name: str = 'A2.14_shadow.mp3'):
    final = final_lesson(2)
    final['content']['test_sections'].append({'title': 'Listening', 'exercises': [
        question('Where is the salad?', ['On the table', 'On the chair'], text=text),
        question('What is the bill?', ['Fourteen pounds', 'Forty pounds'], text=second_text),
        question('Who left the message?', ['A guest', 'A cook']),
    ]})
    return authored_module('A2', 14, lessons=[lesson(1, first_lesson_name), final])


def listening(module: Module) -> list[dict]:
    final = next(item for item in module.lessons if item.type == 'final_test')
    return final.content['test_sections'][-1]['exercises']


def test_one_recording_serves_every_place_of_the_lesson(admin_client, course_media) -> None:
    document = shared_doc()
    response = import_module(admin_client, document)
    assert response.status_code == 200 and 'повторяется' not in response.text
    module = Module.query.filter_by(number=14).one()

    report = course_audio_report(module)
    assert list(report.missing_files) == ['A2.14_shadow.mp3', NAME]
    assert report.declarations[NAME].text == TEXT
    assert len(report.shared_places[NAME]) == 2
    assert not any('в JSON не указан файл' in problem for problem in report.blockers)
    assert sum(NAME in problem for problem in report.blockers) == 1
    assert 'общая запись для 3 мест' in ' '.join(report.blockers)
    download = admin_client.get(f'{ROOT}/modules/{module.id}?tab=audio&download=missing').text
    assert download.count(NAME) == 1 and 'Одна запись для 3 мест урока №2.' in download
    assert TEXT in download

    assert upload(admin_client, module, [(BytesIO(mp3_frames()), NAME),
                                         (BytesIO(mp3_frames()), 'A2.14_shadow.mp3')]).status_code == 302
    assert CourseAudioAsset.query.filter_by(file_name=NAME).count() == 1
    urls = {item['audio_url'] for item in listening(module)}
    assert len(urls) == 1 and None not in urls
    assert not module_publication_check(module).blockers
    page = admin_client.get(f'{ROOT}/modules/{module.id}?tab=readiness').text
    assert 'Модуль готов к публикации' in page

    # The owner's text changed: the one recording is stale for every place that plays it.
    changed = deepcopy(document)
    changed['module']['lessons'][1]['content']['test_sections'][-1]['exercises'][0]['audio_text'] = 'Changed text.'
    assert import_module(admin_client, changed).status_code == 200
    report = course_audio_report(module)
    assert NAME in report.stale_files
    assert {item.get('audio_url') for item in listening(module)} == {None}
    assert sum('записан для старого текста' in problem for problem in module_publication_check(module).blockers) == 1


@pytest.mark.parametrize('second_text', [TEXT, 'Another recording text.'])
def test_two_places_with_text_cannot_share_a_name(admin_client, second_text) -> None:
    response = import_module(admin_client, shared_doc(second_text=second_text))
    assert response.status_code == 200
    assert f'имя файла {NAME} повторяется в модуле, и текст записи указан в нескольких местах' in response.text
    assert Module.query.count() == 0


def test_a_name_shared_across_lessons_stays_an_error(admin_client) -> None:
    response = import_module(admin_client, shared_doc(first_lesson_name=NAME))
    assert response.status_code == 200
    assert f'имя файла {NAME} повторяется в модуле (уроки №1, №2)' in response.text
    assert Module.query.count() == 0


def test_shared_name_without_any_text_is_an_error(admin_client) -> None:
    response = import_module(admin_client, shared_doc(text=None))
    assert response.status_code == 200 and f'нет текста для записи {NAME}' in response.text
    assert Module.query.count() == 0
