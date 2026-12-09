"""Exercise the Telegram links with a synthetic learner and the real URL map."""
import re
from datetime import date
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from flask import g
from werkzeug.exceptions import HTTPException

from app.books.models import Book, Chapter
from app.curriculum.book_courses import BookCourse, BookCourseEnrollment, BookCourseModule, BookModuleProgress
from app.curriculum.daily_lessons import DailyLesson
from app.grammar_lab.models import GrammarTopic
from app.study.models import QuizDeck
from app.telegram import bot, notifications, queries
from app.telegram.models import TelegramUser

SITE = 'https://telegram-qa.example.test'


@pytest.fixture
def learner_links(app, db_session, test_user, test_lesson_vocabulary, monkeypatch) -> dict[str, Any]:
    monkeypatch.setitem(app.config, 'SITE_URL', SITE)
    test_user.onboarding_level = test_lesson_vocabulary.module.level.code
    book = Book(slug='telegram-qa-book', title='A short story', author='QA Author', level='A1', chapters_cnt=1,
                is_published=True, rights_status='public_domain')
    chapter = Chapter(book=book, chap_num=1, title='Reading', words=10, text_raw='A short story for a learner.')
    course = BookCourse(book=book, slug='telegram-qa-course', title='Reading course', level='A1', total_modules=1)
    module = BookCourseModule(course=course, module_number=1, order_index=1, title='Reading')
    enrolled = BookCourseEnrollment(user=test_user, course=course, status='active', current_module=module)
    progress = BookModuleProgress(enrollment=enrolled, module=module, status='in_progress')
    reading = DailyLesson(module=module, chapter=chapter, day_number=987, slice_number=1,
                          lesson_type='reading', slice_text=chapter.text_raw)
    topic = GrammarTopic(slug='telegram-qa-grammar', title='Present Simple', title_ru='Простое настоящее', level='A1')
    deck = QuizDeck(user=test_user, title='Telegram QA words')
    account = TelegramUser(user=test_user, telegram_id=7700001234, timezone='UTC')
    db_session.add_all([book, chapter, course, module, enrolled, progress, reading, topic, deck, account])
    db_session.flush()
    # The database ID must never be passed as the module's day number.
    assert reading.id != reading.day_number
    test_user.default_study_deck_id = deck.id
    db_session.commit()
    return {
        'user': test_user, 'telegram_id': account.telegram_id, 'deck_id': deck.id,
        'next_lesson': {'lesson_id': test_lesson_vocabulary.id, 'title': 'First lesson', 'module_number': 1},
        'grammar_topic': {'topic_id': topic.id, 'title': topic.title},
        'book_course_lesson': {'course_id': course.id, 'module_id': module.id, 'lesson_id': reading.id,
                               'day_number': reading.day_number, 'course_title': course.title, 'lesson_type': 'reading'},
        'book_to_read': {'id': book.id, 'title': book.title},
        'words_due': 2, 'words_new': 2,
    }


