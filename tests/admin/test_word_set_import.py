"""Admin JSON import of a word set: preview → apply, in place, audit-logged."""
from __future__ import annotations

import io
import json
import re
import uuid
from html import unescape

import pytest

from app.admin.audit import AdminAuditLog
from app.admin.services.word_set_import import (
    StaleImportError,
    WordSetImportError,
    apply_import,
    parse_document,
    plan_import,
)
from app.study.models import LIVING_ENGLISH_COURSE, WordSet, WordSetQuizResult, WordSetWord
from app.utils.db import db as real_db
from app.words.models import CollectionWords


def _doc(slug=None, **overrides):
    suffix = uuid.uuid4().hex[:8]
    doc = {
        'slug': slug or f'le-idioms-food-{suffix}',
        'name': 'Идиомы: еда',
        'description': 'Три идиомы про простое и сложное',
        'level': 'A2',
        'course': 'living_english',
        'icon': '🍰',
        'accent': 'amber',
        'items': [
            {'english': f'a piece of cake {suffix}', 'russian': 'проще простого',
             'usage': 'нейтрально, о задаче или экзамене',
             'example': 'The test was a piece of cake.',
             'example_translation': 'Тест оказался проще простого.',
             'register': 'neutral', 'region': 'both'},
            {'english': f'not my cup of tea {suffix}', 'russian': 'не моё',
             'usage': 'вежливо о том, что не нравится', 'register': 'informal', 'region': 'UK'},
        ],
    }
    doc.update(overrides)
    return doc


class TestParse:
    def test_valid_document(self):
        doc = parse_document(json.dumps(_doc()))
        assert doc['course'] == LIVING_ENGLISH_COURSE
        assert doc['items'][0]['usage_note'] == 'нейтрально, о задаче или экзамене'

    @pytest.mark.parametrize('mutate, message', [
        (lambda d: d.update(slug='Bad Slug'), 'Слаг'),
        (lambda d: d.update(accent='#ff0000'), 'Акцент'),
        (lambda d: d.update(course='slang'), 'course'),
        (lambda d: d.update(items=[]), 'items'),
        (lambda d: d.update(age='16+'), 'возрастов'),
        (lambda d: d['items'][0].update(register='rude'), 'register'),
        (lambda d: d['items'][0].update(russian='  '), 'russian'),
        (lambda d: d['items'].append(dict(d['items'][0], english=d['items'][0]['english'].upper())), 'уже есть'),
    ])
    def test_rejects(self, mutate, message):
        doc = _doc()
        mutate(doc)
        with pytest.raises(WordSetImportError, match=message):
            parse_document(json.dumps(doc))

    def test_rejects_non_object(self):
        with pytest.raises(WordSetImportError):
            parse_document('[1]')
        with pytest.raises(WordSetImportError):
            parse_document(b'\xff\xfe')


