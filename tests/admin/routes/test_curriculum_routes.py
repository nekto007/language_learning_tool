"""
Comprehensive tests for app/admin/routes/curriculum_routes.py
Tests for curriculum management routes (261 lines)
Target: Increase coverage to help reach 55% overall project coverage
"""
import pytest
import json
from unittest.mock import patch, MagicMock, mock_open
from io import BytesIO


class TestCurriculumIndex:
    """Tests for curriculum() route"""

    @patch('app.admin.routes.curriculum_routes.render_template')
    @patch('app.admin.routes.curriculum_routes.CEFRLevel')
    @patch('app.admin.routes.curriculum_routes.Lessons')
    @patch('app.admin.routes.curriculum_routes.db.session')
    @pytest.mark.smoke
    def test_curriculum_index_success(self, mock_session, mock_lessons, mock_level, mock_render, admin_client, mock_admin_user):
        """Test successful curriculum index page"""
        # Setup mocks
        mock_level.query.order_by.return_value.all.return_value = []
        mock_lessons.query.order_by.return_value.limit.return_value.all.return_value = []
        mock_session.query.return_value.scalar.return_value = 5

        # Mock render_template to avoid cache serialization
        mock_render.return_value = '<html>curriculum index</html>'

        # Execute
        response = admin_client.get('/admin/curriculum')

        # Assert
        assert response.status_code == 200
        mock_level.query.order_by.assert_called_once()
        mock_lessons.query.order_by.assert_called_once()
        mock_render.assert_called_once()

    @patch('app.admin.routes.curriculum_routes.CEFRLevel')
    def test_curriculum_index_error(self, mock_level, admin_client, mock_admin_user):
        """Test curriculum index with database error"""
        mock_level.query.order_by.side_effect = Exception("Database error")

        # The route doesn't have error handling, so exception propagates
        with pytest.raises(Exception, match="Database error"):
            admin_client.get('/admin/curriculum')

    def test_curriculum_index_requires_admin(self, client):
        """Test that curriculum index requires admin authentication"""
        response = client.get('/admin/curriculum')
        assert response.status_code == 302


@pytest.fixture
def catalog(db_session):
    from app.curriculum.models import CEFRLevel, Lessons, Module

    level = CEFRLevel(code='ZX', name='Synthetic catalogue level', order=120)
    empty = CEFRLevel(code='ZY', name='Empty catalogue level', order=121)
    db_session.add_all([level, empty])
    db_session.flush()
    first = Module(level_id=level.id, number=1, title='Synthetic catalogue module')
    second = Module(level_id=level.id, number=2, title='Synthetic empty module')
    db_session.add_all([first, second])
    db_session.flush()
    lessons = [Lessons(module_id=first.id, number=n, order=n, title=f'Fixture %{n:02}',
                       type='text', content={}) for n in range(1, 53)]
    db_session.add_all(lessons)
    db_session.flush()
    return level, empty, first, second, lessons


@pytest.mark.parametrize('route', ['levels', 'modules', 'lessons'])
def test_curriculum_lists_require_admin(client, route):
    assert client.get(f'/admin/curriculum/{route}').status_code == 302


def test_both_list_endpoints_keep_bookmarks(app, admin_user, catalog):
    from flask import url_for
    from flask_login import login_user

    level, _empty, module, _second, lessons = catalog
    for blueprint in ('admin', 'admin_curriculum'):
        for name in ('level_list', 'module_list', 'lesson_list'):
            with app.test_request_context(
                f'/admin/curriculum/lessons?level_id={level.id}&module_id={module.id}&search=%23{lessons[-1].id}'
            ):
                login_user(admin_user)
                endpoint = f'{blueprint}.{name}'
                assert url_for(endpoint) == f'/admin/curriculum/{name.split("_")[0]}s'
                body = app.view_functions[endpoint]()
                assert ('Fixture %52' if name == 'lesson_list' else 'Synthetic') in body


def test_level_and_module_lists_aggregate_counts(admin_client, catalog):
    from bs4 import BeautifulSoup

    level, empty, first, second, _lessons = catalog
    levels = BeautifulSoup(admin_client.get('/admin/curriculum/levels').data, 'html.parser')
    for record, counts in ((level, ['2', '52']), (empty, ['0', '0'])):
        row = levels.find('strong', string=record.name).find_parent('tr')
        assert [cell.get_text(strip=True) for cell in row.find_all('td')[3:5]] == counts
    modules = BeautifulSoup(admin_client.get('/admin/curriculum/modules',
                                             query_string={'level_id': level.id}).data, 'html.parser')
    for record, count in ((first, '52'), (second, '0')):
        row = modules.find('strong', string=record.title).find_parent('tr')
        assert row.find_all('td')[4].get_text(strip=True) == count


