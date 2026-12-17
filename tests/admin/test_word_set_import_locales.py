"""Per-locale translations in the word-set JSON import.

Russian stays on the top-level fields; every other learner locale goes into
an optional ``translations`` object on the set and on each item. Regional
locales carry only what differs from their base.
"""
from __future__ import annotations

import copy
import io
import json
import re

import pytest

from app.admin.services.word_set_import import (
    StaleImportError,
    WordSetImportError,
    apply_import,
    parse_document,
    plan_import,
)
from app.study.models import WordSet, WordSetTranslation, WordSetWord, WordSetWordTranslation
from app.utils.db import db as real_db
from app.words.models import WordTranslation
from tests.admin.test_word_set_import import _doc


def _translated(**overrides):
    raw = _doc(**overrides)
    raw['translations'] = {
        'en': {'name': 'Food idioms', 'description': 'Easy and hard'},
        'es-ES': {'name': 'Modismos'},
        'es-419': {'description': 'Fácil y difícil'},
    }
    raw['items'][0]['translations'] = {
        'en': {'translation': 'very easy', 'usage': 'neutral', 'example_translation': 'The test was easy.'},
        'es-ES': {'translation': 'pan comido', 'usage': 'nota'},
        'es-419': {'usage': 'nota latinoamericana'},
    }
    raw['items'][1]['translations'] = {
        'en': {'translation': 'not my thing'},
        'es-ES': {'translation': 'no es lo mío'},
    }
    return raw


def _apply(raw):
    doc = parse_document(json.dumps(raw))
    word_set, plan = apply_import(doc, plan_import(doc)['fingerprint'])
    real_db.session.commit()
    return word_set, plan


def _entry_rows(word_set):
    rows = (
        real_db.session.query(WordSetWordTranslation)
        .join(WordSetWord, WordSetWord.id == WordSetWordTranslation.word_set_word_id)
        .filter(WordSetWord.set_id == word_set.id)
        .all()
    )
    return {(row.word_set_word_id, row.locale): row for row in rows}


class TestParse:
    def test_translations_are_optional(self):
        doc = parse_document(json.dumps(_doc()))
        assert doc['translations'] == {}
        assert all(item['translations'] == {} for item in doc['items'])

    def test_valid_translations(self):
        doc = parse_document(json.dumps(_translated()))
        assert doc['translations']['en'] == {'name': 'Food idioms', 'description': 'Easy and hard'}
        assert doc['items'][0]['translations']['es-419'] == {
            'translation': None, 'usage_note': 'nota latinoamericana', 'example_translation': None,
        }

    @pytest.mark.parametrize('mutate, message', [
        (lambda d: d['items'][0]['translations'].update(ru={'translation': 'x'}), 'основные поля'),
        (lambda d: d['items'][0]['translations'].update(de={'translation': 'x'}), 'локаль'),
        (lambda d: d['items'][0]['translations'].update({'fr-FR': 'x'}), 'объектом'),
        (lambda d: d['items'][0]['translations']['en'].update(note='x'), 'лишние ключи'),
        (lambda d: d['items'][0]['translations'].update({'fr-FR': {'usage': 'x'}}), 'нужен «translation»'),
        (lambda d: d['items'][1]['translations'].update({'pt-PT': {'usage': 'x'}}), 'ни здесь, ни в «pt-BR»'),
        (lambda d: d['items'][1]['translations'].update({'es-419': {}}), 'пуст'),
        (lambda d: d['translations'].update({'fr-FR': {'description': 'x'}}), 'нужен «name»'),
        (lambda d: d.update(translations=['en']), 'объектом'),
        (lambda d: d['items'][1]['translations']['en'].update(translation='Very easy'), 'повторяется'),
        (lambda d: d['items'][1]['translations'].update({'es-419': {'translation': 'pan  comido'}}), 'es-419'),
        (lambda d: d['items'][1].update(russian='Проще простого'), r'\(ru\)'),
    ])
    def test_rejects(self, mutate, message):
        raw = _translated()
        mutate(raw)
        with pytest.raises(WordSetImportError, match=message):
            parse_document(json.dumps(raw))

    def test_regional_override_that_differs_is_fine(self):
        raw = _translated()
        raw['items'][1]['translations']['es-419'] = {'translation': 'no es lo mío, che'}
        parse_document(json.dumps(raw))


