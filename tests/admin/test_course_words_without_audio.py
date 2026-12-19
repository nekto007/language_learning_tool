"""Admin list of course words and phrases that still need a live recording.

The list is built from what a learner sees, so these tests set up lessons the
way the learner renderers read them and assert on the items without playable audio.
"""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from flask import current_app

from app.admin.audit import AdminAuditLog
from app.admin.services import course_words_audio_service as svc
from app.curriculum.models import CEFRLevel, Lessons, Module
from app.words.models import CollectionWords

PAGE = '/admin/audio/course-words'
EXPORT = '/admin/audio/course-words/export'


def _tag() -> str:
    return uuid.uuid4().hex[:8]


def _level(db_session, code: str, order: int) -> CEFRLevel:
    level = CEFRLevel.query.filter_by(code=code).first()
    if level is None:
        level = CEFRLevel(code=code, name=code, order=order)
        db_session.add(level)
        db_session.flush()
    return level


def _word(db_session, text: str, russian: str = 'перевод', audio: int | None = 0) -> CollectionWords:
    word = CollectionWords(english_word=f'{text}-{_tag()}', russian_word=russian, get_download=audio)
    db_session.add(word)
    db_session.flush()
    return word


def _module(db_session, level: CEFRLevel, number: int, published: bool = True, version: int = 2) -> Module:
    module = Module(
        level_id=level.id, number=number, title=f'Module {level.code}.{number}', curriculum_version=version,
        publication_status='published' if published else 'draft',
    )
    db_session.add(module)
    db_session.flush()
    return module


def _lesson(db_session, module: Module, number: int, lesson_type: str, **kwargs) -> Lessons:
    lesson = Lessons(module_id=module.id, number=number, order=number, title=f'L{number}', type=lesson_type, **kwargs)
    db_session.add(lesson)
    db_session.flush()
    return lesson


@pytest.fixture
def clip(app, db_session):
    """Give a dictionary word a real clip in static/audio, the way the vocabulary renderer looks for it."""
    created: list[Path] = []

    def make(word: CollectionWords) -> CollectionWords:
        name = f'tst_{_tag()}.mp3'
        path = Path(current_app.static_folder) / 'audio' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'ID3')
        created.append(path)
        word.listening = name
        word.get_download = 1
        db_session.flush()
        return word

    yield make
    for path in created:
        path.unlink(missing_ok=True)


@pytest.fixture
def files_exist(monkeypatch):
    """Pretend every authored course recording file is on disk."""
    import app.admin.services.curriculum_audio as audio
    monkeypatch.setattr(audio, 'course_audio_file_exists', lambda url, size=None: True)


@pytest.fixture
def course(db_session, files_exist, clip):
    """A1 published + draft module, A2 published module, with words around them."""
    a1 = _level(db_session, 'A1', 1)
    a2 = _level(db_session, 'A2', 2)
    silent = _word(db_session, 'silent', 'тихий', audio=0)
    null_flag = _word(db_session, 'nullflag', 'пусто', audio=None)
    voiced = clip(_word(db_session, 'voiced', 'озвучен'))
    drafty = _word(db_session, 'drafty', 'черновой', audio=0)
    later = _word(db_session, 'later', 'позже', audio=0)
    cardword = _word(db_session, 'cardword', 'карточка', audio=0)
    by_text = _word(db_session, 'bytext', 'по тексту', audio=0)

    published = _module(db_session, a1, 2)
    earlier = _module(db_session, a1, 1)
    draft = _module(db_session, a1, 3, published=False)
    a2_module = _module(db_session, a2, 1)

    _lesson(db_session, published, 1, 'vocabulary', content={'words': [
        {'english': silent.english_word, 'russian': 'тихий'},
        {'english': voiced.english_word, 'russian': 'озвучен'},
    ]})
    _lesson(db_session, published, 4, 'card', content={'cards': [
        {'id': 1, 'word_id': cardword.id, 'front': cardword.english_word, 'back': 'карточка'},
        {'id': 2, 'front': by_text.english_word.upper(), 'back': 'по тексту'},
        {'id': 3, 'front': 'on the way', 'back': 'по пути'},
        {'id': 4, 'front': 'own clip here', 'back': 'с записью', 'audio_url': '/static/audio/a.mp3'},
        {'id': 5, 'front': 'file clip here', 'back': 'с файлом', 'audio_file': 'A1.02_L04_card5.mp3'},
        {'id': 6, 'word_id': voiced.id, 'front': voiced.english_word, 'back': 'озвучен', 'live_audio': True},
    ]})
    _lesson(db_session, earlier, 2, 'vocabulary', content={'words': [
        {'english': null_flag.english_word, 'russian': 'пусто'}]})
    _lesson(db_session, draft, 1, 'vocabulary', content={'words': [
        {'english': drafty.english_word, 'russian': 'черновой'}]})
    _lesson(db_session, a2_module, 1, 'vocabulary', content={'words': [
        {'english': later.english_word, 'russian': 'позже'}]})
    _lesson(db_session, a2_module, 2, 'reading', content={'cards': [{'front': 'ignored phrase'}]})
    db_session.commit()
    return {
        'silent': silent, 'null_flag': null_flag, 'voiced': voiced, 'drafty': drafty, 'later': later,
        'cardword': cardword, 'by_text': by_text, 'published': published, 'draft': draft,
    }