def test_lesson_search_paginates_and_return_preserves_page(admin_client, catalog):
    from urllib.parse import parse_qs, urlsplit

    from bs4 import BeautifulSoup

    level, _empty, first, second, lessons = catalog
    params = dict(level_id=level.id, module_id=first.id, search='Fixture %')
    path = '/admin/curriculum/lessons'
    first_page = BeautifulSoup(admin_client.get(path, query_string=params).data, 'html.parser')
    assert len(first_page.select('tbody tr')) == 50
    assert '52' in first_page.select_one('[data-catalog-total]').get_text()
    second_page = BeautifulSoup(admin_client.get(first_page.select_one('a[rel="next"]')['href']).data, 'html.parser')
    assert len(second_page.select('tbody tr')) == 2
    assert 'Типы уроков на этой странице' in second_page.get_text()
    edit_href = second_page.select_one('a[title="Edit"]')['href']
    editor = BeautifulSoup(admin_client.get(edit_href).data, 'html.parser')
    expected_query = {key: [str(value)] for key, value in {**params, 'page': 2}.items()}
    assert parse_qs(urlsplit(editor.select_one('#lesson-editor-back')['href']).query) == expected_query
    response = admin_client.post(edit_href, data={
        'title': 'Fixture %51 updated', 'module_id': first.id, 'number': 51,
    })
    assert response.status_code == 302
    assert parse_qs(urlsplit(response.location).query) == expected_query
    hit = admin_client.get(path, query_string={**params, 'search': f'#{lessons[-1].id}'})
    assert 'Fixture %52' in hit.text
    miss = admin_client.get(path, query_string={**params, 'module_id': second.id, 'search': f'#{lessons[-1].id}'})
    assert 'Fixture %52' not in miss.text
    none = admin_client.get(path, query_string={**params, 'search': 'Fixture _'})
    assert 'Найдено уроков: 0' in none.text


class TestUserProgress:
    """Tests for user_progress() route"""

    @patch('app.admin.routes.curriculum_routes.render_template')
    @patch('app.admin.routes.curriculum_routes.User')
    @patch('app.admin.routes.curriculum_routes.CEFRLevel')
    @patch('app.admin.routes.curriculum_routes.db.session')
    def test_user_progress_all(self, mock_session, mock_level, mock_user, mock_render, admin_client, mock_admin_user):
        """Test user progress without filters"""
        # Setup complex query mock
        mock_query = MagicMock()
        mock_session.query.return_value = mock_query
        mock_query.join.return_value = mock_query
        mock_query.order_by.return_value.all.return_value = []

        # Status counts
        mock_session.query.return_value.group_by.return_value.all.return_value = [
            ('completed', 10),
            ('in_progress', 5)
        ]

        mock_user.query.order_by.return_value.all.return_value = []
        mock_level.query.order_by.return_value.all.return_value = []

        # Mock render_template to avoid cache serialization
        mock_render.return_value = '<html>user progress</html>'

        # Execute
        response = admin_client.get('/admin/curriculum/progress')

        # Assert
        assert response.status_code == 200
        mock_render.assert_called_once()

    @patch('app.admin.routes.curriculum_routes.render_template')
    @patch('app.admin.routes.curriculum_routes.Module')
    @patch('app.admin.routes.curriculum_routes.User')
    @patch('app.admin.routes.curriculum_routes.CEFRLevel')
    @patch('app.admin.routes.curriculum_routes.db.session')
    def test_user_progress_with_user_filter(self, mock_session, mock_level, mock_user, mock_module, mock_render, admin_client, mock_admin_user):
        """Test user progress with user filter"""
        # Setup complex query mock
        mock_query = MagicMock()
        mock_session.query.return_value = mock_query
        mock_query.join.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.order_by.return_value.all.return_value = []

        # Status counts
        mock_session.query.return_value.group_by.return_value.all.return_value = []

        mock_user.query.order_by.return_value.all.return_value = []
        mock_level.query.order_by.return_value.all.return_value = []

        # Mock render_template to avoid cache serialization
        mock_render.return_value = '<html>user progress filtered</html>'

        # Execute
        response = admin_client.get('/admin/curriculum/progress?user_id=1')

        # Assert
        assert response.status_code == 200
        mock_render.assert_called_once()

    @patch('app.admin.routes.curriculum_routes.render_template')
    @patch('app.admin.routes.curriculum_routes.Module')
    @patch('app.admin.routes.curriculum_routes.User')
    @patch('app.admin.routes.curriculum_routes.CEFRLevel')
    @patch('app.admin.routes.curriculum_routes.db.session')
    def test_user_progress_with_level_filter(self, mock_session, mock_level, mock_user, mock_module, mock_render, admin_client, mock_admin_user):
        """Test user progress with level filter"""
        # Setup complex query mock
        mock_query = MagicMock()
        mock_session.query.return_value = mock_query
        mock_query.join.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.order_by.return_value.all.return_value = []

        # Status counts
        mock_session.query.return_value.group_by.return_value.all.return_value = []

        mock_user.query.order_by.return_value.all.return_value = []
        mock_level.query.order_by.return_value.all.return_value = []
        mock_module.query.filter_by.return_value.order_by.return_value.all.return_value = []

        # Mock render_template to avoid cache serialization
        mock_render.return_value = '<html>user progress level</html>'

        # Execute
        response = admin_client.get('/admin/curriculum/progress?level_id=2')

        # Assert
        assert response.status_code == 200
        mock_render.assert_called_once()

    def test_user_progress_requires_admin(self, client):
        """Test that user progress requires admin authentication"""
        response = client.get('/admin/curriculum/progress')
        assert response.status_code == 302


