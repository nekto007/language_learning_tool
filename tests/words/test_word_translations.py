"""Word locales on learner surfaces, including the SRS workload."""
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event

from app.curriculum.models import ExplanationLocale
from app.srs.counting import localized_srs_unreachable, plan_srs_workload
from app.study.models import QuizDeckWord, UserCardDirection, UserWord
from app.utils.db import db
from app.words.models import CollectionWords, WordTranslation
from app.words.translations import word_translation, word_translations


def test_published_regional_translations_and_legacy_russian(db_session):
    db_session.add_all([
        ExplanationLocale(code=code, name=code, enabled=True)
        for code in ('es-ES', 'es-419', 'pt-BR', 'pt-PT')
    ])
    db_session.flush()
    word = CollectionWords(english_word='pen', russian_word='ручка')
    db_session.add(word)
    db_session.flush()
    db_session.add_all([
        WordTranslation(word_id=word.id, locale='es-ES', translation='bolígrafo', status='published'),
        WordTranslation(word_id=word.id, locale='es-419', translation='pluma', status='draft'),
        WordTranslation(word_id=word.id, locale='pt-BR', translation='caneta', status='published'),
    ])
    db_session.flush()

    assert word_translation(word, 'ru') == 'ручка'
    assert word_translation(word, 'fr-FR') is None
    assert word_translations([word], 'es-419') == {word.id: 'bolígrafo'}
    assert word_translation(word, 'pt-PT') == 'caneta'
    draft = db_session.get(WordTranslation, (word.id, 'es-419'))
    draft.status = 'published'
    assert word_translation(word, 'es-419') == 'pluma'


def test_global_srs_filters_dictionary_in_batches_and_deck_quiz_keeps_legacy_words(authenticated_client, test_user, db_session, quiz_deck):
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    db_session.flush()
    test_user.explanation_locale = 'fr-FR'
    now = datetime.now(UTC).replace(tzinfo=None)
    words = []
    for index in range(10):
        word = CollectionWords(english_word=f'lesson-word-{index}', russian_word=f'русский-{index}',
                               sentences='[{"en":"An example.","ru":"Русский пример."}]', level='A1')
        db_session.add(word)
        db_session.flush()
        words.append(word)
        owned = UserWord.get_or_create(test_user.id, word.id)
        db_session.add(QuizDeckWord(deck_id=quiz_deck.id, word_id=word.id, user_word_id=owned.id,
                                    order_index=index))
        db_session.add(UserCardDirection(user_word_id=owned.id, direction='eng-rus', state='review',
                                        next_review=now - timedelta(days=1), first_reviewed=now - timedelta(days=2)))
    db_session.commit()
    assert plan_srs_workload(test_user.id) == (0, 0, 0)
    assert localized_srs_unreachable(test_user.id)
    assert not authenticated_client.get('/study/api/get-study-items?source=linear_plan&from=linear_plan&slot=srs').json['items']

    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().startswith('SELECT word_translations.word_id,'):
            statements.append(statement)

    event.listen(db.engine, 'before_cursor_execute', record)
    try:
        for count in (1, 8):
            for word in words[:count]:
                if db_session.get(WordTranslation, (word.id, 'fr-FR')) is None:
                    db_session.add(WordTranslation(word_id=word.id, locale='fr-FR', status='published',
                                                  translation=f'français-{word.id}'))
            db_session.commit()
            statements.clear()
            items = authenticated_client.get('/study/api/get-study-items?source=linear_plan&from=linear_plan&slot=srs').json['items']
            assert {item['word_id'] for item in items} == {word.id for word in words[:count]}
            assert all(item['translation'].startswith('français-') and item['examples'] == 'An example.' for item in items)
            assert len(statements) == 1
            assert not localized_srs_unreachable(test_user.id)
        questions = authenticated_client.get(f'/study/api/get-quiz-questions?source=deck&deck_id={quiz_deck.id}').json['questions']
        assert {question['word_id'] for question in questions} == {word.id for word in words}
        assert any('русский' in str(question) for question in questions)
        deck_items = authenticated_client.get(f'/study/api/get-study-items?source=deck&deck_id={quiz_deck.id}').json['items']
        assert {item['word_id'] for item in deck_items} == {word.id for word in words}
        assert all(item['translation'].startswith('русский-') for item in deck_items)
    finally:
        event.remove(db.engine, 'before_cursor_execute', record)

    response = authenticated_client.post('/study/api/update-study-item', json={
        'word_id': words[-1].id, 'direction': 'eng-rus', 'quality': 3,
    })
    assert response.status_code == 409


