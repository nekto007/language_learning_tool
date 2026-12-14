"""Course word CSV import is previewed, scoped and audited."""
import csv
from io import BytesIO, StringIO

import pytest
from bs4 import BeautifulSoup

from app.admin.audit import AdminAuditLog
from app.admin.services.word_translation_csv import COLUMNS
from app.curriculum.models import CEFRLevel, ExplanationLocale, Lessons, Module
from app.words.course_vocabulary import word_translation_coverage
from app.words.models import CollectionWords, WordTranslation


ROOT = '/admin/course-v2/translations/words'


@pytest.fixture
def course_word(db_session):
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=False))
    level = CEFRLevel(code='A0', name='Pre-A1', order=-1)
    word = CollectionWords(english_word='spell', russian_word='произнести по буквам')
    db_session.add_all([level, word])
    db_session.flush()
    module = Module(level_id=level.id, number=1, title='Letters', curriculum_version=2)
    db_session.add(module)
    db_session.flush()
    db_session.add(Lessons(
        module_id=module.id, number=1, type='vocabulary', title='Letters',
        content={'words': [{'dictionary_id': word.id, 'english': 'spell', 'russian': word.russian_word,
                            'example': 'Spell your name.'}]},
    ))
    db_session.flush()
    return word


def upload(client, *rows, locale='fr-FR'):
    out = StringIO()
    writer = csv.writer(out)
    writer.writerow(COLUMNS)
    writer.writerows(rows)
    return client.post(ROOT, data={'locale': locale, 'scope': 'A0', 'action': 'preview',
                                  'file': (BytesIO(out.getvalue().encode()), 'words.csv')})


def csv_row(word, text, *, word_id=None, english='spell'):
    return [word.id if word_id is None else word_id, english, 'verb', word.russian_word,
            'Spell your name.', text, '', '']


def test_word_csv_preview_apply_and_stale_token(admin_client, admin_user, course_word):
    assert word_translation_coverage('A0', 'fr-FR') == (0, 1)
    download = admin_client.get(f'{ROOT}.csv?scope=A0&locale=fr-FR')
    assert download.status_code == 200 and 'Spell your name.' in download.text

    preview = upload(admin_client, csv_row(course_word, 'épeler'))
    assert preview.status_code == 200
    assert WordTranslation.query.count() == 0
    assert AdminAuditLog.query.filter(AdminAuditLog.action.like('%word_translations%')).count() == 0
    token = BeautifulSoup(preview.text, 'html.parser').select_one('input[name=preview_token]')['value']
    body = {'locale': 'fr-FR', 'scope': 'A0', 'action': 'apply', 'preview_token': token}
    assert admin_client.post(ROOT, data=body).status_code == 302
    assert word_translation_coverage('A0', 'fr-FR') == (1, 1)
    saved = WordTranslation.query.one()
    assert (saved.translation, saved.status, saved.updated_by) == ('épeler', 'published', admin_user.id)
    assert AdminAuditLog.query.filter_by(action='curriculum.v2.word_translations.fr-FR').count() == 1
    assert admin_client.post(ROOT, data=body).status_code == 409


@pytest.mark.parametrize('bad_prefix', ['=', '+', '@', '-'])
def test_word_csv_rejects_spreadsheet_formulas(admin_client, course_word, bad_prefix):
    response = upload(admin_client, csv_row(course_word, f'   {bad_prefix}formula'))
    assert response.status_code == 422 and 'формула' in response.text
    assert 'name="preview_token"' not in response.text


def test_word_csv_validation(admin_client, course_word):
    assert upload(admin_client, csv_row(course_word, 'épeler'), locale='zz').status_code == 400
    assert 'Неизвестный word_id' in upload(admin_client, csv_row(course_word, 'épeler', word_id=999999)).text
    assert 'Заполните перевод' in upload(admin_client, csv_row(course_word, '')).text
    assert 'Слово повторяется' in upload(admin_client, csv_row(course_word, 'un'), csv_row(course_word, 'deux')).text
    assert WordTranslation.query.count() == 0


def test_russian_enrollment_restores_authored_gloss_after_localized_csv(admin_client, course_word, test_user, db_session):
    from app.curriculum.services.vocabulary_enrollment import enroll_vocabulary
    from app.study.models import UserWord

    lesson = Lessons.query.filter_by(type='vocabulary').one()
    lesson.content = {'words': [{'english': 'syllable', 'russian': 'слог'}]}
    db_session.flush()
    preview = upload(admin_client, ['', 'syllable', 'noun', 'слог', '', 'syllabe', '', ''])
    assert preview.status_code == 200
    token = BeautifulSoup(preview.text, 'html.parser').select_one('input[name=preview_token]')['value']
    assert admin_client.post(ROOT, data={
        'locale': 'fr-FR', 'scope': 'A0', 'action': 'apply', 'preview_token': token,
    }).status_code == 302
    word = CollectionWords.query.filter_by(english_word='syllable').one()
    assert WordTranslation.query.filter_by(word_id=word.id, locale='fr-FR').one().translation == 'syllabe'
    counts, _ = enroll_vocabulary(test_user.id, lesson, {'syllable': 'new'})
    assert counts['new'] == 1
    assert word.russian_word == 'слог'
    assert {card.direction for card in UserWord.query.filter_by(
        user_id=test_user.id, word_id=word.id,
    ).one().directions} == {'eng-rus', 'rus-eng'}


def test_apply_preserves_structured_examples_and_saves_the_english_example_previewed(
    admin_client, course_word, db_session,
):
    import json

    from app.words.translations import extract_word_example, word_examples

    original = [{'ru': 'Мой пример.'}, {'en': 'A different example.', 'ru': 'Другой пример.'}]
    course_word.sentences = json.dumps(original)
    db_session.flush()
    row = csv_row(course_word, 'épeler')
    row[-2] = 'Épelez votre nom.'
    preview = upload(admin_client, row)
    assert preview.status_code == 200
    token = BeautifulSoup(preview.text, 'html.parser').select_one('input[name=preview_token]')['value']
    assert admin_client.post(ROOT, data={
        'locale': 'fr-FR', 'scope': 'A0', 'action': 'apply', 'preview_token': token,
    }).status_code == 302

    assert extract_word_example(course_word)[0] == 'Spell your name.'
    assert json.loads(course_word.sentences)[1:] == original
    assert word_examples(course_word, 'fr-FR', WordTranslation.query.one()) == 'Spell your name.|Épelez votre nom.'