class TestImportCurriculum:
    """Tests for import_curriculum() route"""

    def test_import_get(self, admin_client, mock_admin_user):
        """Test GET import curriculum page"""
        response = admin_client.get('/admin/curriculum/import')

        assert response.status_code == 200

    @patch('app.admin.routes.curriculum_routes.CurriculumImportService.import_curriculum_data')
    @patch('app.admin.routes.curriculum_routes.Module')
    def test_import_post_with_json_text(self, mock_module, mock_import, admin_client, mock_admin_user):
        """Test POST import with JSON text"""
        # Setup mock
        mock_import.return_value = {
            'lesson_id': 123,
            'module_id': 5
        }

        mock_module_obj = MagicMock()
        mock_module_obj.id = 5
        mock_module.query.get.return_value = mock_module_obj

        # Prepare JSON data
        json_text = json.dumps({
            'module': {
                'title': 'Test Module',
                'lessons': []
            }
        })

        # Execute
        response = admin_client.post(
            '/admin/curriculum/import',
            data={'json_text': json_text},
            follow_redirects=False
        )

        # Assert
        assert response.status_code == 302
        mock_import.assert_called_once()

    @patch('app.utils.file_security.validate_text_file_upload')
    @patch('app.admin.routes.curriculum_routes.CurriculumImportService.import_curriculum_data')
    @patch('app.admin.routes.curriculum_routes.Module')
    def test_import_post_with_file(self, mock_module, mock_import, mock_validate, admin_client, mock_admin_user):
        """Test POST import with JSON file"""
        # Setup validation
        mock_validate.return_value = (True, None)

        # Setup import
        mock_import.return_value = {
            'lesson_id': 456,
            'module_id': 3
        }

        mock_module.query.get.return_value = None

        # Prepare file
        json_data = json.dumps({
            'module': {
                'title': 'Test Module',
                'lessons': []
            }
        })
        file_data = BytesIO(json_data.encode('utf-8'))

        # Execute
        response = admin_client.post(
            '/admin/curriculum/import',
            data={
                'json_file': (file_data, 'test.json')
            },
            content_type='multipart/form-data',
            follow_redirects=False
        )

        # Assert
        assert response.status_code == 302
        mock_validate.assert_called_once()
        mock_import.assert_called_once()

    def test_import_post_invalid_json_text(self, admin_client, mock_admin_user):
        """Test POST import with invalid JSON text"""
        response = admin_client.post(
            '/admin/curriculum/import',
            data={'json_text': 'invalid json{'},
            follow_redirects=False
        )

        assert response.status_code == 302
        assert response.location.endswith('/admin/curriculum/import')

    @patch('app.utils.file_security.validate_text_file_upload')
    def test_import_post_invalid_file(self, mock_validate, admin_client, mock_admin_user):
        """Test POST import with invalid file"""
        # Setup validation failure
        mock_validate.return_value = (False, 'File too large')

        # Prepare file
        file_data = BytesIO(b'some data')

        # Execute
        response = admin_client.post(
            '/admin/curriculum/import',
            data={
                'json_file': (file_data, 'test.json')
            },
            content_type='multipart/form-data',
            follow_redirects=False
        )

        # Assert
        assert response.status_code == 302
        mock_validate.assert_called_once()

    @patch('app.admin.routes.curriculum_routes.CurriculumImportService.import_curriculum_data')
    def test_import_post_service_error(self, mock_import, admin_client, mock_admin_user):
        """Test POST import with service error"""
        # Setup import to fail
        mock_import.side_effect = Exception("Import failed")

        json_text = json.dumps({'module': {}})

        # Execute
        response = admin_client.post(
            '/admin/curriculum/import',
            data={'json_text': json_text},
            follow_redirects=False
        )

        # Assert
        assert response.status_code == 302
        assert response.location.endswith('/admin/curriculum/import')

    def test_import_requires_admin(self, client):
        """Test that import requires admin authentication"""
        response = client.get('/admin/curriculum/import')
        assert response.status_code == 302

        response = client.post('/admin/curriculum/import')
        assert response.status_code == 302