def _english(entries) -> list[str]:
    return [e.english for e in entries]


def _module_rows(module):
    return [e for e in svc.collect_course_words_without_audio() if e.module_id == module.id]


class TestService:
    def test_missing_audio_words_in_published_modules_listed(self, course):
        names = _english(svc.collect_course_words_without_audio())
        for key in ('silent', 'null_flag', 'cardword', 'later'):
            assert course[key].english_word in names

    def test_word_with_audio_not_listed_even_when_card_asks_for_live_audio(self, course):
        assert course['voiced'].english_word not in _english(svc.collect_course_words_without_audio())

    def test_drafts_only_when_included(self, course):
        assert course['drafty'].english_word not in _english(svc.collect_course_words_without_audio())
        entries = svc.collect_course_words_without_audio(include_drafts=True)
        draft_rows = [e for e in entries if e.word_id == course['drafty'].id]
        assert len(draft_rows) == 1 and draft_rows[0].published is False

    def test_card_without_id_matched_by_text_and_phrase_flagged(self, course):
        entries = svc.collect_course_words_without_audio()
        by_text = [e for e in entries if e.word_id == course['by_text'].id]
        assert len(by_text) == 1 and by_text[0].kind == svc.KIND_WORD
        phrases = [e for e in entries if e.kind == svc.KIND_PHRASE]
        assert [p.english for p in phrases] == ['on the way']
        assert phrases[0].word_id is None and phrases[0].russian == 'по пути'

    def test_authored_clip_plays_declared_only_clip_is_missing_other_lesson_types_skipped(self, course):
        entries = svc.collect_course_words_without_audio(include_drafts=True)
        names = _english(entries)
        assert 'own clip here' not in names and 'ignored phrase' not in names
        missing = [e for e in entries if e.kind == svc.KIND_MISSING_FILE]
        assert _english(missing) == ['file clip here']

    def test_ordering_level_module_lesson(self, course):
        entries = svc.collect_course_words_without_audio()
        keys = [(e.level_code, e.module_number, e.lessons[0][1]) for e in entries]
        assert keys == sorted(keys)
        assert keys[0][:2] == ('A1', 1) and keys[-1][0] == 'A2'

    def test_word_used_by_two_lessons_lists_both(self, course, db_session):
        second = _lesson(db_session, course['published'], 7, 'card', content={
            'cards': [{'id': 1, 'word_id': course['silent'].id, 'front': course['silent'].english_word,
                       'back': 'тихий'}]})
        db_session.commit()
        rows = [e for e in svc.collect_course_words_without_audio() if e.word_id == course['silent'].id]
        assert len(rows) == 1
        assert [n for _, n, _ in rows[0].lessons] == [1, 7]
        assert second.id in [i for i, _, _ in rows[0].lessons]

    def test_level_filter_search_and_counts(self, course):
        assert _english(svc.collect_course_words_without_audio(level_code='A2')) == [course['later'].english_word]
        assert _english(svc.collect_course_words_without_audio(search='ПОЗЖЕ')) == [course['later'].english_word]
        counts = {c['code']: c for c in svc.level_counts(svc.collect_course_words_without_audio())}
        assert counts['A2']['total'] == 1
        assert counts['A1']['phrases'] == 2  # 'on the way' and the declared-only 'file clip here'
        assert counts['A1']['total'] == 6  # silent, nullflag, cardword, bytext + the two phrases


