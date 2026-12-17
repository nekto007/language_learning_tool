"""A set entry's own translation (``word_set_words.translation``).

Curated sets carry a translation reviewed to be distinct within the set; the
shared dictionary row keeps its own. Every learner-facing set reader must show
the set's, and none of them may write it into the dictionary.
"""
from __future__ import annotations

import uuid

import pytest

from app.study.models import UserWord, WordSet, WordSetWord
from app.study.services import WordSetService
from app.study.services.word_set_service import SetWord
from app.utils.db import db as real_db
from app.words.models import CollectionWords

# (english, dictionary translation, set translation)
ROWS = [
    ('a piece of cake', 'кусок торта, проще простого, легкотня', 'проще простого'),
    ('break the ice', 'сломать лёд, растопить лёд', 'растопить лёд'),
    ('spill the beans', 'рассыпать бобы, проболтаться', 'проболтаться'),
    ('hit the books', 'ударить книги, засесть за учёбу', 'засесть за учёбу'),
    ('under the weather', 'под погодой', None),  # no set translation: dictionary wins
]


def _make_set(db_session, *, rows=ROWS, published=True):
    suffix = uuid.uuid4().hex[:8]
    word_set = WordSet(
        slug=f'le-tr-{suffix}', name='Идиомы', accent='amber',
        is_published=published, course='living_english',
    )
    db_session.add(word_set)
    db_session.flush()
    words = []
    for index, (eng, dictionary, translation) in enumerate(rows):
        word = CollectionWords(
            english_word=f'{eng} {suffix}', russian_word=dictionary, level='A2', item_type='idiom',
        )
        db_session.add(word)
        db_session.flush()
        db_session.add(WordSetWord(
            set_id=word_set.id, word_id=word.id, order_index=index, translation=translation,
        ))
        words.append(word)
    db_session.commit()
    return word_set, words


def _shown(row):
    return row[2] or row[1]


class TestGetWords:
    def test_prefers_the_set_translation(self, db_session):
        word_set, words = _make_set(db_session)
        served = WordSetService.get_words(word_set.id)

        assert [w.id for w in served] == [w.id for w in words]
        assert [w.russian_word for w in served] == [_shown(r) for r in ROWS]
        assert [w.dictionary_russian for w in served] == [r[1] for r in ROWS]
        assert all(isinstance(w, SetWord) for w in served)
        # Pass-through of everything else.
        assert served[0].english_word == words[0].english_word
        assert served[0].level == 'A2'

    def test_dictionary_row_is_never_written(self, db_session):
        word_set, words = _make_set(db_session)
        WordSetService.get_words(word_set.id)
        assert not real_db.session.dirty
        real_db.session.commit()
        real_db.session.expire_all()
        assert real_db.session.get(CollectionWords, words[0].id).russian_word == ROWS[0][1]

    @pytest.mark.parametrize('dictionary', [None, '', ' \t '])
    def test_set_translation_keeps_a_phrase_without_dictionary_translation(
        self, db_session, dictionary,
    ):
        rows = [('pull my leg', dictionary, 'разыгрывать'), ('bare phrase', dictionary, None)]
        word_set, words = _make_set(db_session, rows=rows)

        served = WordSetService.get_words(word_set.id)
        assert [(w.id, w.russian_word) for w in served] == [(words[0].id, 'разыгрывать')]

        listed = {e['set'].id: e['word_count'] for e in WordSetService.list_published()}
        assert listed[word_set.id] == 1

    def test_blank_set_translation_falls_back_to_dictionary(self, db_session):
        rows = [('lose track', 'потерять счёт', '  ')]
        word_set, _ = _make_set(db_session, rows=rows)
        assert [w.russian_word for w in WordSetService.get_words(word_set.id)] == ['потерять счёт']


class TestLearnerSurfaces:
    @pytest.fixture(autouse=True)
    def _offered_today(self, monkeypatch):
        # Living English pages open only for the unit today's plan offers;
        # these tests are about what the page shows once it is open.
        import app.study.services.living_english as gate
        monkeypatch.setattr(gate, 'living_english_set_accessible', lambda user_id, word_set, db: True)

    def test_set_page_shows_the_set_translation(self, authenticated_client, db_session):
        word_set, _ = _make_set(db_session)
        html = authenticated_client.get(f'/study/sets/{word_set.slug}').get_data(as_text=True)

        assert 'проболтаться' in html
        assert 'рассыпать бобы' not in html
        assert 'под погодой' in html  # no set translation → dictionary

    def test_quiz_answers_and_distractors_use_set_translations(
        self, authenticated_client, db_session, monkeypatch,
    ):
        word_set, words = _make_set(db_session)
        shown = {_shown(r) for r in ROWS}
        by_english = {w.english_word: _shown(r) for w, r in zip(words, ROWS)}

        import app.study.services.quiz_service as quiz_service
        monkeypatch.setattr(quiz_service.random, 'choice', lambda seq: 'multiple_choice')

        payload = authenticated_client.get(
            f'/study/api/get-quiz-questions?source=word_set&set={word_set.slug}&count=20'
        ).get_json()
        assert payload['status'] == 'success'

        mc = [q for q in payload['questions']
              if q['type'] == 'multiple_choice' and q['direction'] == 'eng_to_rus']
        assert mc
        for question in mc:
            assert question['answer'] == by_english[question['text']]
            in_set = [o for o in question['options'] if o in shown]
            # correct answer + themed distractors, all from set translations
            assert len(in_set) >= 3

        reverse = [q for q in payload['questions'] if q['direction'] == 'rus_to_eng']
        assert reverse
        for question in reverse:
            assert question['text'] in shown
            assert by_english[question['answer']] == question['text']

    def test_add_to_study_skips_entries_without_a_dictionary_translation(
        self, db_session, test_user,
    ):
        # Cards render ``CollectionWords.russian_word``; a set-only translation
        # would leave the card's back side empty.
        rows = [('pull my leg', None, 'разыгрывать'), ('call it a day', 'хватит на сегодня', 'закончить')]
        word_set, words = _make_set(db_session, rows=rows)

        assert WordSetService.add_to_study(word_set.id, test_user.id) == 1
        added = {uw.word_id for uw in UserWord.query.filter_by(user_id=test_user.id).all()}
        assert words[1].id in added
        assert words[0].id not in added
        # The dictionary stays as it was.
        assert real_db.session.get(CollectionWords, words[1].id).russian_word == 'хватит на сегодня'
