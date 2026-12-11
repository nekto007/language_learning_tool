"""Public dictionary word checks and their bounded candidate queries."""

from itertools import combinations
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup
import pytest
from sqlalchemy import event

from app.study.services.quiz_service import _answer_variants
from app.utils.db import db
from app.words.models import CollectionWords, WordContrast
from app.words.routes import _has_public_word_page
from app.words.word_check import build_word_check


@pytest.fixture
def check_words(db_session) -> dict[str, CollectionWords]:
    translations = {
        'shadow': ('тень', 'A2'),
        'shade': ('тень, оттенок', 'A2'),
        'glare': ('блик', 'A2'),
        'spark': ('искра', 'A2'),
        'glow': ('сияние', 'A2'),
        'sunbeam': ('луч', 'A2'),
        'lightning': ('молния', 'B1'),
        'thunder': ('гром', 'B1'),
        'sunrise': ('рассвет', 'B1'),
        'sunset': ('закат', 'B1'),
        'private': ('закрытый', 'C2'),
    }
    words = {
        english: CollectionWords(english_word=english, russian_word=russian, level=level)
        for english, (russian, level) in translations.items()
    }
    db_session.add_all(words.values())
    db_session.flush()
    return words


def test_questions_prefer_related_and_keep_options_semantically_distinct(check_words: dict) -> None:
    word = check_words['shadow']
    related = [check_words[name] for name in ('private', 'shade', 'lightning', 'glare')]
    questions = build_word_check(word, related, _has_public_word_page)
    assert [question.prompt for question in questions] == ['тень', 'shade', 'lightning']
    assert build_word_check(word, related, _has_public_word_page) == questions
    first = questions[0]
    assert first.to_english
    assert len(set(first.options)) == 4
    assert first.options[first.correct_index] == 'shadow'
    assert {'lightning', 'glare'} <= set(first.options)
    assert 'shade' not in first.options and 'private' not in first.options
    translations = [item.russian_word for item in CollectionWords.query.filter(CollectionWords.english_word.in_(first.options))]
    assert all(_answer_variants(a).isdisjoint(_answer_variants(b)) for a, b in combinations(translations, 2))

    for question in questions[1:]:
        assert not question.to_english
        original = check_words[question.prompt]
        assert len(question.options) == 4
        assert question.options[question.correct_index] == original.russian_word
        level_translations = {word.russian_word for word in CollectionWords.query.filter_by(level=original.level)}
        assert set(question.options) <= level_translations
        assert all(
            _answer_variants(a).isdisjoint(_answer_variants(b))
            for a, b in combinations(question.options, 2)
        )


def test_questions_fill_from_same_level_with_one_query(check_words: dict) -> None:
    statements = []

    def track_query(conn, cursor, statement: str, parameters, context, executemany) -> None:
        statements.append(statement)

    event.listen(db.engine, 'before_cursor_execute', track_query)
    try:
        questions = build_word_check(check_words['shadow'], [], _has_public_word_page)
    finally:
        event.remove(db.engine, 'before_cursor_execute', track_query)

    assert len(statements) == 1
    first = questions[0]
    assert first.to_english and len(first.options) == 4
    prompts = [first.options[first.correct_index], *(question.prompt for question in questions[1:])]
    assert len(set(prompts)) == 3
    assert CollectionWords.query.filter(
        CollectionWords.english_word.in_(prompts), CollectionWords.level == 'A2',
    ).count() == 3


def test_questions_with_insufficient_distinct_options_are_omitted(check_words: dict, monkeypatch) -> None:
    pool = [check_words[name] for name in ('lightning', 'thunder', 'sunrise', 'sunset')]
    monkeypatch.setattr('app.words.word_check._level_pool', lambda _level: list(pool))
    assert build_word_check(check_words['thunder'], [], _has_public_word_page)
    check_words['sunrise'].russian_word = 'гром'
    assert build_word_check(check_words['thunder'], [], _has_public_word_page) == []


def test_guest_sees_word_check_before_contrasts(client, db_session, check_words: dict) -> None:
    db_session.add(WordContrast(
        word_a_id=check_words['shadow'].id, word_b_id=check_words['shade'].id, note_ru='Оттенки значения.',
    ))
    db_session.flush()
    response = client.get('/dictionary/shadow?ref=quiz9')
    assert response.status_code == 200
    assert response.data.index(b'id="word-check-title"') < response.data.index(b'pubw-related-row--difference')
    page = BeautifulSoup(response.data, 'html.parser')
    section = page.select_one('.pubw-check')
    legends = section.select('fieldset legend')
    assert len(legends) == 3
    assert 'Как по-английски «тень»?' in legends[0].get_text(' ', strip=True)
    assert all(legend.select_one('[lang="en"]') for legend in legends[1:])
    assert section.select_one('fieldset [data-correct] + [lang="en"]').get_text() == 'shadow'

    assert all(len(field.select('input[type="radio"]')) == 4 for field in section.select('fieldset'))
    assert len(section.select('noscript li')) == 3
    assert section.select_one('[data-word-check-feedback]')['aria-live'] == 'polite'
    script = page.select_one('script[src*="/words/word-check.js"]')
    nonce = script.get('nonce')
    assert nonce and f"'nonce-{nonce}'" in response.headers['Content-Security-Policy']
    link = section.select_one('a[data-word-check-register]')
    assert 'nofollow' in link['rel']
    destination = urlsplit(link['href'])
    assert destination.path == '/register'
    assert parse_qs(destination.query) == {'next': ['/dictionary/shadow'], 'ref': ['quiz9']}


def test_authenticated_user_does_not_get_word_check(authenticated_client, check_words: dict) -> None:
    response = authenticated_client.get('/dictionary/shadow')
    assert response.status_code == 200
    assert b'id="word-check-title"' not in response.data
    assert b'js/words/word-check.js' not in response.data