class TestLearnerResolution:
    """The list follows the learner renderers, not a copy of their rules."""

    def test_vocabulary_word_with_a_clip_on_disk_is_not_listed(self, db_session, clip):
        level = _level(db_session, 'A1', 1)
        module = _module(db_session, level, 40, version=1)
        voiced = clip(_word(db_session, 'v', 'есть'))
        silent = _word(db_session, 's', 'нет')
        _lesson(db_session, module, 1, 'vocabulary', content={'words': [
            {'english': voiced.english_word, 'russian': 'есть'}, {'word': silent.english_word, 'russian': 'нет'}]})
        db_session.commit()
        assert _english(_module_rows(module)) == [silent.english_word]

    @pytest.mark.parametrize('lesson_type', ['vocabulary', 'flashcards'])
    @pytest.mark.parametrize('key', ['words', 'items', 'cards', 'vocabulary'])
    def test_flashcards_and_every_word_list_alias_are_included(self, db_session, lesson_type, key):
        level = _level(db_session, 'A1', 1)
        module = _module(db_session, level, 41, version=1)
        word = _word(db_session, 'alias', 'алиас')
        _lesson(db_session, module, 1, lesson_type, content={key: [{'english': word.english_word, 'russian': 'алиас'}]})
        db_session.commit()
        assert _english(_module_rows(module)) == [word.english_word]

    @pytest.mark.parametrize('field', ['word', 'front'])
    def test_word_and_front_aliases_name_the_term(self, db_session, field):
        level = _level(db_session, 'A1', 1)
        module = _module(db_session, level, 42, version=1)
        word = _word(db_session, 'named', 'имя')
        _lesson(db_session, module, 1, 'vocabulary', content={'words': [{field: word.english_word, 'russian': 'имя'}]})
        db_session.commit()
        assert _english(_module_rows(module)) == [word.english_word]

    @pytest.mark.parametrize('field', ['word', 'english'])
    @pytest.mark.parametrize('gloss', ['translation', 'russian'])
    def test_card_aliases_word_and_translation_keep_the_card(self, db_session, field, gloss):
        level = _level(db_session, 'A1', 1)
        module = _module(db_session, level, 43, version=1)
        phrase = f'aliased card {_tag()}'
        _lesson(db_session, module, 1, 'card', content={'cards': [{field: phrase, gloss: 'карточка'}]})
        db_session.commit()
        assert _english(_module_rows(module)) == [phrase]

    def test_authored_clip_on_a_single_dictionary_word_is_not_played_by_learners(self, db_session, files_exist):
        level = _level(db_session, 'A1', 1)
        module = _module(db_session, level, 44)
        word = _word(db_session, 'oneword', 'одно', audio=0)
        _lesson(db_session, module, 1, 'card', content={'cards': [
            {'id': 1, 'front': word.english_word, 'back': 'одно', 'audio_url': '/static/audio/x.mp3'},
            {'id': 2, 'front': 'two words', 'back': 'два', 'audio_url': '/static/audio/y.mp3'},
        ]})
        db_session.commit()
        # the overlay only applies to 2+ word text; a free-standing authored card plays its clip
        assert _english(_module_rows(module)) == [word.english_word]

    def test_unresolved_numeric_word_id_keeps_display_only_card(self, db_session):
        level = _level(db_session, 'A1', 1)
        module = _module(db_session, level, 45)
        _lesson(db_session, module, 1, 'card', content={'cards': [
            {'id': 1, 'word_id': 987654321, 'front': 'ghost id phrase', 'back': 'призрак'}]})
        db_session.commit()
        rows = _module_rows(module)
        assert [(r.english, r.kind) for r in rows] == [('ghost id phrase', svc.KIND_PHRASE)]

    def test_legacy_card_lesson_without_cards_uses_preceding_collection(self, db_session):
        from app.words.models import Collection, CollectionWordLink
        level = _level(db_session, 'A1', 1)
        word = _word(db_session, 'fallback', 'запас')
        collection = Collection(name=f'col-{_tag()}')
        db_session.add(collection)
        db_session.flush()
        db_session.add(CollectionWordLink(collection_id=collection.id, word_id=word.id))
        module = _module(db_session, level, 46, version=1)
        _lesson(db_session, module, 1, 'vocabulary', collection_id=collection.id)
        card = _lesson(db_session, module, 2, 'card', content={})
        db_session.commit()
        rows = [e for e in _module_rows(module) if e.word_id == word.id]
        assert len(rows) == 1 and card.number in [n for _, n, _ in rows[0].lessons]

    def test_explicitly_empty_authored_deck_stays_empty(self, db_session):
        level = _level(db_session, 'A1', 1)
        module = _module(db_session, level, 47, version=1)
        from app.words.models import Collection, CollectionWordLink

        word = _word(db_session, 'excluded', 'лишнее')
        collection = Collection(name=f'col-{_tag()}')
        db_session.add(collection)
        db_session.flush()
        db_session.add(CollectionWordLink(collection_id=collection.id, word_id=word.id))
        _lesson(db_session, module, 1, 'card', collection_id=collection.id, content={'cards': []})
        db_session.commit()
        assert _module_rows(module) == []

    @pytest.mark.parametrize('key', ['audio_url', 'audio'])
    def test_multiword_live_audio_phrase_with_an_authored_clip_is_not_listed(self, db_session, files_exist, key):
        level = _level(db_session, 'A1', 1)
        module = _module(db_session, level, 48)
        phrase = f'recorded phrase {_tag()}'
        _lesson(db_session, module, 1, 'card', content={'cards': [
            {'id': 1, 'front': phrase, 'back': 'фраза', 'live_audio': True, key: '/static/audio/clip.mp3'},
        ]})
        db_session.commit()
        listed = [(r.english, r.kind) for r in _module_rows(module)]
        assert listed == []

    def test_bare_audio_file_declaration_is_a_missing_recording(self, db_session):
        level = _level(db_session, 'A1', 1)
        module = _module(db_session, level, 50)
        phrase = f'declared phrase {_tag()}'
        _lesson(db_session, module, 1, 'card', content={'cards': [
            {'id': 1, 'front': phrase, 'back': 'фраза', 'live_audio': True, 'audio_file': 'x.mp3'}]})
        db_session.commit()
        assert [(r.english, r.kind) for r in _module_rows(module)] == [(phrase, svc.KIND_MISSING_FILE)]

    def test_v2_mismatched_id_resolves_text_and_keeps_unmatched_phrase(self, db_session):
        level = _level(db_session, 'A1', 1)
        module = _module(db_session, level, 51)
        wrong = _word(db_session, 'wrong')
        right = _word(db_session, 'right')
        phrase = f'no dictionary match {_tag()}'
        _lesson(db_session, module, 1, 'card', content={'cards': [
            {'dictionary_id': wrong.id, 'word': right.english_word, 'translation': 'верно'},
            {'dictionary_id': wrong.id, 'word': phrase, 'translation': 'фраза'},
        ]})
        db_session.commit()
        rows = _module_rows(module)
        assert {(r.english, r.word_id, r.kind) for r in rows} == {
            (right.english_word, right.id, svc.KIND_WORD), (phrase, None, svc.KIND_PHRASE),
        }

    @pytest.mark.parametrize('lesson_type,key', [
        ('card', 'cards'), ('vocabulary', 'words'), ('vocabulary', 'items'),
        ('flashcards', 'cards'), ('flashcards', 'vocabulary'),
    ])
    def test_local_recording_must_exist_and_be_nonempty(self, admin_client, db_session, monkeypatch, tmp_path,
                                                        lesson_type, key):
        monkeypatch.setitem(current_app.config, 'AUDIO_UPLOAD_FOLDER', str(tmp_path))
        audio = tmp_path / 'course-test.mp3'
        level = _level(db_session, 'A1', 1)
        module = _module(db_session, level, 52)
        phrase = f'local recording {_tag()}'
        _lesson(db_session, module, 1, lesson_type, content={key: [
            {'word': phrase, 'translation': 'запись', 'live_audio': True,
             'audio_url': '/static/audio/course-test.mp3'},
        ]})
        db_session.commit()

        for payload in (None, b'', b'ID3'):
            if payload is not None:
                audio.write_bytes(payload)
            rows = _module_rows(module)
            page = admin_client.get(PAGE, query_string={'q': phrase})
            csv = admin_client.get(EXPORT, query_string={'q': phrase, 'format': 'csv'})
            txt = admin_client.get(EXPORT, query_string={'q': phrase, 'format': 'txt'})
            assert page.status_code == csv.status_code == txt.status_code == 200
            if payload:
                assert not rows
                assert phrase not in csv.get_data(as_text=True) and phrase not in txt.get_data(as_text=True)
            else:
                assert [(r.english, r.kind) for r in rows] == [(phrase, svc.KIND_MISSING_FILE)]
                assert 'нет файла записи' in page.get_data(as_text=True)
                assert 'recording file missing' in csv.get_data(as_text=True)
                assert phrase in txt.get_data(as_text=True).splitlines()

    @pytest.mark.parametrize(('flag', 'payload', 'listed'), [
        (1, None, True), (1, b'', True), (1, b'ID3', False), (0, b'ID3', True),
    ])
    def test_dictionary_card_requires_flag_and_nonempty_file(self, admin_client, db_session, monkeypatch,
                                                             tmp_path, flag, payload, listed):
        from csv import DictReader
        from io import StringIO

        from bs4 import BeautifulSoup

        monkeypatch.setitem(current_app.config, 'AUDIO_UPLOAD_FOLDER', str(tmp_path))
        filename = 'dictionary-test.mp3'
        if payload is not None:
            (tmp_path / filename).write_bytes(payload)
        level = _level(db_session, 'A1', 1)
        module = _module(db_session, level, 53)
        word = _word(db_session, 'dictionary-card', 'словарная карточка', audio=flag)
        word.listening = filename
        lesson = _lesson(db_session, module, 1, 'card', content={'cards': [
            {'word_id': word.id, 'front': word.english_word, 'back': word.russian_word},
        ]})
        db_session.commit()

        rows = _module_rows(module)
        page = admin_client.get(PAGE, query_string={'q': word.english_word})
        csv = admin_client.get(EXPORT, query_string={'q': word.english_word, 'format': 'csv'})
        txt = admin_client.get(EXPORT, query_string={'q': word.english_word, 'format': 'txt'})
        assert page.status_code == csv.status_code == txt.status_code == 200
        doc = BeautifulSoup(page.data, 'html.parser')
        page_words = [cell.get_text(strip=True) for cell in doc.select('tbody tr td:first-child')]
        exported = list(DictReader(StringIO(csv.get_data(as_text=True))))
        assert page_words == ([word.english_word] if listed else [])
        assert [row['English'] for row in exported] == ([word.english_word] if listed else [])
        assert txt.get_data(as_text=True).splitlines() == ([word.english_word] if listed else [])
        if listed:
            assert len(rows) == 1 and rows[0].word_id == word.id and rows[0].kind == svc.KIND_WORD
            assert rows[0].lessons == [(lesson.id, 1, 'card')]
            assert exported[0]['Kind'] == 'word' and exported[0]['Lessons'] == '1 (card)'
        else:
            assert not rows
        db_session.refresh(word)
        assert word.get_download == flag and word.listening == filename

    def test_missing_file_row_is_flagged_in_page_and_export(self, admin_client, db_session):
        level = _level(db_session, 'A1', 1)
        module = _module(db_session, level, 49)
        _lesson(db_session, module, 1, 'card', content={'cards': [
            {'id': 1, 'front': 'ghost phrase', 'back': 'призрак', 'audio_file': 'nope.mp3'}]})
        db_session.commit()
        assert 'нет файла записи' in admin_client.get(PAGE + '?q=ghost').get_data(as_text=True)
        assert 'recording file missing' in admin_client.get(EXPORT + '?format=csv&q=ghost').get_data(as_text=True)


