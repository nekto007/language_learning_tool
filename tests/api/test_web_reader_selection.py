"""The browser selection shares the native reader inventory and deck quiz."""

from hashlib import sha256
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from bs4 import BeautifulSoup
from flask import Flask, g
from flask.testing import FlaskClient
import pytest

from app.auth.models import User
from app.books.models import Book, Chapter
from app.books.reader_vocabulary import plain_paragraphs, selection_context
from app.study.models import NativeReaderVocabulary, QuizDeck, QuizDeckWord
from app.utils.db import db
from app.words.models import CollectionWords
from tests.api.test_native_reader import enabled, learner, native_app, sync, word  # noqa: F401


@pytest.fixture
def fixture_book(native_app: Flask) -> tuple[Book, Chapter]:
    title = 'Synthetic expression reader ' + uuid4().hex[:8]
    book = Book(title=title, author='Fixture', chapters_cnt=1, rights_status='public_domain', is_published=True)
    db.session.add(book)
    db.session.flush()
    chapter = Chapter(
        book_id=book.id, chap_num=1, title='Two encounters', words=30,
        text_raw='A red kiosk nearby.\nWe turn aside at noon.\n\nFar from the station.\nWe turn aside at noon.',
    )
    db.session.add(chapter)
    db.session.commit()
    return book, chapter


def cookie_client(app: Flask, user: User) -> tuple[FlaskClient, dict[str, str]]:
    user.onboarding_completed = True
    db.session.commit()
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = user.get_id()
        session['_fresh'] = True
    g.pop('_login_user', None)
    g.pop('csrf_token', None)
    return client, {'X-CSRFToken': client.get('/csrf-token').json['csrf_token']}


def selection(chapter: Chapter, paragraph: int, phrase: str) -> dict:
    rendered = plain_paragraphs(chapter.text_raw)[paragraph]
    start = rendered.index(phrase)
    return {'revision': sha256(chapter.text_raw.encode()).hexdigest(), 'paragraph': paragraph,
            'start': start, 'end': start + len(phrase)}