class TestLessonContentValidation:
    """Tests for JSON schema validation in lesson content edit handlers."""

    def test_edit_grammar_lesson_rejects_empty_content(
        self, admin_client, mock_admin_user, db_session, test_module
    ):
        """Saving an empty grammar lesson should be rejected by schema validation."""
        from app.curriculum.models import Lessons

        lesson = Lessons(
            module_id=test_module.id,
            number=10,
            title='Grammar Empty',
            type='grammar',
            order=0,
            content={'rule': 'initial rule', 'examples': [], 'exercises': []},
        )
        db_session.add(lesson)
        db_session.commit()

        response = admin_client.post(
            f'/admin/curriculum/lessons/{lesson.id}/edit_grammar',
            data={'rule': '', 'exercise_count': '0'},
            follow_redirects=False,
        )

        # Should re-render the form (200), not redirect.
        assert response.status_code == 200
        db_session.refresh(lesson)
        # Content unchanged.
        assert lesson.content == {'rule': 'initial rule', 'examples': [], 'exercises': []}

    def test_edit_grammar_lesson_accepts_valid_content(
        self, admin_client, mock_admin_user, db_session, test_module
    ):
        from app.curriculum.models import Lessons

        lesson = Lessons(
            module_id=test_module.id,
            number=11,
            title='Grammar OK',
            type='grammar',
            order=0,
            content={'rule': 'initial', 'examples': [], 'exercises': []},
        )
        db_session.add(lesson)
        db_session.commit()

        response = admin_client.post(
            f'/admin/curriculum/lessons/{lesson.id}/edit_grammar',
            data={
                'rule': 'Updated rule',
                'examples[]': ['ex1', 'ex2'],
                'exercise_count': '0',
            },
            follow_redirects=False,
        )

        assert response.status_code == 302
        db_session.refresh(lesson)
        assert lesson.content['rule'] == 'Updated rule'
        assert lesson.content['examples'] == ['ex1', 'ex2']

    def test_edit_quiz_lesson_rejects_no_questions(
        self, admin_client, mock_admin_user, db_session, test_module
    ):
        from app.curriculum.models import Lessons

        lesson = Lessons(
            module_id=test_module.id,
            number=12,
            title='Quiz Test',
            type='quiz',
            order=0,
            content={'questions': [{'type': 'multiple_choice', 'question': 'Q?', 'options': ['a', 'b']}], 'passing_score': 60},
        )
        db_session.add(lesson)
        db_session.commit()

        response = admin_client.post(
            f'/admin/curriculum/lessons/{lesson.id}/edit_quiz',
            data={'passing_score': '70', 'question_count': '0'},
            follow_redirects=False,
        )

        # No questions → schema validation should fail and re-render form (200).
        assert response.status_code == 200
        db_session.refresh(lesson)
        # Content unchanged.
        assert lesson.content['passing_score'] == 60

    def test_edit_matching_lesson_rejects_no_pairs(
        self, admin_client, mock_admin_user, db_session, test_module
    ):
        from app.curriculum.models import Lessons

        lesson = Lessons(
            module_id=test_module.id,
            number=13,
            title='Match Test',
            type='matching',
            order=0,
            content={'pairs': [{'left': 'a', 'right': 'b'}], 'time_limit': 0},
        )
        db_session.add(lesson)
        db_session.commit()

        response = admin_client.post(
            f'/admin/curriculum/lessons/{lesson.id}/edit_matching',
            data={'time_limit': '10', 'pairs_count': '0'},
            follow_redirects=False,
        )

        assert response.status_code == 200
        db_session.refresh(lesson)
        assert lesson.content['pairs'] == [{'left': 'a', 'right': 'b'}]

    def test_edit_text_lesson_rejects_empty_text(
        self, admin_client, mock_admin_user, db_session, test_module
    ):
        from app.curriculum.models import Lessons

        lesson = Lessons(
            module_id=test_module.id,
            number=14,
            title='Text Test',
            type='text',
            order=0,
            content={'text': 'initial text', 'metadata': {}},
        )
        db_session.add(lesson)
        db_session.commit()

        response = admin_client.post(
            f'/admin/curriculum/lessons/{lesson.id}/edit_text',
            data={
                'text': '',
                'starting_paragraph': '0',
                'ending_paragraph': '0',
                'meta_title': '',
                'meta_source': '',
                'meta_type': 'article',
                'meta_level': '',
            },
            follow_redirects=False,
        )

        assert response.status_code == 200
        db_session.refresh(lesson)
        assert lesson.content['text'] == 'initial text'