class TestApply:
    def test_writes_set_and_entry_rows(self, db_session):
        word_set, plan = _apply(_translated())

        names = {row.locale: (row.name, row.description) for row in WordSetTranslation.query.filter_by(set_id=word_set.id)}
        assert names == {
            'en': ('Food idioms', 'Easy and hard'),
            'es-ES': ('Modismos', None),
            'es-419': (None, 'Fácil y difícil'),
        }
        rows = _entry_rows(word_set)
        assert len(rows) == 5
        assert {row.translation for row in rows.values()} == {
            'very easy', 'pan comido', None, 'not my thing', 'no es lo mío',
        }
        counts = {row['locale']: row for row in plan['locale_counts']}
        assert counts['en']['translated'] == 2 and counts['en']['added'] == 2
        assert counts['es-419']['translated'] == 2 and counts['es-419']['own'] == 1
        assert counts['es-419']['name'] == 'Modismos'

    def test_reupload_updates_in_place(self, db_session):
        raw = _translated()
        word_set, _ = _apply(raw)
        before = {key: row.id for key, row in _entry_rows(word_set).items()}

        changed = copy.deepcopy(raw)
        changed['items'][0]['translations']['en']['translation'] = 'super easy'
        del changed['items'][1]['translations']['es-ES']
        changed['translations']['en']['name'] = 'Idioms about food'
        doc = parse_document(json.dumps(changed))
        plan = plan_import(doc)
        counts = {row['locale']: row for row in plan['locale_counts']}
        assert counts['en']['updated'] == 1 and counts['es-ES']['removed'] == 1
        assert [c['change'] for c in plan['set_locale_changes']] == ['update']
        assert plan['has_changes']
        apply_import(doc, plan['fingerprint'])
        real_db.session.commit()

        after = _entry_rows(word_set)
        assert len(after) == 4
        kept = [key for key in after if key in before]
        assert all(after[key].id == before[key] for key in kept)
        assert {row.translation for row in after.values()} >= {'super easy', 'not my thing'}
        assert WordSetTranslation.query.filter_by(set_id=word_set.id, locale='en').one().name == 'Idioms about food'

    def test_same_file_twice_changes_nothing(self, db_session):
        raw = _translated()
        _apply(raw)
        plan = plan_import(parse_document(json.dumps(raw)))
        assert plan['has_changes'] is False

    def test_translation_edit_in_the_database_invalidates_the_preview(self, db_session):
        raw = _translated()
        word_set, _ = _apply(raw)
        raw['items'][0]['usage'] = 'другая пометка'
        doc = parse_document(json.dumps(raw))
        fingerprint = plan_import(doc)['fingerprint']

        row = next(iter(_entry_rows(word_set).values()))
        row.usage_note = 'edited by hand'
        real_db.session.commit()
        with pytest.raises(StaleImportError):
            apply_import(doc, fingerprint)

    def test_dropped_entry_takes_its_rows(self, db_session):
        raw = _translated()
        word_set, _ = _apply(raw)
        raw['items'] = raw['items'][:1]
        _apply(raw)
        assert {key[1] for key in _entry_rows(word_set)} == {'en', 'es-ES', 'es-419'}

    def test_dictionary_gloss_is_filled_only_where_missing(self, db_session):
        from app.curriculum.models import ExplanationLocale

        for code in ('ru', 'en'):
            if real_db.session.get(ExplanationLocale, code) is None:
                real_db.session.add(ExplanationLocale(code=code, name=code, enabled=True))
        real_db.session.commit()

        raw = _translated()
        word_set, _plan = _apply(raw)
        entries = WordSetWord.query.filter_by(set_id=word_set.id).order_by(WordSetWord.order_index).all()
        gloss = real_db.session.get(WordTranslation, (entries[0].word_id, 'en'))
        assert gloss is not None and gloss.translation == 'very easy' and gloss.status == 'published'
        # es-ES is not configured here: the dictionary cannot hold it.
        assert real_db.session.get(WordTranslation, (entries[0].word_id, 'es-ES')) is None

        gloss.translation = 'curated dictionary gloss'
        real_db.session.commit()
        raw['items'][0]['translations']['en']['translation'] = 'trivially easy'
        _apply(raw)
        assert real_db.session.get(WordTranslation, (entries[0].word_id, 'en')).translation == 'curated dictionary gloss'


class TestPreviewPage:
    def test_preview_shows_locale_counts(self, admin_client, db_session):
        raw = _translated()
        response = admin_client.post(
            '/admin/word-sets/import/preview',
            data={'file': (io.BytesIO(json.dumps(raw).encode('utf-8')), 'set.json')},
            content_type='multipart/form-data',
        )
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        table = re.search(r'<table[^>]*id="ws-import-locales".*?</table>', html, re.S).group(0)
        text = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', table))
        assert 'es-419 Modismos 2 / 2 1' in text
        assert 'en Food idioms 2 / 2 2' in text
        assert WordSet.query.filter_by(slug=raw['slug']).first() is None