def test_browser_selection_replays_and_converges_with_native(
    native_app: Flask, fixture_book: tuple[Book, Chapter],
) -> None:
    user, bearer = learner(native_app)
    client, csrf = cookie_client(native_app, user)
    book, chapter = fixture_book
    url = f'/words/reading-vocabulary/selection/{book.id}/{chapter.chap_num}'
    chapter.text_raw = chapter.text_raw.replace('turn aside', 'veer away')
    data = selection(chapter, 1, 'veer away')
    db.session.add(CollectionWords(english_word='veer away', russian_word='свернуть', level='A2'))
    db.session.commit()

    assert client.post(url, json=data).status_code == 400
    preview = client.post(url, json=data, headers=csrf)
    assert preview.status_code == 200, preview.json
    assert preview.json == {'english': 'veer away', 'context': 'We veer away at noon.', 'translation': 'свернуть'}
    assert db.session.get(NativeReaderVocabulary, user.id) is None
    data['translation'] = 'свернуть'  # noqa: RUF001 -- Russian translation fixture
    saved = client.post(url, json=data, headers=csrf)
    assert saved.status_code == 200, saved.json
    assert saved.headers['Cache-Control'] == 'private, no-store'
    assert not saved.json['already_added'] and saved.json['undo_receipt']
    replay = client.post(url, json=data, headers=csrf).json
    assert replay == {**saved.json, 'already_added': True, 'undo_receipt': None}

    native = native_app.test_client()
    state = sync(native, bearer, [], str(uuid4())).json
    assert state['cursor'] == 1 and len(state['words']) == 1
    item = state['words'][0]
    assert item['english'] == 'veer away'
    assert item['contexts'][0]['sentence'] == 'We veer away at noon.'
    assert item['contexts'][0]['location'] == {
        'title': book.title, 'bookID': book.id, 'chapter': 1, 'paragraph': 3,
    }
    assert not any(key.startswith('_') for key in item)
    assert QuizDeckWord.query.filter_by(custom_english='veer away').count() == 0
    from app.study.services.deck_service import DeckService
    deck = db.session.get(QuizDeck, db.session.get(NativeReaderVocabulary, user.id).payload['deck'])
    updated, error = DeckService.update_deck(deck.id, user.id, is_public=True, generate_share=True)
    assert updated is None and error and not deck.is_public and not deck.share_code


    g.pop('_login_user', None)
    review = client.get(saved.json['review_url'])
    assert review.status_code == 200
    deck_id = urlsplit(saved.json['review_url']).path.rsplit('/', 1)[-1]
    questions = client.get('/study/api/get-quiz-questions', query_string={
        'source': 'deck', 'deck_id': deck_id, 'reader_card': item['id'],
    })
    assert questions.status_code == 200
    assert len(questions.json['questions']) == 2
    assert all(q['word_id'] == item['serverWordID'] for q in questions.json['questions'])
    assert deck.id == user.default_study_deck_id
    assert QuizDeckWord.query.filter_by(deck_id=deck.id, word_id=item['serverWordID']).count() == 1

    soup = BeautifulSoup(review.get_data(as_text=True), 'html.parser')
    back = soup.find('a', string='Вернуться к чтению')['href']
    opened = client.get(back)
    assert parse_qs(urlsplit(opened.location).query)['reader_paragraph'] == ['1']
    assert client.get(saved.json['collection_url']).status_code == 200

    first_use = {**selection(chapter, 0, 'veer away'), 'translation': data['translation']}
    assert client.post(url, json=first_use, headers=csrf).status_code == 200
    both = sync(native, bearer, [], str(uuid4())).json
    assert both['cursor'] == 2 and len(both['words']) == 1
    assert {c['location']['paragraph'] for c in both['words'][0]['contexts']} == {1, 3}
    assert QuizDeckWord.query.filter_by(custom_english='veer away').count() == 0

    other, _ = learner(native_app)
    other_client, _ = cookie_client(native_app, other)
    assert other_client.get(back).status_code == 404
    g.pop('_login_user', None)
    assert other_client.get('/study/api/get-quiz-questions', query_string={
        'source': 'deck', 'deck_id': deck_id, 'reader_card': item['id'],
    }).status_code == 403

    g.pop('_login_user', None)
    chapter.text_raw = chapter.text_raw.replace('Far from the station.\nWe veer away at noon.', 'Far from the station.')
    db.session.commit()
    drift = client.get(back)
    assert parse_qs(urlsplit(drift.location).query)['reader_quote_missing'] == ['1']
    assert client.post(url, json=data, headers=csrf).status_code == 409


def test_native_lf_context_resolves_web_paragraph_and_manual_translation(
    native_app: Flask, fixture_book: tuple[Book, Chapter],
) -> None:
    user, bearer = learner(native_app)
    book, chapter = fixture_book
    incoming = word(english='turn aside', lemma='turn aside', sentence='We turn aside at noon.', translation='сворачивать')
    incoming['contexts'] = [{
        'sentence': incoming['sentence'], 'date': incoming['addedAt'],
        'location': {'title': book.title, 'bookID': book.id, 'chapter': chapter.chap_num, 'paragraph': 3},
    }]
    assert sync(native_app.test_client(), bearer, [incoming], str(uuid4())).status_code == 200
    client, csrf = cookie_client(native_app, user)
    response = client.get('/words/reading-vocabulary')
    assert response.status_code == 200
    soup = BeautifulSoup(response.get_data(as_text=True), 'html.parser')
    link = next(a['href'] for a in soup.select('a[href*="/context/"]') if incoming['id'] in a['href'])
    assert parse_qs(urlsplit(client.get(link).location).query)['reader_paragraph'] == ['1']

    payload = selection(chapter, 0, 'red kiosk')
    url = f'/words/reading-vocabulary/selection/{book.id}/{chapter.chap_num}'
    assert client.post(url, json=payload, headers=csrf).json['translation'] == ''
    payload['translation'] = 'красный киоск'
    assert client.post(url, json=payload, headers=csrf).status_code == 200