def test_word_api_retains_russian_and_popup_uses_active_language(authenticated_client, test_user, db_session):
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    word = CollectionWords(english_word='spell', russian_word='произнести по буквам', level='A0')
    db_session.add(word)
    db_session.flush()
    test_user.explanation_locale = 'fr-FR'
    db_session.add(WordTranslation(word_id=word.id, locale='fr-FR', status='published', translation='épeler'))
    db_session.commit()

    record = authenticated_client.get(f'/api/words/{word.id}').json
    assert record['russian_word'] == 'произнести по буквам'
    assert 'translation_locale' not in record
    popup = authenticated_client.get('/api/word-translation/spell').json
    assert popup['id'] == word.id and popup['translation'] == 'épeler'
    test_user.explanation_locale = 'ru'
    db_session.commit()
    assert authenticated_client.get('/api/word-translation/spell').json['translation'] == 'произнести по буквам'


@pytest.mark.parametrize('already_enrolled', [False, True], ids=['new', 'due'])
def test_browser_srs_has_explicit_localized_example_fields(
    authenticated_client, test_user, db_session, already_enrolled: bool,
) -> None:
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    word = CollectionWords(english_word='bookshop', russian_word='книжный магазин',
                           sentences='[ {"en": "The bookshop is open.", "ru": "Книжный магазин открыт."} ]')
    db_session.add(word)
    db_session.flush()
    test_user.explanation_locale = 'fr-FR'
    db_session.add(WordTranslation(word_id=word.id, locale='fr-FR', status='published',
                                   translation='librairie', example_translation='La librairie est ouverte.'))
    if already_enrolled:
        owned = UserWord.get_or_create(test_user.id, word.id)
        now = datetime.now(UTC).replace(tzinfo=None)
        db_session.add(UserCardDirection(user_word_id=owned.id, direction='eng-rus', state='review',
                                        next_review=now - timedelta(days=1), first_reviewed=now - timedelta(days=2)))
    db_session.commit()

    response = authenticated_client.get('/study/api/get-study-items')
    assert response.status_code == 200
    items = [item for item in response.json['items'] if item['word_id'] == word.id]
    assert items
    for item in items:
        assert item['translation_locale'] == 'fr-FR'
        assert item['example_en'] == 'The bookshop is open.'
        assert item['example_ru'] == 'La librairie est ouverte.'


def test_daily_plan_mix_counts_the_same_translated_words_it_serves(
    authenticated_client, test_user, db_session, quiz_deck,
) -> None:
    from app.daily_plan.assembler import _count_srs_due, _has_guided_recall_content
    from app.srs.counting import count_due_cards

    word = CollectionWords(english_word='bookshop', russian_word='книжный магазин')
    db_session.add_all([ExplanationLocale(code='fr-FR', name='Français', enabled=True), word])
    db_session.flush()
    test_user.explanation_locale = 'fr-FR'
    owned = UserWord.get_or_create(test_user.id, word.id)
    now = datetime.now(UTC).replace(tzinfo=None)
    db_session.add_all([
        QuizDeckWord(deck_id=quiz_deck.id, word_id=word.id, user_word_id=owned.id),
        UserCardDirection(user_word_id=owned.id, direction='eng-rus', state='review',
                          next_review=now - timedelta(days=1), first_reviewed=now - timedelta(days=2)),
    ])
    db_session.commit()
    api = '/study/api/get-study-items'
    mix = api + '?source=daily_plan_mix'
    named_deck = f'{api}?source=deck&deck_id={quiz_deck.id}'

    assert authenticated_client.get(mix).json['items'] == []
    assert _count_srs_due(test_user.id) == 0
    assert not _has_guided_recall_content(test_user.id)
    assert count_due_cards(test_user.id, word_ids=[word.id]) == 1
    assert [card['translation'] for card in authenticated_client.get(named_deck).json['items']] == ['книжный магазин']

    db_session.add(WordTranslation(word_id=word.id, locale='fr-FR', status='published', translation='librairie'))
    db_session.commit()
    items = authenticated_client.get(mix).json['items']
    assert [(card['word_id'], card['translation']) for card in items] == [(word.id, 'librairie')]
    assert _count_srs_due(test_user.id) == len(items)
    assert _has_guided_recall_content(test_user.id)