class TestModuleAndLessonUniqueConstraints:
    """Verify (level_id, number) and (module_id, number) unique constraints."""

    def test_duplicate_module_number_blocked_at_db(self, db_session, test_module):
        """Inserting a second Module with same (level_id, number) raises IntegrityError."""
        from sqlalchemy.exc import IntegrityError
        from app.curriculum.models import Module

        dup = Module(
            level_id=test_module.level_id,
            number=test_module.number,
            title='Duplicate',
            description='',
        )
        db_session.add(dup)
        with pytest.raises(IntegrityError):
            db_session.commit()
        db_session.rollback()

    def test_duplicate_lesson_number_blocked_at_db(self, db_session, test_lesson_vocabulary, test_module):
        """Inserting a second Lessons with same (module_id, number) raises IntegrityError."""
        from sqlalchemy.exc import IntegrityError
        from app.curriculum.models import Lessons

        dup = Lessons(
            module_id=test_module.id,
            number=test_lesson_vocabulary.number,
            title='Duplicate Lesson',
            type='vocabulary',
            order=0,
            content={'vocabulary': [{'word': 'x', 'translation': 'y'}]},
        )
        db_session.add(dup)
        with pytest.raises(IntegrityError):
            db_session.commit()
        db_session.rollback()


class TestCurriculumImportValidation:
    """Verify CurriculumImportService rejects malformed lesson content."""

    def test_import_rejects_invalid_grammar_content(self, app, db_session, admin_user):
        from app.admin.services.curriculum_import_service import CurriculumImportService
        from flask_login import login_user

        bad_payload = {
            'level': 'A1',
            'module': 99,
            'title': 'Bad Module',
            'lessons': [
                {
                    'lesson_number': 1,
                    'lesson_type': 'grammar',
                    'title': 'Bad Grammar',
                    # content with no rule/text/description → fails schema
                    'content': {'exercises': []},
                }
            ],
        }

        with app.test_request_context():
            login_user(admin_user)
            with pytest.raises(ValueError, match='content failed validation'):
                CurriculumImportService.import_curriculum_data(bad_payload)


def test_legacy_catalog_bookmark_keeps_description_filter_and_return(admin_client, catalog):
    from urllib.parse import parse_qs, urlsplit

    from bs4 import BeautifulSoup
    from app.utils.db import db

    level, _empty, module, _second, lessons = catalog
    lessons[-1].description = 'A synthetic description marker'
    db.session.flush()
    path = '/curriculum/admin/lessons'
    params = {'level_id': level.id, 'module_id': module.id, 'search': 'description marker'}
    response = admin_client.get(path, query_string=params)
    assert response.status_code == 200 and 'Найдено уроков: 1' in response.text
    rows = BeautifulSoup(response.data, 'html.parser').select('tbody tr')
    assert len(rows) == 1 and 'Fixture %52' in rows[0].get_text()
    edited = BeautifulSoup(admin_client.get(rows[0].select_one('a[title="Edit"]')['href']).data, 'html.parser')
    back = urlsplit(edited.select_one('#lesson-editor-back')['href'])
    assert back.path == path
    assert parse_qs(back.query) == {key: [str(value)] for key, value in {**params, 'page': 1}.items()}