def test_selection_cannot_cross_visible_licensed_text(
    native_app: Flask, fixture_book: tuple[Book, Chapter],
) -> None:
    user, _ = learner(native_app)
    client, csrf = cookie_client(native_app, user)
    book, chapter = fixture_book
    book.rights_status = 'licensed'
    book.is_free_access = True
    book.allowed_text_percent = 30
    db.session.commit()
    url = f'/words/reading-vocabulary/selection/{book.id}/{chapter.chap_num}'
    payload = selection(chapter, 1, 'turn aside')
    assert client.post(url, json=payload, headers=csrf).status_code == 409
    book.allowed_text_percent = 0
    db.session.commit()
    assert client.post(url, json=payload, headers=csrf).status_code == 403
    assert db.session.get(NativeReaderVocabulary, user.id) is None



def test_selection_context_handles_an_abbreviation_and_a_boundary() -> None:
    paragraph = 'Go now. Dr. Avery will answer. It can wait. Stay here.'
    start = paragraph.index('Avery')
    assert selection_context(paragraph, start, start + len('Avery')) == 'Dr. Avery will answer.'
    end = paragraph.index('wait') + len('wait')
    assert selection_context(paragraph, start, end) == 'Dr. Avery will answer. It can wait.'


def test_phrase_undo_is_csrf_protected_owned_and_revision_bound(
    native_app: Flask, fixture_book: tuple[Book, Chapter],  # noqa: F811 -- pytest fixture
) -> None:
    user, _ = learner(native_app)
    browser, csrf = cookie_client(native_app, user)
    book, chapter = fixture_book
    url = f'/words/reading-vocabulary/selection/{book.id}/{chapter.chap_num}'
    undo_url = '/words/reading-vocabulary/selection/undo'
    data = selection(chapter, 1, 'turn aside') | {'translation': 'свернуть'}
    receipt = browser.post(url, json=data, headers=csrf).json['undo_receipt']
    body = {'receipt': receipt}
    assert browser.post(undo_url, json=body).status_code == 400
    other, _ = learner(native_app)
    other_browser, other_csrf = cookie_client(native_app, other)
    assert other_browser.post(undo_url, json=body, headers=other_csrf).status_code == 403
    g.pop('_login_user', None)
    assert browser.post(undo_url, json=body, headers=csrf).status_code == 200
    word, = db.session.get(NativeReaderVocabulary, user.id).payload['words'].values()
    assert word['deletedAt']
    owned_deck = db.session.get(NativeReaderVocabulary, user.id).payload['deck']
    mirror = QuizDeckWord.query.filter_by(deck_id=owned_deck, custom_english='turn aside')
    assert mirror.count() == 0
    assert browser.post(undo_url, json=body, headers=csrf).status_code == 409

    fresh = browser.post(url, json=data, headers=csrf).json['undo_receipt']
    assert fresh and fresh != receipt
    another_context = selection(chapter, 0, 'turn aside') | {'translation': 'свернуть'}
    duplicate = browser.post(url, json=another_context, headers=csrf).json
    assert duplicate['already_added'] and duplicate['undo_receipt'] is None
    assert browser.post(undo_url, json={'receipt': fresh}, headers=csrf).status_code == 409
    assert mirror.count() == 1


