import json
from io import BytesIO
from pathlib import Path

import pytest

from app.admin.audit import AdminAuditLog
from app.admin.services.curriculum_v2_import import import_v2_draft
from app.curriculum.models import CEFRLevel, Lessons, Module
from app.utils.db import db


def authored_module(level='A1', number=1, **overrides):
    return {'module': {
        'level': level,
        'number': number,
        'curriculum_version': 2,
        'publication_status': 'published',
        'title': 'New module',
        'lessons': [{
            'number': 1, 'title': 'New lesson', 'type': 'text', 'content': {'text': 'Welcome.'},
        }],
        **overrides,
    }}


def upload_json(data, filename):
    return BytesIO(json.dumps(data).encode()), filename


def test_import_updates_draft_by_position_and_leaves_v1_untouched(db_session, admin_user):
    level = CEFRLevel(code='A1', name='Beginner', order=0)
    v1 = Module(level=level, number=1, title='Existing module')
    db_session.add(v1)
    db_session.flush()
    payload = authored_module()
    result = import_v2_draft(payload, admin_id=admin_user.id)
    draft = result['module']
    lesson = draft.lessons[0]
    assert result['created'] and result['lessons_created'] == 1
    assert draft.curriculum_version == 2 and not draft.is_published
    assert v1.title == 'Existing module' and v1.is_published

    payload['module']['lessons'][0]['title'] = 'Edited lesson'
    payload['module']['lessons'][0]['content']['external_key'] = 'changed-key'
    result = import_v2_draft(payload, admin_id=admin_user.id)
    assert result['module'].id == draft.id and result['lessons_updated'] == 1
    assert Lessons.query.filter_by(module_id=draft.id).one().id == lesson.id
    assert lesson.title == 'Edited lesson'
    assert Module.query.filter_by(level=level, number=1).count() == 2

    v1.publication_status = 'draft'
    db.session.flush()
    draft.publication_status = 'published'
    db.session.flush()
    with pytest.raises(ValueError, match='уже опубликован'):
        import_v2_draft(payload, admin_id=admin_user.id)
    with pytest.raises(ValueError, match='curriculum_version'):
        import_v2_draft(authored_module(curriculum_version=1), admin_id=admin_user.id)
    assert draft.is_published and v1.title == 'Existing module'


def test_v2_prerequisites_resolve_only_inside_level_and_version(db_session, admin_user):
    v1 = Module(level=CEFRLevel(code='A1', name='Beginner'), number=1, title='Existing')
    db_session.add(v1)
    db_session.flush()
    for entry in ['module_1', {'type': 'module', 'id': v1.id}]:
        with pytest.raises(ValueError, match='уровне и версии v2'):
            import_v2_draft(authored_module(number=2, prerequisites=[entry]), admin_id=admin_user.id)
    v2 = import_v2_draft(authored_module(), admin_id=admin_user.id)['module']
    result = import_v2_draft(authored_module(number=2, prerequisites=['module_1']), admin_id=admin_user.id)
    assert result['module'].prerequisites[0]['id'] == v2.id
    updated = import_v2_draft(authored_module(number=2), admin_id=admin_user.id)
    assert updated['module'].prerequisites == []


def test_admin_batch_import_with_real_a1_and_a0_fixture(admin_client, admin_user):
    real_module = json.loads((Path(__file__).parent / 'fixtures/curriculum_v2/A1.01.json').read_text())
    response = admin_client.post('/admin/curriculum/v2/import', data={'file': [
        upload_json(real_module, 'A1.01.json'),
        upload_json(authored_module(level='A0'), 'A0.01.json'),
        upload_json(authored_module(curriculum_version=1), 'v1.json'),
    ]})
    assert response.status_code == 200
    assert response.text.count('Создан черновик') == 2
    assert 'v1.json' in response.text
    a1 = Module.query.join(CEFRLevel).filter(CEFRLevel.code == 'A1').one()
    assert a1.curriculum_version == 2 and not a1.is_published and len(a1.lessons) == 12
    vocabulary = Lessons.query.filter_by(module_id=a1.id, number=1).one()
    assert vocabulary.collection.words
    assert vocabulary.content['starter'] == real_module['module']['lessons'][0]['content']['starter']
    assert AdminAuditLog.query.filter_by(action='curriculum.v2.import', admin_id=admin_user.id).count() == 2