class TestPage:
    def test_requires_admin(self, client, test_user):
        response = client.get(PAGE)
        assert response.status_code in (302, 401, 403)

    def test_non_admin_forbidden(self, app, client, test_user):
        with client.session_transaction() as session:
            session['_user_id'] = str(test_user.id)
            session['_fresh'] = True
        response = client.get(PAGE)
        assert response.status_code in (302, 403)
        assert b'silent' not in response.data

    def test_page_shows_grouped_list_and_badges(self, admin_client, course):
        response = admin_client.get(PAGE + '?drafts=1')
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert course['silent'].english_word in html
        assert course['drafty'].english_word in html
        assert 'черновик' in html and 'опубликован' in html
        assert 'фраза карточки' in html
        assert course['voiced'].english_word not in html
        assert html.index('Module A1.1') < html.index('Module A1.2') < html.index('Module A2.1')

    def test_page_hides_drafts_by_default_and_filters_level(self, admin_client, course):
        html = admin_client.get(PAGE).get_data(as_text=True)
        assert course['drafty'].english_word not in html
        html = admin_client.get(PAGE + '?level=A2').get_data(as_text=True)
        assert course['later'].english_word in html
        assert course['silent'].english_word not in html

    def test_unknown_level_is_ignored(self, admin_client, course):
        response = admin_client.get(PAGE + '?level=ZZ%27%3B--')
        assert response.status_code == 200
        assert course['silent'].english_word in response.get_data(as_text=True)

    def test_linked_from_audio_index(self, admin_client):
        html = admin_client.get('/admin/audio').get_data(as_text=True)
        assert PAGE in html