@pytest.mark.parametrize('russian_gloss', [None, '', ' \t\n'], ids=['missing', 'empty', 'blank'])
def test_russian_srs_counters_exclude_existing_cards_without_a_gloss(
    authenticated_client, test_user, db_session, russian_gloss: str | None,
) -> None:
    from app.srs.counting import count_due_by_states, count_due_cards, count_old_review_debt, count_pending_new
    from app.study.services.srs_service import SRSService

    invalid = CollectionWords(english_word='syllable', russian_word=russian_gloss)
    valid = CollectionWords(english_word='letter', russian_word='буква')
    db_session.add_all([invalid, valid])
    db_session.flush()
    now = datetime.now(UTC).replace(tzinfo=None)
    for word in (invalid, valid):
        owned = UserWord.get_or_create(test_user.id, word.id)
        db_session.add(UserCardDirection(user_word_id=owned.id, direction='eng-rus', state='review',
                                        next_review=now - timedelta(days=40), first_reviewed=now - timedelta(days=60)))
    db_session.add(UserCardDirection(user_word_id=UserWord.get_or_create(test_user.id, invalid.id).id,
                                    direction='rus-eng', state='new', next_review=now))
    db_session.commit()

    items = authenticated_client.get('/study/api/get-study-items').json['items']
    assert {item['word_id'] for item in items} == {valid.id}
    assert count_due_cards(test_user.id) == 1
    assert count_due_by_states(test_user.id, states=('review',)) == 1
    assert count_pending_new(test_user.id) == 0
    assert count_old_review_debt(test_user.id) == 1
    assert SRSService.get_card_counts(test_user.id)['due_count'] == 1

    invalid.russian_word = 'слог'
    db_session.commit()
    assert count_due_cards(test_user.id) == 2
    assert count_pending_new(test_user.id) == 1


def test_next_review_label_uses_the_mix_or_named_deck_locale(authenticated_client, test_user, db_session, quiz_deck) -> None:
    from app.utils.time_utils import _get_user_timezone

    localized = CollectionWords(english_word='bookshop')
    russian = CollectionWords(english_word='letter', russian_word='буква')
    db_session.add_all([ExplanationLocale(code='fr-FR', name='Français', enabled=True), localized, russian])
    db_session.flush()
    test_user.explanation_locale = 'fr-FR'
    db_session.add(WordTranslation(word_id=localized.id, locale='fr-FR', status='published', translation='librairie'))
    now = datetime.now(UTC).replace(tzinfo=None)
    future = (now + timedelta(days=1), now + timedelta(days=2))
    for word, due in zip((localized, russian), future, strict=True):
        owned = UserWord.get_or_create(test_user.id, word.id)
        db_session.add_all([
            QuizDeckWord(deck_id=quiz_deck.id, word_id=word.id, user_word_id=owned.id),
            UserCardDirection(user_word_id=owned.id, direction='eng-rus', state='review', next_review=due,
                              first_reviewed=now - timedelta(days=2)),
        ])
    db_session.commit()

    zone = _get_user_timezone(test_user.id, db)
    mix_label, deck_label = [value.replace(tzinfo=UTC).astimezone(zone).strftime('%d.%m, %H:%M') for value in future]
    mix = authenticated_client.get('/study/cards?source=daily_plan_mix')
    named_deck = authenticated_client.get(f'/study/cards/deck/{quiz_deck.id}')
    assert mix.status_code == named_deck.status_code == 200
    assert f'<strong>{mix_label}</strong>' in mix.text
    assert f'<strong>{deck_label}</strong>' in named_deck.text