def test_expression_eligibility_and_dictionary_priority(
    native_app: Flask, fixture_book: tuple[Book, Chapter],  # noqa: F811 -- pytest fixture
) -> None:
    from app.books.sentence_translation import store_translation

    user, _ = learner(native_app)
    browser, csrf = cookie_client(native_app, user)
    book, chapter = fixture_book
    book.machine_translation_allowed = True
    chapter.text_raw = (
        'We look after small cats outside.\n\nCome along.\n\nGo home now.\n\n'
        'They stay in the middle of the road today.\n\nShe waits. They leave.'
    )
    db.session.add_all([
        CollectionWords(english_word='look after', russian_word='присматривать', level='A2'),
        CollectionWords(english_word='come along', russian_word='пойдём', level='A2'),
        CollectionWords(english_word='in the middle of the road', russian_word='посреди дороги', level='A2'),
    ])
    store_translation('after small cats outside', 'за маленькими кошками снаружи', origin='manual')
    db.session.commit()
    url = f'/words/reading-vocabulary/selection/{book.id}/{chapter.chap_num}'
    cases = [
        (0, 'look after', True, True),
        (0, 'small cats', True, False),
        (0, 'after small cats outside', True, False),
        (0, 'look after small cats outside', False, False),
        (0, 'We look after small cats outside.', False, False),
        (1, 'Come along.', True, True),
        (2, 'Go home now.', False, False),
        (3, 'in the middle of the road', True, True),
        (4, 'She waits. They leave.', False, False),
    ]
    assert browser.post(url + '/eligibility', json=selection(chapter, 0, 'look after')).status_code == 400
    for paragraph, phrase, allowed, dictionary in cases:
        payload = selection(chapter, paragraph, phrase)
        probe = browser.post(url + '/eligibility', json=payload, headers=csrf)
        assert probe.json == browser.post(url, json={**payload, 'eligibility_only': True}, headers=csrf).json
        assert probe.json == {'saveable': allowed, 'dictionary': dictionary}, phrase
        if not allowed:
            rejected = browser.post(url, json={**payload, 'translation': 'вариант'}, headers=csrf)
            assert rejected.status_code == 400
            assert rejected.json['error'] == 'invalid_input' and 'до 4 слов' in rejected.json['message']
    assert db.session.get(NativeReaderVocabulary, user.id) is None

    for paragraph, phrase, expected, origin in [
        (0, 'look after', 'присматривать', None),
        (0, 'after small cats outside', 'за маленькими кошками снаружи', 'manual'),
        (0, 'small cats', '', None),
        (1, 'Come along.', 'пойдём', None),
    ]:
        payload = selection(chapter, paragraph, phrase)
        preview = browser.post(url, json={**payload, 'include_cached_translation': True}, headers=csrf)
        assert preview.status_code == 200 and preview.json['translation'] == expected
        assert preview.json['translation_origin'] == origin
    payload = selection(chapter, 1, 'Come along.') | {'translation': 'пойдём'}
    assert browser.post(url, json=payload, headers=csrf).status_code == 200
    word, = db.session.get(NativeReaderVocabulary, user.id).payload['words'].values()
    assert word['lemma'] == 'come along' and word.get('serverWordID')


def test_reader_default_fallback_and_undo_do_not_remove_an_existing_phrase(
    native_app: Flask, fixture_book: tuple[Book, Chapter],
) -> None:
    user, _ = learner(native_app)
    browser, csrf = cookie_client(native_app, user)
    book, chapter = fixture_book
    public = QuizDeck(user_id=user.id, title='Общая', is_public=True, share_code='fixture-public')
    private = QuizDeck(user_id=user.id, title='Мои слова', is_public=False)
    db.session.add_all([public, private])
    db.session.flush()
    user.default_study_deck_id = public.id
    row = QuizDeckWord(deck_id=private.id, custom_english='Turn  aside', custom_russian='Отойти',
                       custom_sentences='Existing example.')
    db.session.add(row)
    db.session.commit()

    url = f'/words/reading-vocabulary/selection/{book.id}/{chapter.chap_num}'
    data = selection(chapter, 0, 'turn aside') | {'translation': 'отойти'}
    saved = browser.post(url, json=data, headers=csrf)
    assert saved.status_code == 200 and saved.json['undo_receipt']
    db.session.refresh(user)
    assert user.default_study_deck_id == private.id
    assert public.is_public and public.share_code == 'fixture-public' and public.words.count() == 0
    state = db.session.get(NativeReaderVocabulary, user.id)
    assert next(iter(state.payload['words'].values()))['_deckWord'] == row.id
    assert row.custom_sentences == 'Existing example.\n\nWe turn aside at noon.'

    undone = browser.post('/words/reading-vocabulary/selection/undo', headers=csrf,
                          json={'receipt': saved.json['undo_receipt']})
    assert undone.status_code == 200
    assert private.words.one().id == row.id


