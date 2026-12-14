"""Legacy book lessons keep their Russian dictionary behavior for all locales."""
import pytest

from app.curriculum.book_courses import BookCourse, BookCourseEnrollment, BookCourseModule
from app.curriculum.daily_lessons import DailyLesson, SliceVocabulary
from app.curriculum.models import ExplanationLocale
from app.curriculum.services.book_srs_integration import BookSRSIntegration
from app.study.models import UserWord
from app.words.models import CollectionWords, WordTranslation, word_book_link


@pytest.fixture
def french_book_lesson(db_session, test_chapter, test_user):
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    course = BookCourse(book_id=test_chapter.book_id, title='Book course', level='A1')
    db_session.add(course)
    db_session.flush()
    test_user.explanation_locale = 'fr-FR'
    module = BookCourseModule(course=course, module_number=1, title='Chapter')
    lesson = DailyLesson(module=module, slice_number=1, day_number=1, chapter=test_chapter, lesson_type='vocabulary')
    enrollment = BookCourseEnrollment(user_id=test_user.id, course_id=course.id)
    db_session.add_all([lesson, enrollment])
    db_session.flush()
    return lesson, enrollment


def test_book_lesson_keeps_original_slice_quota_for_french_learner(db_session, test_user, french_book_lesson):
    lesson, enrollment = french_book_lesson
    slice_words = [CollectionWords(english_word=f'slice-word-{index}', russian_word='слово') for index in range(8)]
    book_words = [CollectionWords(english_word=f'book-word-{index}', russian_word='слово') for index in range(7)]
    db_session.add_all(slice_words + book_words)
    db_session.flush()
    db_session.add_all([
        SliceVocabulary(daily_lesson_id=lesson.id, word_id=word.id, frequency_in_slice=20 - index)
        for index, word in enumerate(slice_words)
    ])
    db_session.execute(word_book_link.insert(), [
        {'book_id': lesson.chapter.book_id, 'word_id': word.id, 'frequency': 20 - index}
        for index, word in enumerate(book_words + slice_words)
    ])
    translated = [slice_words[-1], *book_words[1:]]
    db_session.add_all([
        WordTranslation(word_id=word.id, locale='fr-FR', translation=f'gloss-{word.id}', status='published')
        for word in translated
    ])
    db_session.flush()

    result = BookSRSIntegration().create_srs_session_for_lesson(test_user.id, lesson, enrollment)
    assert result['total_cards'] == 14
    assert {card['word_id'] for card in result['deck']} == {word.id for word in slice_words[:7]}
    assert [card['word_id'] for card in result['deck'][:2]] == [slice_words[0].id] * 2
    assert {row.word_id for row in UserWord.query.filter_by(user_id=test_user.id)} == {word.id for word in slice_words[:7]}


@pytest.mark.parametrize('russian_gloss', [None, 'пекарня'])
def test_book_lesson_uses_russian_dictionary_in_both_directions(
    db_session, test_user, french_book_lesson, russian_gloss,
):
    lesson, enrollment = french_book_lesson
    word = CollectionWords(english_word='bakery', russian_word=russian_gloss, sentences='The bakery opens early.|Пекарня открывается рано.')
    db_session.add(word)
    db_session.flush()
    db_session.add_all([
        SliceVocabulary(daily_lesson_id=lesson.id, word_id=word.id, frequency_in_slice=7),
        WordTranslation(word_id=word.id, locale='fr-FR', translation='boulangerie', status='published',
                        example_translation='La boulangerie ouvre tôt.'),
    ])
    db_session.flush()
    cards = BookSRSIntegration().create_srs_session_for_lesson(test_user.id, lesson, enrollment)['deck']
    assert {card['direction']: (card['front'], card['back']) for card in cards} == {
        'eng-rus': ('bakery', russian_gloss), 'rus-eng': (russian_gloss, 'bakery'),
    }
    assert {card['translation'] for card in cards} == {russian_gloss}
    assert {card['examples'] for card in cards} == {'The bakery opens early.|Пекарня открывается рано.'}