def test_locale_or_translation_change_invalidates_cached_browser_round(app, test_user, db_session):
    from app.study.web_card_round import open_round

    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    word = CollectionWords(english_word='pen', russian_word='ручка')
    db_session.add(word)
    db_session.flush()
    scope = {'source': 'auto'}
    with app.test_request_context():
        russian, created = open_round(test_user.id, 'cards', scope=scope)
        assert created
    test_user.explanation_locale = 'fr-FR'
    db_session.flush()
    with app.test_request_context(f'/?card_session={russian.id}'):
        french, created = open_round(test_user.id, 'cards', scope=scope)
        assert created and french.id != russian.id
    with app.test_request_context(f'/?card_session={french.id}'):
        resumed, created = open_round(test_user.id, 'cards', scope=scope)
        assert not created and resumed.id == french.id
    db_session.add(WordTranslation(word_id=word.id, locale='fr-FR', translation='stylo', status='published'))
    db_session.flush()
    with app.test_request_context(f'/?card_session={french.id}'):
        refreshed, created = open_round(test_user.id, 'cards', scope=scope)
        assert created and refreshed.id != french.id


def test_reader_and_deck_can_add_words_with_legacy_dictionary_gloss(authenticated_client, quiz_deck, test_user, db_session):
    from app.study.services.deck_service import DeckService

    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    word = CollectionWords(english_word='unknown-word', russian_word='слово без перевода')
    db_session.add(word)
    db_session.flush()
    test_user.explanation_locale = 'fr-FR'
    db_session.commit()

    response = authenticated_client.post('/api/add-to-learning', json={'word_id': word.id})
    assert response.status_code == 200 and response.json['success']
    assert DeckService.add_bulk_words_to_deck(quiz_deck.id, test_user.id, [word.id]) == (1, 0)
    assert UserWord.query.filter_by(user_id=test_user.id, word_id=word.id).one()


def test_legacy_deck_words_remain_playable_in_both_quiz_modes(
    authenticated_client, test_user, db_session, quiz_deck_custom_words,
):
    from app.daily_plan.linear.slots.srs_slot import _count_user_deck_quiz_words

    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    untranslated = CollectionWords(english_word='untranslated-dictionary-entry', russian_word='словарное')
    db_session.add(untranslated)
    db_session.flush()
    test_user.explanation_locale = 'fr-FR'
    db_session.add(QuizDeckWord(
        deck_id=quiz_deck_custom_words.id, word_id=untranslated.id, order_index=2,
        custom_english='untranslated-dictionary-entry', custom_russian='переопределение',
    ))
    db_session.commit()
    assert _count_user_deck_quiz_words(test_user.id, db) == 3

    for source in (f'deck&deck_id={quiz_deck_custom_words.id}', 'linear_plan_deck_quiz'):
        response = authenticated_client.get(f'/study/api/get-quiz-questions?count=6&source={source}')
        assert response.status_code == 200
        questions = response.json['questions']
        assert len(questions) == 6
        assert {question['word_id'] for question in questions} == {None, untranslated.id}
        assert {q['text'] for q in questions if q['word_id'] is None} == {'custom1', 'custom2', 'кастом1', 'кастом2'}


def test_copy_deck_keeps_custom_cards_and_dictionary_cards_without_localized_gloss(
    quiz_deck_custom_words, test_user, db_session,
):
    from app.study.services.deck_service import DeckService

    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    word = CollectionWords(english_word='untranslated-copy-entry', russian_word='словарное')
    db_session.add(word)
    db_session.flush()
    test_user.explanation_locale = 'fr-FR'
    db_session.add(QuizDeckWord(deck_id=quiz_deck_custom_words.id, word_id=word.id, order_index=2))
    db_session.commit()
    deck, error = DeckService.copy_deck(quiz_deck_custom_words.id, test_user.id)
    assert error is None
    assert {item.word_id for item in deck.words} == {None, word.id}
    assert {item.custom_english for item in deck.words if item.word_id is None} == {'custom1', 'custom2'}
