"""
Tests for URL helpers
Тесты вспомогательных функций для URL
"""
import pytest
from app.curriculum.url_helpers import get_beautiful_lesson_url


class TestUrlHelpers:
    """Тесты вспомогательных функций URL"""

    def test_get_beautiful_lesson_url(self, app, db_session, test_lesson_vocabulary):
        """Тест генерации красивого URL для урока"""
        with app.app_context():
            url = get_beautiful_lesson_url(test_lesson_vocabulary)
            assert url == f'/learn/{test_lesson_vocabulary.id}/'
            assert url.startswith('/learn/')
            assert url.endswith('/')

    def test_get_beautiful_lesson_url_with_different_id(self, app, db_session, test_module):
        """Тест генерации URL для урока с другим ID"""
        with app.app_context():
            from app.curriculum.models import Lessons

            # Create lesson with specific ID
            lesson = Lessons(
                module_id=test_module.id,
                number=999,
                type='vocabulary',
                title='Test Lesson',
                content={'words': []},
                order=1
            )
            db_session.add(lesson)
            db_session.commit()

            url = get_beautiful_lesson_url(lesson)
            assert url == f'/learn/{lesson.id}/'
            assert str(lesson.id) in url


def test_site_url_for_uses_configured_origin_outside_requests(app, monkeypatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import parse_qs, urlsplit

    from flask import has_request_context

    from app.utils.url_helpers import site_url_for

    monkeypatch.setitem(app.config, 'SITE_URL', 'https://messages.example.test:8443/')
    monkeypatch.setitem(app.config, 'SERVER_NAME', 'internal.test')

    def check_scheduler_context() -> None:
        with app.app_context():
            assert not has_request_context()
            link = urlsplit(site_url_for('auth.register', ref='letter&number'))
            assert (link.scheme, link.netloc, link.path) == ('https', 'messages.example.test:8443', '/register')
            assert parse_qs(link.query) == {'ref': ['letter&number']}
            assert not has_request_context()

    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(check_scheduler_context).result()

    with app.test_request_context(base_url='http://untrusted.example.test'):
        assert site_url_for('learn.learn_index') == 'https://messages.example.test:8443/learn/'
    monkeypatch.setitem(app.config, 'SITE_URL', '')
    assert site_url_for('learn.learn_index') is None


def test_site_url_from_path_validates_route_and_keeps_plan_context(app, monkeypatch) -> None:
    from urllib.parse import parse_qs, urlsplit

    from app.utils.url_helpers import site_url_from_path

    monkeypatch.setitem(app.config, 'SITE_URL', 'https://messages.example.test')
    link = urlsplit(site_url_from_path('/learn/42/?from=daily_plan&daily_item_id=course%3A1&key=a&key=b#task'))
    assert (link.netloc, link.path, link.fragment) == ('messages.example.test', '/learn/42/', 'task')
    assert parse_qs(link.query) == {'from': ['daily_plan'], 'daily_item_id': ['course:1'], 'key': ['a', 'b']}
    assert site_url_from_path('/study') == 'https://messages.example.test/study/'
    assert site_url_from_path('//foreign.example.test/learn/') is None
    assert site_url_from_path('/missing-route') is None