class TestExport:
    def test_csv_export_and_audit_row(self, admin_client, admin_user, course, db_session):
        before = AdminAuditLog.query.filter_by(action='audio.export_course_words').count()
        response = admin_client.get(EXPORT + '?format=csv&level=A1')
        assert response.status_code == 200
        assert response.mimetype == 'text/csv'
        text = response.get_data(as_text=True)
        lines = text.strip().splitlines()
        assert lines[0].startswith('Level,Module,Module title,Status,English,Russian,Kind,Lessons')
        assert course['silent'].english_word in text
        assert 'card phrase' in text
        assert course['later'].english_word not in text
        assert 'draft' not in ''.join(lines[1:])
        db_session.expire_all()
        rows = AdminAuditLog.query.filter_by(action='audio.export_course_words').all()
        assert len(rows) == before + 1
        assert rows[-1].admin_id == admin_user.id

    def test_csv_cells_are_sanitised(self, admin_client, db_session):
        level = _level(db_session, 'A1', 1)
        evil = CollectionWords(english_word=f'=SUM(1)-{_tag()}', russian_word='+cmd', get_download=0)
        db_session.add(evil)
        db_session.flush()
        module = _module(db_session, level, 90)
        _lesson(db_session, module, 1, 'vocabulary', content={'words': [{'english': evil.english_word, 'russian': '+cmd'}]})
        db_session.commit()
        text = admin_client.get(EXPORT + '?format=csv&q=SUM').get_data(as_text=True)
        assert f"'{evil.english_word}" in text
        assert ",'+cmd," in text

    def test_txt_export_lists_each_word_once_in_course_order(self, admin_client, course, db_session):
        _lesson(db_session, course['published'], 9, 'card', content={
            'cards': [{'id': 1, 'word_id': course['silent'].id, 'front': course['silent'].english_word, 'back': 'тихий'}]})
        db_session.commit()
        response = admin_client.get(EXPORT + '?format=txt&drafts=1')
        assert response.mimetype == 'text/plain'
        lines = response.get_data(as_text=True).splitlines()
        assert lines.count(course['silent'].english_word) == 1
        assert lines.index(course['null_flag'].english_word) < lines.index(course['silent'].english_word)

    def test_export_respects_row_limit(self, admin_client, course, monkeypatch):
        import app.admin.routes.audio_routes as routes
        monkeypatch.setattr(routes, 'MAX_EXPORT_ROWS', 2)
        response = admin_client.get(EXPORT + '?format=csv')
        assert response.headers['X-Export-Truncated'] == 'true'
        assert len(response.get_data(as_text=True).strip().splitlines()) == 3

    def test_export_requires_admin(self, client, test_user):
        assert client.get(EXPORT).status_code in (302, 401, 403)