class TestApply:
    def test_creates_a_draft_set_with_notes(self, db_session):
        doc = parse_document(json.dumps(_doc()))
        plan = plan_import(doc)
        assert plan['is_new'] and plan['counts']['added'] == 2 and plan['counts']['new_words'] == 2

        word_set, _ = apply_import(doc, plan['fingerprint'])
        real_db.session.commit()

        assert word_set.course == LIVING_ENGLISH_COURSE
        assert word_set.is_published is False
        entries = WordSetWord.query.filter_by(set_id=word_set.id).order_by(WordSetWord.order_index).all()
        assert [e.register for e in entries] == ['neutral', 'informal']
        assert entries[0].example_translation == 'Тест оказался проще простого.'
        words = [real_db.session.get(CollectionWords, e.word_id) for e in entries]
        # Expressions stay out of the public dictionary listings (item_type == 'word').
        assert {w.item_type for w in words} == {'idiom'}
        assert words[0].level == 'A2'

    def test_reupload_updates_in_place_and_keeps_progress(self, db_session, test_user):
        raw = _doc()
        doc = parse_document(json.dumps(raw))
        word_set, _ = apply_import(doc, plan_import(doc)['fingerprint'])
        real_db.session.commit()
        set_id = word_set.id
        first_entry_id = WordSetWord.query.filter_by(set_id=set_id, order_index=0).one().id
        dropped_word_id = WordSetWord.query.filter_by(set_id=set_id, order_index=1).one().word_id
        real_db.session.add(WordSetQuizResult(
            user_id=test_user.id, set_id=set_id, total_questions=4, correct_answers=4,
            score_percentage=100.0, time_taken=10,
        ))
        real_db.session.commit()

        raw['items'][0]['usage'] = 'новая пометка'
        raw['items'] = [raw['items'][0], {'english': f'break the ice {uuid.uuid4().hex[:6]}', 'russian': 'растопить лёд'}]
        raw['is_published'] = True
        doc = parse_document(json.dumps(raw))
        plan = plan_import(doc)
        assert plan['counts'] == {
            'added': 1, 'updated': 1, 'unchanged': 0, 'removed': 1,
            'new_words': 1, 'translation_differs': 0,
        }
        word_set, _ = apply_import(doc, plan['fingerprint'])
        real_db.session.commit()

        assert word_set.id == set_id
        assert word_set.is_published is True
        kept = WordSetWord.query.filter_by(set_id=set_id, order_index=0).one()
        assert kept.id == first_entry_id
        assert kept.usage_note == 'новая пометка'
        assert WordSetWord.query.filter_by(set_id=set_id, word_id=dropped_word_id).count() == 0
        # The dictionary row and the learner's results survive.
        assert real_db.session.get(CollectionWords, dropped_word_id) is not None
        assert WordSetQuizResult.query.filter_by(set_id=set_id, user_id=test_user.id).count() == 1

    def test_existing_dictionary_translation_is_not_rewritten(self, db_session):
        suffix = uuid.uuid4().hex[:8]
        word = CollectionWords(english_word=f'cool {suffix}', russian_word='прохладный', level='A1')
        real_db.session.add(word)
        real_db.session.commit()

        doc = parse_document(json.dumps(_doc(items=[{'english': f'Cool {suffix}', 'russian': 'круто'}])))
        plan = plan_import(doc)
        assert plan['items'][0]['dictionary'] == 'translation_differs'
        assert plan['items'][0]['word_id'] == word.id
        word_set, _ = apply_import(doc, plan['fingerprint'])
        real_db.session.commit()
        assert real_db.session.get(CollectionWords, word.id).russian_word == 'прохладный'
        # The set keeps the file's translation on its own row and serves it.
        entry = WordSetWord.query.filter_by(set_id=word_set.id, word_id=word.id).one()
        assert entry.translation == 'круто'
        from app.study.services import WordSetService
        assert [w.russian_word for w in WordSetService.get_words(word_set.id)] == ['круто']

    def test_set_translation_is_written_on_add_and_update(self, db_session):
        raw = _doc()
        doc = parse_document(json.dumps(raw))
        word_set, _ = apply_import(doc, plan_import(doc)['fingerprint'])
        real_db.session.commit()
        entries = WordSetWord.query.filter_by(set_id=word_set.id).order_by(WordSetWord.order_index).all()
        assert [e.translation for e in entries] == ['проще простого', 'не моё']
        entry_ids = [e.id for e in entries]

        # Same file again: nothing to do.
        plan = plan_import(doc)
        assert plan['counts']['unchanged'] == 2 and not plan['has_changes']

        # Only the set translation changes → one update, in place.
        raw['items'][1]['russian'] = 'не в моём вкусе'
        doc = parse_document(json.dumps(raw))
        plan = plan_import(doc)
        assert plan['counts']['updated'] == 1 and plan['counts']['unchanged'] == 1
        assert [it['membership'] for it in plan['items']] == ['unchanged', 'update']
        assert plan['has_changes']
        apply_import(doc, plan['fingerprint'])
        real_db.session.commit()

        entries = WordSetWord.query.filter_by(set_id=word_set.id).order_by(WordSetWord.order_index).all()
        assert [e.id for e in entries] == entry_ids
        assert entries[1].translation == 'не в моём вкусе'
        # A new dictionary row got the file's translation when created and
        # keeps it: changing the set's translation does not touch it.
        assert real_db.session.get(CollectionWords, entries[1].word_id).russian_word == 'не моё'

    def test_entry_imported_before_translations_existed_is_updated(self, db_session):
        raw = _doc()
        doc = parse_document(json.dumps(raw))
        word_set, _ = apply_import(doc, plan_import(doc)['fingerprint'])
        real_db.session.commit()
        WordSetWord.query.filter_by(set_id=word_set.id).update({'translation': None})
        real_db.session.commit()

        plan = plan_import(doc)
        assert plan['counts']['updated'] == 2

    def test_set_translation_change_invalidates_the_preview(self, db_session):
        doc = parse_document(json.dumps(_doc()))
        word_set, _ = apply_import(doc, plan_import(doc)['fingerprint'])
        real_db.session.commit()
        fingerprint = plan_import(doc)['fingerprint']

        WordSetWord.query.filter_by(set_id=word_set.id, order_index=0).update({'translation': 'иное'})
        real_db.session.commit()
        with pytest.raises(StaleImportError):
            apply_import(doc, fingerprint)

    def test_stale_preview_is_refused(self, db_session):
        raw = _doc()
        doc = parse_document(json.dumps(raw))
        word_set, _ = apply_import(doc, plan_import(doc)['fingerprint'])
        real_db.session.commit()
        fingerprint = plan_import(doc)['fingerprint']

        word_set.name = 'Переименован в админке'
        real_db.session.commit()
        with pytest.raises(StaleImportError):
            apply_import(doc, fingerprint)


