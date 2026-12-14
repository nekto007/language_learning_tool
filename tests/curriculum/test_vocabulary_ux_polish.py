"""Lesson audit, item 9: vocabulary deck UX (no knowledge gate by owner decision).

1. Completion is the learner's explicit click on the last card; the deck no
   longer completes itself 500 ms after the 20th card appears and hides.
2. Card position is snapshotted mid-lesson and the deck resumes from it; a
   snapshot never downgrades a completed lesson.
3. Cyrillic transliteration by level: always on A0-A2, only without IPA on B1,
   never on B2+. Word-clip auto-play defaults on for A1-A2 only.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
from flask import Flask, url_for
from flask.testing import FlaskClient
from sqlalchemy.orm import Session

from app.auth.models import User
from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.curriculum.routes.vocabulary_lessons import (
    _autoplay_default,
    _transliteration_mode,
    _vocabulary_display_context,
    _vocabulary_resume_state,
)
from app.words.models import CollectionWords

TEMPLATE = Path('app/templates/curriculum/lessons/vocabulary.html')


def _login(client, user) -> None:
    with client.session_transaction() as sess:
        sess['_user_id'] = user.get_id()
        sess['_fresh'] = True


def _level(db_session, code: str) -> CEFRLevel:
    level = db_session.query(CEFRLevel).filter_by(code=code).first()
    if level is None:
        level = CEFRLevel(code=code, name=f'Level {code}', description='d', order=1)
        db_session.add(level)
        db_session.commit()
    return level


def _word_item(english: str, translit: str) -> dict:
    return {
        'english': english, 'russian': 'перевод', 'pronunciation': translit,
        'example': f'I say {english}.', 'example_translation': 'Я говорю.',
        'audio': f'[sound:{english}.mp3]',
    }


def _lesson(db_session, level_code: str, items: list[dict]) -> Lessons:
    level = _level(db_session, level_code)
    module = Module(level_id=level.id, number=96, title='Item 9 module', description='d',
                    raw_content={'module': {'id': 1}})
    db_session.add(module)
    db_session.commit()
    lesson = Lessons(module_id=module.id, number=1, title='Vocabulary item 9', type='vocabulary',
                     content={'vocabulary': items})
    db_session.add(lesson)
    db_session.commit()
    return lesson


def _db_word(db_session, english: str, ipa: str | None) -> CollectionWords:
    word = CollectionWords(english_word=english, russian_word='перевод', ipa_transcription=ipa)
    db_session.add(word)
    db_session.commit()
    return word


def _unique(prefix: str) -> str:
    return f'{prefix}{uuid.uuid4().hex[:8]}'


def _get(app, client, lesson) -> str:
    with app.test_request_context():
        url = url_for('learn.lesson_by_id', lesson_id=lesson.id)
    resp = client.get(url)
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def _progress_url(app, lesson) -> str:
    with app.test_request_context():
        return url_for('curriculum_lessons.update_lesson_progress', lesson_id=lesson.id)


# ---------------------------------------------------------------------------
# Level policy helpers
# ---------------------------------------------------------------------------

class TestLevelPolicy:
    @pytest.mark.parametrize('code, mode', [('A0', 'always'), ('A1', 'always'), ('a2', 'always'), ('', 'always'),
                                            ('B1', 'fallback'), ('B2', 'never'), ('C1', 'never'), ('C2', 'never')])
    def test_transliteration_mode(self, code, mode):
        assert _transliteration_mode(code) == mode

    @pytest.mark.parametrize('code, on', [('A1', True), ('a2', True), ('A0', False), ('B1', False), ('C1', False), ('', False)])
    def test_autoplay_default(self, code, on):
        assert _autoplay_default(code) is on

    def test_display_context_without_module(self):
        lesson = type('Lesson', (), {'module': None})()
        ctx = _vocabulary_display_context(lesson, None, [1, 2, 3])
        assert ctx == {'transliteration_mode': 'always', 'autoplay_default': False, 'resume_state': None}


class TestResumeState:
    @staticmethod
    def _progress(status, data):
        # The helper only reads .status / .data; a stand-in keeps this unit test
        # independent of ORM mapper configuration order.
        return SimpleNamespace(status=status, data=data)

    def test_none_and_completed_do_not_resume(self):
        assert _vocabulary_resume_state(None, 20) is None
        assert _vocabulary_resume_state(self._progress('completed', {'presented': [0, 1], 'card_index': 1}), 20) is None
        assert _vocabulary_resume_state(self._progress('not_started', {'presented': [0, 1], 'card_index': 1}), 20) is None

    def test_stale_deck_size_and_unpresented_index(self):
        stale = self._progress('in_progress', {'presented': [0, 1], 'card_index': 1, 'total_cards': 19})
        assert _vocabulary_resume_state(stale, 20) is None
        crafted = self._progress('in_progress', {'presented': [0, 1], 'card_index': 7, 'total_cards': 20})
        assert _vocabulary_resume_state(crafted, 20) == {'index': 1, 'presented': [0, 1]}
        flipped = self._progress('in_progress', {'presented': [0, 1, 2], 'card_index': 2, 'flipped': [2, 0, 40, True]})
        assert _vocabulary_resume_state(flipped, 20) == {'index': 2, 'presented': [0, 1, 2], 'flipped': [0, 2]}

    def test_junk_is_dropped(self):
        assert _vocabulary_resume_state(self._progress('in_progress', None), 20) is None
        assert _vocabulary_resume_state(self._progress('in_progress', {'presented': 'abc'}), 20) is None
        assert _vocabulary_resume_state(self._progress('in_progress', {'presented': [True, -1, 20, 'x']}), 20) is None

    def test_valid_indices_kept_and_index_falls_back(self):
        state = _vocabulary_resume_state(
            self._progress('in_progress', {'presented': [3, 0, 1, 1, 25, False], 'card_index': 'nope'}), 20)
        assert state == {'index': 3, 'presented': [0, 1, 3]}
        state = _vocabulary_resume_state(self._progress('in_progress', {'presented': [0, 1, 2], 'card_index': 1}), 20)
        assert state == {'index': 1, 'presented': [0, 1, 2]}


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

class TestRender:
    def test_a1_shows_transliteration_and_autoplay_on(self, app, db_session, test_user, client):
        lesson = _lesson(db_session, 'A1', [_word_item(_unique('appl'), 'транслит-а1')])
        _login(client, test_user)
        html = _get(app, client, lesson)
        assert 'транслит-а1' in html
        assert 'id="btn-autoplay"' in html and 'aria-pressed="true"' in html
        assert 'autoplayDefault: true' in html

    def test_b1_transliteration_only_without_ipa(self, app, db_session, test_user, client):
        with_ipa = _unique('with')
        without = _unique('without')
        _db_word(db_session, with_ipa, 'ˈwɪð')
        _db_word(db_session, without, None)
        lesson = _lesson(db_session, 'B1', [_word_item(with_ipa, 'транслит-есть-ipa'), _word_item(without, 'транслит-нет-ipa')])
        _login(client, test_user)
        html = _get(app, client, lesson)
        assert '/ˈwɪð/' in html
        assert 'транслит-есть-ipa' not in html
        assert 'транслит-нет-ipa' in html
        assert 'aria-pressed="false"' in html and 'autoplayDefault: false' in html

    def test_c1_never_shows_transliteration(self, app, db_session, test_user, client):
        word = _unique('rubic')
        _db_word(db_session, word, None)
        lesson = _lesson(db_session, 'C1', [_word_item(word, 'крос зэ рубикэн')])
        _login(client, test_user)
        html = _get(app, client, lesson)
        assert 'крос зэ рубикэн' not in html

    def test_explicit_finish_and_banner_outside_deck(self, app, db_session, test_user, client):
        lesson = _lesson(db_session, 'A1', [_word_item(_unique('w'), 'т') for _ in range(3)])
        _login(client, test_user)
        html = _get(app, client, lesson)
        page = BeautifulSoup(html, 'html.parser')
        action = page.select_one('#btn-next')
        assert action['data-label-finish'] == 'Завершить'
        assert not action.has_attr('disabled')
        assert action.get_text(strip=True) == 'Вперёд'
        # The result stays hidden until the server confirms the completion.
        result = page.select_one('#confirmed-lesson-result')
        assert result.has_attr('hidden')
        assert page.select_one('.vocabulary-cards-lesson').find_next_sibling(id=result['id'])
        assert 'resume: null' in html

    def test_vocabulary_card_front_back_and_navigation(
        self, app, db_session, test_user, client
    ):
        terms = [_unique('term') for _ in range(2)]
        word = _db_word(db_session, terms[0], 'term')
        word.frequency_band = 1
        word.etymology = 'Sample origin'
        db_session.commit()
        lesson = _lesson(db_session, 'A1', [_word_item(term, 'т') for term in terms])
        _login(client, test_user)
        page = BeautifulSoup(_get(app, client, lesson), 'html.parser')
        cards = page.select('.vocabulary-card')
        assert len(cards) == 2
        assert [card.has_attr('hidden') for card in cards] == [False, True]
        term = cards[0].select_one('.vocab-term')
        assert [item.get('class') for item in term.find_all('span', recursive=False)][:3] == [
            ['word-english'], ['freq-badge', 'freq-badge--1'], ['word-ipa'],
        ]
        assert term.select_one('span.freq-badge').get_text(strip=True) == 'Топ 1000'
        for card in cards:
            reveal = card.select_one('.vocab-reveal')
            answer = card.find(id=reveal['aria-controls'])
            assert reveal['aria-expanded'] == 'false'
            assert answer.has_attr('hidden')
            assert answer.select_one('.word-russian')
            rating = answer.select_one(':scope > .vocab-rating')
            assert rating.has_attr('hidden')
            assert {btn['data-familiarity'] for btn in rating.select('[data-familiarity]')} == {'new', 'known'}
            assert not card.select_one('.word-add-to-list')
            assert reveal.name == 'button'
            assert reveal.get_text(strip=True) == 'Показать перевод'
            assert card.select_one(':scope > .vocab-term > .word-english[lang="en"]')
            assert card.find_parent(id='cards-container').find_next_sibling(id='cards-navigation')
            assert answer.select_one('.vocab-caption').find_next_sibling(class_='vocab-rating')
            assert not reveal.select_one('.word-russian')
            assert answer.select_one('button.vocab-return .word-russian[lang="ru"]')
            assert not answer.select_one('.word-english')
        origin = cards[0].select_one('.word-etymology')
        assert origin.name == 'div'
        assert origin.select_one('.word-etymology__text').get_text(strip=True) == 'Sample origin'
        assert origin.find_parent(class_='vocab-extra').find_next_sibling(class_='vocab-rating')

    def test_vocabulary_route_loads_metrika_and_tracks_first_card_actions(
        self, app, db_session, test_user, client, monkeypatch,
    ) -> None:
        lesson = _lesson(db_session, 'A1', [_word_item(_unique('meter'), 'т') for _ in range(2)])
        origin = 'https://llt-english.com'
        monkeypatch.setitem(app.config, 'TESTING', False)
        monkeypatch.setitem(app.config, 'DEBUG', False)
        monkeypatch.setitem(app.config, 'YANDEX_METRIKA_ID', '114597985')
        with client.session_transaction(base_url=origin) as session:
            session['_user_id'] = test_user.get_id()
            session['_fresh'] = True
        with app.test_request_context():
            path = url_for('learn.lesson_by_id', lesson_id=lesson.id)
        response = client.get(path, base_url=origin)
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert 'js/metrika.js' in html
        assert 'lesson_number: 1' in html and 'level: "A1"' in html

        init = html.split('function init() {', 1)[1].split('function showCard(', 1)[0]
        flip = html.split('function flipCard(card) {', 1)[1].split('function focusActiveCard()', 1)[0]
        advance = html.split('function nextCard() {', 1)[1].split('function flipCard(', 1)[0]
        assert init.index('showCard(startIndex, { autoplay: false, save: false });') < init.index(
            "window.lltMetrikaGoal?.('vocab_deck_opened', vocabGoalParams);"
        )
        assert flip.index('cardsState.flippedCards.add(idx)') < flip.index('queueSnapshotSave();') < flip.index(
            "window.lltMetrikaGoal?.('vocab_card_flipped', vocabGoalParams);"
        )
        assert advance.index('showCard(cardsState.currentIndex + 1);') < advance.index(
            "window.lltMetrikaGoal?.('vocab_card_advanced', vocabGoalParams);"
        )
        assert init.index('choices.set(card.dataset.term, button.dataset.familiarity);') < init.index(
            'queueSnapshotSave();'
        )

    def test_template_has_no_auto_completion(self):
        src = TEMPLATE.read_text(encoding='utf-8')
        assert 'setTimeout(completeLesson' not in src
        assert 'allViewed' not in src
        assert 'flipped: Array.from(cardsState.flippedCards)' in src
        assert "status: 'in_progress'" in src and 'keepalive: !!keepalive' in src
        assert "err.name === 'NotAllowedError'" in src


# ---------------------------------------------------------------------------
# Snapshot round trip through the progress endpoint
# ---------------------------------------------------------------------------

class TestSnapshotRoundTrip:
    def test_snapshot_saves_and_resumes(self, app, db_session, test_user, client):
        lesson = _lesson(db_session, 'A2', [_word_item(_unique('w'), 'т') for _ in range(5)])
        _login(client, test_user)
        resp = client.post(_progress_url(app, lesson), json={
            'status': 'in_progress', 'data': {'card_index': 2, 'presented': [0, 1, 2], 'total_cards': 5}})
        assert resp.status_code == 200, resp.get_data(as_text=True)
        progress = db_session.query(LessonProgress).filter_by(user_id=test_user.id, lesson_id=lesson.id).one()
        assert progress.status == 'in_progress'
        assert progress.data['presented'] == [0, 1, 2]
        html = _get(app, client, lesson)
        assert 'resume: {"index": 2, "presented": [0, 1, 2]}' in html

    def test_first_flip_snapshot_is_saved_before_advancing(self, app, db_session, test_user, client) -> None:
        lesson = _lesson(db_session, 'A1', [_word_item(_unique('first'), 'т') for _ in range(2)])
        _login(client, test_user)
        assert 'resume: null' in _get(app, client, lesson)
        snapshot = {'card_index': 0, 'presented': [0], 'flipped': [0], 'total_cards': 2}
        response = client.post(_progress_url(app, lesson), json={'status': 'in_progress', 'data': snapshot})
        assert response.status_code == 200
        progress = db_session.query(LessonProgress).filter_by(user_id=test_user.id, lesson_id=lesson.id).one()
        assert progress.data == snapshot
        assert 'resume: {"flipped": [0], "index": 0, "presented": [0]}' in _get(app, client, lesson)

    def test_snapshot_cannot_downgrade_completed(self, app, db_session, test_user, client):
        lesson = _lesson(db_session, 'A2', [_word_item(_unique('w'), 'т') for _ in range(2)])
        _login(client, test_user)
        url = _progress_url(app, lesson)
        done = client.post(url, json={'status': 'completed', 'score': 100,
                                      'data': {'cards_viewed': 2, 'total_cards': 2, 'flipped_count': 1}})
        assert done.status_code == 200
        late = client.post(url, json={'status': 'in_progress', 'data': {'card_index': 0, 'presented': [0]}})
        assert late.status_code == 200
        progress = db_session.query(LessonProgress).filter_by(user_id=test_user.id, lesson_id=lesson.id).one()
        assert progress.status == 'completed'
        assert progress.data == {'cards_viewed': 2, 'total_cards': 2, 'flipped_count': 1}
        assert progress.completed_at is not None
        # a completed deck opens without resume state
        assert 'resume: null' in _get(app, client, lesson)

    def test_other_types_keep_their_snapshot_semantics(self, app, db_session, test_user, client):
        """The no-downgrade backstop is scoped to decks; other lesson types are untouched."""
        level = _level(db_session, 'A2')
        module = Module(level_id=level.id, number=95, title='m', description='d', raw_content={'module': {'id': 1}})
        db_session.add(module)
        db_session.commit()
        lesson = Lessons(module_id=module.id, number=2, title='theory', type='grammar',
                         content={'title': 't', 'theory': 'x'})
        db_session.add(lesson)
        db_session.commit()
        _login(client, test_user)
        url = _progress_url(app, lesson)
        assert client.post(url, json={'status': 'completed'}).status_code == 200
        assert client.post(url, json={'status': 'in_progress', 'data': {'k': 1}}).status_code == 200
        progress = db_session.query(LessonProgress).filter_by(user_id=test_user.id, lesson_id=lesson.id).one()
        assert progress.status == 'in_progress'


def test_vocabulary_enrolls_only_unstudied_words_on_completion(app, db_session, test_user, client):
    from app.study.deck_utils import get_daily_plan_mix_word_ids
    from app.study.models import UserCardDirection, UserWord

    known, fresh, old, excluded = [_unique(name) for name in ('known', 'fresh', 'old', 'excluded')]
    lesson = _lesson(db_session, 'A1', [_word_item(term, '') for term in (known, fresh, old, excluded)])
    old_word = _db_word(db_session, old, None)
    existing = UserWord.get_or_create(test_user.id, old_word.id)
    direction = UserCardDirection.get_or_create(existing.id, 'rus-eng')
    direction.repetitions = 3  # legacy history even if aggregate status is stale
    due = direction.next_review
    removed = _db_word(db_session, excluded, None)
    UserWord.get_or_create(test_user.id, removed.id).srs_excluded = True
    pending = _db_word(db_session, fresh, None)
    UserWord.get_or_create(test_user.id, pending.id)  # added but never studied
    db_session.commit()
    _login(client, test_user)
    html = BeautifulSoup(_get(app, client, lesson), 'html.parser')
    assert {c['data-term'] for c in html.select('.vocabulary-card:has(.vocab-rating)')} == {known, fresh}
    url = _progress_url(app, lesson)
    def finish(choices: dict):
        return client.post(url, json={'status': 'completed', 'score': 100, 'data': {'vocabulary_choices': choices}})
    assert finish({fresh: 'new'}).status_code == 409
    assert finish({known: 'known', fresh: 'new', 'foreign': 'known'}).status_code == 409
    assert get_daily_plan_mix_word_ids(test_user.id) == []
    choices = {known: 'known', fresh: 'new', old: 'new', excluded: 'known'}
    assert finish(choices).status_code == 200
    assert finish(choices).status_code == 200
    db_session.expire_all()
    known_word = CollectionWords.query.filter_by(english_word=known).one()
    assert set(get_daily_plan_mix_word_ids(test_user.id)) == {old_word.id, pending.id, known_word.id}
    for word, state in [(known_word, 'review'), (pending, 'learning')]:
        uw = UserWord.query.filter_by(user_id=test_user.id, word_id=word.id).one()
        assert uw.status == state
        assert [(d.state, d.correct_count, d.incorrect_count) for d in uw.directions] == [(state, 0, 0)] * 2
    assert direction.next_review == due and direction.repetitions == 3
    assert existing.directions.count() == 1
    assert not BeautifulSoup(_get(app, client, lesson), 'html.parser').select('.vocab-rating')


def test_vocabulary_only_offers_existing_recordings(app, db_session, test_user, client, tmp_path, monkeypatch):
    names = [_unique('audio') for _ in range(3)]
    items = [_word_item(term, '') for term in names]
    lesson = _lesson(db_session, 'A1', items)
    dictionary = _db_word(db_session, names[1], None)
    dictionary.get_download = 1
    dictionary.listening = '[sound:dictionary.mp3]'
    db_session.commit()
    (tmp_path / 'audio').mkdir()
    for filename in ('dictionary.mp3', names[2] + '.mp3'):
        (tmp_path / 'audio' / filename).write_bytes(b'test-recording')
    monkeypatch.setattr(app, 'static_folder', str(tmp_path))
    _login(client, test_user)
    cards = BeautifulSoup(_get(app, client, lesson), 'html.parser').select('.vocabulary-card')
    assert not cards[0].select_one('.audio-btn-card')
    assert cards[1].select_one('.audio-btn-card')['data-audio'].endswith('/dictionary.mp3')
    assert cards[2].select_one('.audio-btn-card')['data-audio'].endswith('/' + names[2] + '.mp3')


def test_localized_vocabulary_result_links_to_playable_review(app, db_session, test_user, client) -> None:
    from app.curriculum.content_fields import read_authored_lesson
    from app.curriculum.localizations import lesson_document, set_source_bindings, source_rows
    from app.curriculum.models import ExplanationLocale, LessonLocalization
    from app.words.models import WordTranslation
    from scripts.add_curriculum_v2_keys import add_keys

    term = _unique('syllable')
    level = _level(db_session, 'A0')
    word = CollectionWords(english_word=term, level='A0')
    db_session.add_all([ExplanationLocale(code='fr-FR', name='Français', enabled=True), word])
    lessons = []
    for module_number in range(1, 5):
        module = Module(level=level, number=module_number, title=f'A0.{module_number:02}')
        for number in range(1, 7):
            entry = Lessons(module=module, number=number, type='vocabulary', title='Слова',
                            content={'vocabulary': [_word_item(term, '')]})
            source = {'type': entry.type, **lesson_document(entry)}
            add_keys(source)
            authored = read_authored_lesson(source)
            entry.content = authored.content
            set_source_bindings(entry, authored)
            lessons.append(entry)
        db_session.add(module)
    db_session.flush()
    lesson = lessons[0]
    for entry in lessons:
        translations = {}
        for row in source_rows(entry):
            value = {'Слова': 'Vocabulaire', 'перевод': 'syllabe', 'Я говорю.': 'Je parle.'}[row['source']]
            translations.setdefault(row['key'], {})[row['field']] = value
        db_session.add(LessonLocalization(lesson_id=entry.id, locale='fr-FR', status='published',
                                         source_revision=entry.source_revision, translations=translations))
    test_user.explanation_locale = 'fr-FR'
    db_session.add(WordTranslation(word_id=word.id, locale='fr-FR', status='published', translation='syllabe'))
    db_session.commit()
    _login(client, test_user)
    with app.test_request_context():
        url = url_for('curriculum_lessons.vocabulary_result', lesson_id=lesson.id)
        review_url = url_for('study.cards')

    finished = client.post(url, json={'presented': [0], 'flipped': [0], 'vocabulary_choices': {term: 'new'}})
    assert finished.status_code == 200, finished.json
    result = finished.json['result']
    assert result['stats']['new'] == 1 and word.russian_word is None
    assert result['links']['deck'] == review_url
    assert client.get(review_url).status_code == 200
    items = client.get('/study/api/get-study-items').json['items']
    assert any(item['word_id'] == word.id and item['translation'] == 'syllabe' for item in items)
    assert client.get(url).json['result']['links']['deck'] == review_url


def test_confirmed_vocabulary_result_is_saved_once(app, db_session, test_user, client) -> None:
    from app.achievements.models import StreakEvent, UserStatistics
    from app.curriculum.models import CourseLessonCompletion, LessonAttempt, LessonGrade
    from app.study.models import UserCardDirection, UserWord

    known, fresh, old = [_unique(name) for name in ('known', 'fresh', 'old')]
    lesson = _lesson(db_session, 'A1', [_word_item(term, '') for term in (known, fresh, old)])
    old_word = _db_word(db_session, old, None)
    existing = UserWord.get_or_create(test_user.id, old_word.id)
    direction = UserCardDirection.get_or_create(existing.id, 'rus-eng')
    direction.repetitions = 3
    due = direction.next_review
    db_session.commit()
    _login(client, test_user)
    with app.test_request_context():
        url = url_for('curriculum_lessons.vocabulary_result', lesson_id=lesson.id)

    assert client.get(url).status_code == 404
    assert client.head(url).status_code == 404
    assert LessonProgress.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).count() == 0
    choices = {known: 'known', fresh: 'new'}
    incomplete = {'presented': [0], 'flipped': [], 'vocabulary_choices': choices}
    assert client.post(url, json=incomplete).status_code == 409
    confirmed = {'presented': [0, 1, 2], 'flipped': [0], 'vocabulary_choices': choices}
    response = client.post(url, json=confirmed)
    assert response.status_code == 200
    result = response.get_json()['result']
    assert result['stats'] == {'familiar': 2, 'new': 1, 'previously_studied': 1}
    assert result['current_deck_metrics'] is None
    assert 'word_groups' not in result
    assert result['links']['next_lesson'] is None
    assert result['next_lesson_title'] is None
    assert result['next_lesson_number'] is None
    progress = LessonProgress.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).one()
    completion = CourseLessonCompletion.query.filter_by(user_id=test_user.id, lesson_id=lesson.id)
    first_completed_at = completion.one().completed_at
    assert first_completed_at == progress.completed_at.replace(tzinfo=None)
    assert not LessonAttempt.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).count()
    assert progress.data['flipped_count'] == 1 and progress.data['cards_viewed'] == 3
    assert progress.data['_vocabulary_completion']['word_groups'] == {
        'familiar': sorted([known, old]), 'new': [fresh],
    }
    for path in (f'/learn/{lesson.id}/', f'/curriculum/lesson/{lesson.id}/vocabulary'):
        opened = client.get(path, follow_redirects=True)
        assert opened.status_code == 200
        page = BeautifulSoup(opened.data, 'html.parser')
        panel = page.select_one('#confirmed-lesson-result')
        assert panel.select_one('[data-vocabulary-stats]')
        assert panel.select_one('.lesson-result__header h2').get_text(strip=True) == 'Урок завершён!'
        fox = panel.select_one('.lesson-result__header img')
        assert fox['src'].endswith('/lesson-completion-fox.webp') and fox['alt'] == ''
        assert not panel.select_one('details')
        actions = panel.select('.lesson-result__actions a')
        assert [link.has_attr('data-result-primary') for link in actions] == [True, False, False]
        assert actions[-1]['href'] == f'/learn/{lesson.id}/?retry=true'
        assert not page.select_one('.vocabulary-cards-lesson')
    award = StreakEvent.query.filter_by(user_id=test_user.id, event_type='xp_linear').one()
    assert result['xp_awarded'] == award.details['xp'] > 0
    xp = UserStatistics.query.filter_by(user_id=test_user.id).one().total_xp
    retry = client.get(f'/learn/{lesson.id}/?retry=true')
    assert BeautifulSoup(retry.data, 'html.parser').select_one('.vocabulary-card')
    retry_key = f'curriculum_lesson_retry_{lesson.id}'
    with client.session_transaction() as session:
        assert session[retry_key] is True
    head = client.head(url, query_string={'from': 'linear_plan'})
    assert head.status_code == 200 and head.data == b'' and head.cache_control.no_store
    with client.session_transaction() as session:
        assert session[retry_key] is True
    assert client.post(url, json=confirmed).get_json()['result'] == result
    assert not BeautifulSoup(_get(app, client, lesson), 'html.parser').select_one('.vocabulary-card')
    assert client.get(url).get_json()['result'] == result
    db_session.expire_all()
    assert completion.one().completed_at == first_completed_at
    assert UserStatistics.query.filter_by(user_id=test_user.id).one().total_xp == xp
    assert LessonGrade.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).one().attempts_count == 1
    assert direction.repetitions == 3 and direction.next_review == due
    assert UserWord.query.filter_by(user_id=test_user.id).count() == 3
    fresh_word = UserWord.query.join(CollectionWords).filter(
        UserWord.user_id == test_user.id, CollectionWords.english_word == fresh,
    ).one()
    fresh_word.status = 'mastered'
    db_session.commit()
    assert client.get(url).get_json()['result'] == result
    assert client.post(_progress_url(app, lesson), json={
        'status': 'in_progress', 'data': {'_vocabulary_completion': {}},
    }).status_code == 400


@pytest.mark.parametrize('choices', [None, {'amber': 'new', 'removed': 'known'}])
def test_legacy_vocabulary_result_counts_current_deck_without_shipping_saved_choices(
    app: Flask, db_session: Session, test_user: User, client: FlaskClient, choices: dict[str, str] | None,
) -> None:
    from app.study.models import UserWord

    labels = ['Amber', 'anchor', 'chevron', 'drift', 'unlisted']
    lesson = _lesson(db_session, 'A1', [_word_item(label, '') for label in labels])
    for label, status, excluded in (
        ('amber', 'review', False), ('anchor', 'learning', False),
        ('chevron', 'new', False), ('drift', 'review', True),
    ):
        word = _db_word(db_session, label, None)
        entry = UserWord.get_or_create(test_user.id, word.id)
        entry.status = status
        entry.srs_excluded = excluded
    _db_word(db_session, 'unlisted', None)  # A dictionary row alone does not imply SRS enrollment.
    receipt = {'stats': {'familiar': 2, 'new': 1, 'previously_studied': 1}, 'xp_awarded': 0}
    data = {'_vocabulary_completion': receipt}
    if choices is not None:
        data['vocabulary_choices'] = choices
    progress = LessonProgress(user_id=test_user.id, lesson_id=lesson.id, status='completed', data=data)
    db_session.add(progress)
    db_session.commit()
    _login(client, test_user)
    with app.test_request_context():
        url = url_for('curriculum_lessons.vocabulary_result', lesson_id=lesson.id)

    result = client.get(url).get_json()['result']
    assert result['stats'] == receipt['stats']
    assert result['current_deck_metrics'] == {'total': 3, 'review': 1, 'learning': 1}
    assert {'word_groups', 'current_deck_groups', 'historical_choices'}.isdisjoint(result)
    assert not BeautifulSoup(_get(app, client, lesson), 'html.parser').select_one('.vocabulary-card')
    db_session.expire_all()
    assert progress.data == data
    assert UserWord.query.filter_by(user_id=test_user.id).count() == 4


def test_completed_vocabulary_uses_current_entry_source(
    app: Flask, db_session: Session, test_user: User, client: FlaskClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lesson = _lesson(db_session, 'A1', [_word_item('amber', '')])
    next_lesson = Lessons(module_id=lesson.module_id, number=2, title='Next course lesson',
                          type='vocabulary', content=lesson.content)
    db_session.add(next_lesson)
    progress = LessonProgress(user_id=test_user.id, lesson_id=lesson.id, status='completed', data={})
    db_session.add(progress)
    db_session.commit()
    _login(client, test_user)
    slots = [
        {'id': f'curriculum:{lesson.id}', 'kind': 'curriculum', 'data': {'lesson_id': lesson.id}, 'completed': True},
        {'id': 'srs:global', 'kind': 'srs', 'title': 'Next plan activity', 'url': '/study/', 'data': {}},
    ]
    monkeypatch.setattr('app.daily_plan.plan.get_daily_plan',
                        lambda user_id, db=None: {'mode': 'unified', 'required': slots})
    path = f'/learn/{lesson.id}/'
    plan_path = path + '?from=linear_plan&slot=curriculum'
    with app.test_request_context():
        endpoint = url_for('curriculum_lessons.vocabulary_result', lesson_id=lesson.id)

    def open_result(url: str, referer: str) -> dict:
        response = client.get(url, headers={'Referer': 'http://localhost'+referer})
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        return json.loads(html.split('savedResult: ', 1)[1].splitlines()[0].removesuffix(','))

    plan = open_result(plan_path, path)
    assert plan['daily_plan']['next_slot_title'] == 'Next plan activity'
    assert plan['daily_plan']['next_slot_url'] == '/study/'
    course = open_result(path, plan_path)
    assert course['daily_plan'] is None
    assert course['links']['next_lesson'] == f'/learn/{next_lesson.id}/'
    assert course['next_lesson_title'] == 'Next course lesson'

    via_api = client.get(endpoint + '?from=course', headers={'Referer': 'http://localhost'+plan_path})
    assert via_api.get_json()['result'] == course
    via_api = client.get(endpoint + '?from=linear_plan&slot=curriculum')
    assert via_api.get_json()['result'] == plan

    slots.pop()
    finished = open_result(plan_path, path)['daily_plan']
    assert finished['next_slot_url'] is None
    assert finished['day_secured']
    assert finished['dashboard_url'] == '/dashboard'

    slots.clear()
    response = client.get(plan_path + '&source=linear_plan&layout=wide&layout=compact')
    assert response.status_code == 302
    assert response.location == '/dashboard'
    assert open_result(path, plan_path) == course
    assert client.get(endpoint + '?from=linear_plan').get_json()['result'] == course


@pytest.mark.parametrize('is_admin', [False, True], ids=['learner', 'administrator'])
def test_lesson_entry_resumes_its_course_or_the_current_plan(
    app: Flask, db_session: Session, test_user: User, client: FlaskClient, monkeypatch: pytest.MonkeyPatch,
    is_admin: bool,
) -> None:
    first = _lesson(db_session, 'A1', [_word_item('amber', '')])
    current = Lessons(module_id=first.module_id, number=2, title='Next lesson',
                      type='vocabulary', content=first.content)
    future = Lessons(module_id=first.module_id, number=5, title='Later lesson',
                     type='vocabulary', content=first.content)
    db_session.add_all([current, future])
    db_session.flush()
    db_session.add_all([
        LessonProgress(user_id=test_user.id, lesson_id=first.id, status='completed', data={}),
        LessonProgress(user_id=test_user.id, lesson_id=future.id, status='in_progress', data={'legacy': True}),
    ])
    test_user.is_admin = is_admin
    db_session.commit()
    _login(client, test_user)
    review_url = '/study/cards?source=linear_plan&from=linear_plan&slot=srs'
    required = [{'kind': 'srs', 'id': 'srs:global', 'url': review_url, 'data': {}}]
    monkeypatch.setattr('app.daily_plan.plan.get_daily_plan', lambda user_id, db=None: {'required': required})
    path = f'/learn/{future.id}/'
    for query in ('source=linear_plan&from=linear_plan', 'from=linear_plan', 'source=linear_plan'):
        response = client.get(f'{path}?{query}')
        assert response.status_code == 302 and response.location == review_url
    course = client.get(path)
    assert course.status_code == 302 and course.location == f'/learn/{current.id}/'
    assert client.get(course.location).status_code == 200
    from app.daily_plan.linear.lesson_context import build_lesson_context

    with app.test_request_context(course.location, headers={'Referer': 'http://localhost' + path + '?from=linear_plan'}):
        assert not build_lesson_context(test_user.id, db_session, current.id).is_daily_plan
    assert client.get(f'/learn/{first.id}/').status_code == 200
    future_progress = LessonProgress.query.filter_by(user_id=test_user.id, lesson_id=future.id).one()
    assert future_progress.data == {'legacy': True}
    future_progress.status = 'completed'
    db_session.commit()
    for query in ('source=linear_plan&from=linear_plan', 'from=linear_plan', 'source=linear_plan'):
        response = client.get(f'{path}?{query}')
        assert response.status_code == 302 and response.location == review_url
    assert client.get(path).status_code == 200
    required[0]['completed'] = True
    assert client.get(f'{path}?source=linear_plan').location == '/dashboard'
    assert future_progress.data == {'legacy': True}