@pytest.mark.parametrize('scenario', [
    'stats', 'invite', 'plan', 'plan-book', 'plan-unified',
    'morning', 'morning-book', 'morning-practice', 'morning-onboarding', 'morning-suggested',
    'morning-linear', 'morning-linear-continuation', 'morning-mission', 'evening', 'weekly',
    'nudge', 'nudge-grammar', 'nudge-lesson', 'streak', 'streak-words', 'streak-grammar',
    'streak-lesson', 'repair', 'word-of-day',
])
def test_telegram_links_open_for_learner(app, client, learner_links, monkeypatch, scenario: str) -> None:
    data = learner_links
    cards = queries.get_cards_url(data['user'].id, SITE)
    book_slot = data['book_course_lesson']
    lesson_path = "/learn/{}/".format(data['next_lesson']['lesson_id'])
    other = {**data, 'book_course_lesson': None}
    plan_url = lesson_path + '?from=daily_plan&daily_item_id=course%3A1'
    expected = None
    if scenario == 'stats':
        expected = SITE + '/learn/'
    elif scenario in {'plan', 'morning', 'morning-practice', 'nudge'}:
        expected = SITE + (
            '/curriculum/book-courses/{course_id}/modules/{module_id}/lessons/{day_number}'.format(**book_slot)
        )

    if scenario in ('stats','invite','plan','plan-book','plan-unified'):
        def capture(_chat_id: int, text: str, **kwargs: Any) -> None:
            messages.append((text, kwargs.get('reply_markup')))

        messages = []
        monkeypatch.setattr(bot, '_send_message', capture)
        monkeypatch.setattr(queries, 'get_quick_stats', lambda *args, **kwargs: {})
        monkeypatch.setattr(queries, 'get_daily_summary', lambda *args, **kwargs: {})
        monkeypatch.setattr(queries, 'get_current_streak', lambda *args, **kwargs: 0)
        plan = other if scenario == 'plan-book' else data
        if scenario == 'plan-unified':
            plan = {'mode':'unified', 'required':[{'title':'Course', 'url':plan_url}]}
            expected = SITE + plan_url
        monkeypatch.setattr(queries, 'get_daily_plan_for_telegram', lambda *args, **kwargs: plan)
        handler = {'stats':bot._handle_stats, 'invite':bot._handle_invite}.get(scenario, bot._handle_plan)
        handler(123, data['telegram_id'])
        result, = messages
    elif scenario.startswith('morning'):
        plan = {
            'morning-book': other,
            'morning-practice': {**data, 'book_course_lesson': {**book_slot, 'lesson_type':'practice'}},
            'morning-onboarding': {'onboarding': {'first_lesson': {'level_code': data['user'].onboarding_level},
                                                  'available_books':[data['book_to_read']], 'no_words':True}},
            'morning-suggested': {**other, 'book_to_read': None, 'suggested_books': [data['book_to_read']]},
            'morning-linear': {'mode':'linear', 'slots':[{'title':'Course', 'url':plan_url}]},
            'morning-linear-continuation': {'mode':'linear', 'continuation':{'next_lessons':[data['next_lesson']]}},
        }.get(scenario, data)
        result = (notifications.format_mission_morning_reminder('QA', 2, {}, SITE)
                  if scenario == 'morning-mission' else notifications.format_morning_reminder('QA', 2, plan, SITE, cards))
        if scenario == 'morning-linear':
            expected = SITE + plan_url
    elif scenario == 'evening':
        result = notifications.format_evening_summary('QA', {}, 2, SITE, tomorrow=data['next_lesson'])
    elif scenario == 'weekly':
        result = notifications.format_weekly_report(
            {'week_start':date(2026, 12, 1), 'week_end':date(2026, 12, 7), 'active_days':2}, SITE), None
    elif scenario.startswith('nudge'):
        kind = scenario.removeprefix('nudge-') if scenario != 'nudge' else 'words'
        result = notifications.format_nudge('QA', SITE, {'type':kind, 'label':'Practice', 'minutes':5},
                                            cards, book_slot if scenario == 'nudge' else None), None
    elif scenario.startswith('streak'):
        quick = ({'type':scenario.removeprefix('streak-'), 'label':'Practice', 'minutes':5}
                 if scenario != 'streak' else None)
        result = notifications.format_streak_alert('QA', 2, SITE, quick, cards), None
    elif scenario == 'repair':
        result = notifications.format_streak_repair_alert('QA', 2, 1, 2, SITE)
    else:
        result = notifications.format_word_of_day({'word':'book', 'translation':'книга'}, SITE)

    text, markup = result
    assert text
    links = set(re.findall(re.escape(SITE) + r'[^\s<>"\']+', text))
    links.update(button['url'] for row in (markup or {}).get('inline_keyboard', []) for button in row if 'url' in button)
    if scenario == 'word-of-day':
        assert not links
        return
    assert links, scenario
    with client.session_transaction() as session:
        session['_user_id'] = data['user'].get_id()
        session['_fresh'] = True
    broken = []
    for link in sorted(links):
        parts = urlsplit(link)
        try:
            app.url_map.bind(parts.netloc, url_scheme=parts.scheme).match(parts.path, method='GET')
        except HTTPException as error:
            broken.append(f'{link}: {error}')
        g.pop('_login_user', None)
        response = client.get(parts.path + ('?' + parts.query if parts.query else ''), follow_redirects=True)
        if response.status_code == 404:
            broken.append(f'{link}: GET 404')
    assert not broken, broken

    if expected:
        wanted = urlsplit(expected)
        assert any(
            urlsplit(link).path == wanted.path and parse_qs(urlsplit(link).query) == parse_qs(wanted.query)
            for link in links
        ), links