class TestRoutes:
    def test_preview_then_apply(self, admin_client, db_session):
        raw = _doc()
        assert admin_client.get('/admin/word-sets/import').status_code == 200

        response = admin_client.post(
            '/admin/word-sets/import/preview',
            data={'file': (io.BytesIO(json.dumps(raw).encode('utf-8')), 'set.json')},
            content_type='multipart/form-data',
        )
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert 'Предпросмотр' in html
        assert WordSet.query.filter_by(slug=raw['slug']).first() is None

        fingerprint = re.search(r'name="fingerprint" value="([0-9a-f]+)"', html).group(1)
        document = unescape(re.search(r'<textarea name="document" hidden>(.*?)</textarea>', html, re.S).group(1))

        response = admin_client.post(
            '/admin/word-sets/import/apply',
            data={'fingerprint': fingerprint, 'document': document},
        )
        assert response.status_code == 302
        word_set = WordSet.query.filter_by(slug=raw['slug']).one()
        assert AdminAuditLog.query.filter_by(
            action='word_set.import', target_type='word_set', target_id=word_set.id,
        ).count() == 1

    def test_preview_prints_the_counts(self, admin_client, db_session):
        # ``plan.counts.update`` used to resolve to ``dict.update`` in Jinja.
        suffix = uuid.uuid4().hex[:8]
        word = CollectionWords(english_word=f'spill the beans {suffix}',
                               russian_word='рассыпать бобы, проболтаться', level='A2')
        real_db.session.add(word)
        real_db.session.commit()
        raw = _doc()
        doc = parse_document(json.dumps(raw))
        apply_import(doc, plan_import(doc)['fingerprint'])
        real_db.session.commit()

        raw['items'][0]['usage'] = 'другая пометка'
        raw['items'].append({'english': f'spill the beans {suffix}', 'russian': 'проболтаться'})
        response = admin_client.post(
            '/admin/word-sets/import/preview',
            data={'file': (io.BytesIO(json.dumps(raw).encode('utf-8')), 'set.json')},
            content_type='multipart/form-data',
        )
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert 'built-in method' not in html
        text = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', '', html))
        assert 'Добавится: 1 · обновится: 1 · без изменений: 1 · уберётся из набора: 0' in text
        assert 'Набор использует свой перевод' in text
        assert 'в словаре: рассыпать бобы, проболтаться' in text
        assert 'оставим словарный' not in text

    def test_invalid_file_is_rejected_without_writes(self, admin_client, db_session):
        raw = _doc(accent='neon')
        response = admin_client.post(
            '/admin/word-sets/import/preview',
            data={'file': (io.BytesIO(json.dumps(raw).encode('utf-8')), 'set.json')},
            content_type='multipart/form-data',
        )
        assert response.status_code == 422
        assert WordSet.query.filter_by(slug=raw['slug']).first() is None

    def test_learner_cannot_import(self, authenticated_client):
        assert authenticated_client.get('/admin/word-sets/import').status_code in (302, 403, 404)