def test_shared_text_mirror_survives_removal_of_one_reader_word(
    native_app: Flask, fixture_book: tuple[Book, Chapter],
) -> None:
    user, bearer = learner(native_app)
    browser, csrf = cookie_client(native_app, user)
    book, chapter = fixture_book
    url = f'/words/reading-vocabulary/selection/{book.id}/{chapter.chap_num}'
    data = selection(chapter, 0, 'turn aside') | {'translation': 'отойти'}
    saved = browser.post(url, json=data, headers=csrf)
    assert saved.status_code == 200 and saved.json['undo_receipt']
    native = native_app.test_client()
    alternate = word(english='Turn  aside', lemma='turn-aside', translation='ОТОЙТИ')
    assert sync(native, bearer, [alternate], str(uuid4())).status_code == 200
    state = db.session.get(NativeReaderVocabulary, user.id)
    first, second = state.payload['words'].values()
    assert first['id'] != second['id'] and first['_deckWord'] == second['_deckWord']
    deck = db.session.get(QuizDeck, user.default_study_deck_id)
    row = deck.words.one()
    assert row.custom_english == 'turn aside'
    assert 'We turn aside at noon.' in row.custom_sentences
    g.pop('_login_user', None)
    undo = browser.post('/words/reading-vocabulary/selection/undo',
                        headers=csrf, json={'receipt': saved.json['undo_receipt']})
    assert undo.status_code == 200
    assert deck.words.one().id == row.id


@pytest.mark.parametrize('dictionary_translation', ['свернуть', ''], ids=['different-translation', 'blank-translation'])
def test_reader_quiz_uses_saved_translation_without_changing_the_regular_deck(
    native_app: Flask, fixture_book: tuple[Book, Chapter], dictionary_translation: str,
) -> None:
    user, _ = learner(native_app)
    browser, csrf = cookie_client(native_app, user)
    book, chapter = fixture_book
    phrase = 'wheel about' if dictionary_translation else 'spin round'
    chapter.text_raw = chapter.text_raw.replace('turn aside', phrase)
    dictionary = CollectionWords(english_word=phrase, russian_word=dictionary_translation, level='A2')
    db.session.add(dictionary)
    db.session.commit()

    saved_translation = 'резко повернуться'
    url = f'/words/reading-vocabulary/selection/{book.id}/{chapter.chap_num}'
    saved = browser.post(url, json=selection(chapter, 1, phrase) | {'translation': saved_translation}, headers=csrf)
    assert saved.status_code == 200 and saved.json['review_url']

    review_url = urlsplit(saved.json['review_url'])
    deck_id = int(review_url.path.rsplit('/', 1)[-1])
    reader_card, = parse_qs(review_url.query)['reader_card']
    quiz_url = '/study/api/get-quiz-questions'
    deck_query = {'source': 'deck', 'deck_id': deck_id}
    reader = browser.get(quiz_url, query_string=deck_query | {'reader_card': reader_card})
    assert reader.status_code == 200
    assert {(q['text'], q['answer'], q['word_id']) for q in reader.json['questions']} == {
        (phrase, saved_translation, dictionary.id), (saved_translation, phrase, dictionary.id),
    }

    regular = browser.get(quiz_url, query_string=deck_query)
    assert regular.status_code == 200
    assert {(q['text'], q['answer'], q['word_id']) for q in regular.json['questions']} == (
        {(phrase, dictionary_translation, dictionary.id), (dictionary_translation, phrase, dictionary.id)}
        if dictionary_translation else set()
    )

    db.session.refresh(dictionary)
    entry = QuizDeckWord.query.filter_by(deck_id=deck_id, word_id=dictionary.id).one()
    assert dictionary.russian_word == dictionary_translation
    assert entry.custom_english is None and entry.custom_russian is None
