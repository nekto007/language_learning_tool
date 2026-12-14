"""Language-sensitive native word enrollment and review against PostgreSQL."""
from uuid import uuid4

from app.curriculum.models import ExplanationLocale
from app.study.models import NativeSRSState, UserWord
from app.utils.jwt_auth import create_tokens_for_user
from app.words.models import CollectionWords, WordTranslation


def _headers(user):
    return {'Authorization': f"Bearer {create_tokens_for_user(user)['access_token']}"}


def test_native_enrollment_accepts_localized_word_with_no_russian_gloss(authenticated_client, test_user, db_session):
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    published = CollectionWords(english_word='bookshop')
    draft = CollectionWords(english_word='fishmonger')
    db_session.add_all([published, draft])
    db_session.flush()
    db_session.add_all([
        WordTranslation(word_id=published.id, locale='fr-FR', status='published', translation='librairie'),
        WordTranslation(word_id=draft.id, locale='fr-FR', status='draft', translation='poissonnier'),
    ])
    db_session.commit()
    headers = _headers(test_user)
    path = '/api/native/vocabulary/{}/study'
    assert authenticated_client.post(path.format(published.id), json={}, headers=headers).status_code == 422

    test_user.explanation_locale = 'fr-FR'
    db_session.commit()
    assert authenticated_client.post(path.format(draft.id), json={}, headers=headers).status_code == 422
    response = authenticated_client.post(path.format(published.id), json={}, headers=headers)
    assert response.status_code == 200, response.json
    assert response.json['in_study'] is True
    enrolled = UserWord.query.filter_by(user_id=test_user.id, word_id=published.id).one()
    assert {direction.direction for direction in enrolled.directions} == {'eng-rus', 'rus-eng'}


def test_native_srs_rejects_stale_grades_and_rebuilds_after_locale_change(
    authenticated_client, test_user, db_session, monkeypatch,
):
    from app.api import native_srs

    monkeypatch.setattr(native_srs, '_guard', lambda: None)
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    word = CollectionWords(english_word='bakery', russian_word='пекарня')
    db_session.add(word)
    db_session.flush()
    db_session.add(WordTranslation(word_id=word.id, locale='fr-FR', status='published', translation='boulangerie'))
    db_session.commit()
    headers = _headers(test_user)
    body = {'request_id': str(uuid4())}
    path = '/api/native/srs/session'

    initial = authenticated_client.post(path, json=body, headers=headers)
    assert initial.status_code == 200 and initial.json['card']['word_id'] == word.id
    test_user.explanation_locale = 'fr-FR'
    db_session.commit()

    rejected = authenticated_client.post('/api/native/srs/grade', headers=headers, json={
        'session_id': initial.json['session_id'], 'step': initial.json['step'], 'rating': 3,
    })
    assert rejected.status_code == 409 and rejected.json['error'] == 'srs_changed'
    assert UserWord.query.filter_by(user_id=test_user.id, word_id=word.id).first() is None

    rebuilt = authenticated_client.post(path, json=body, headers=headers)
    assert rebuilt.status_code == 200
    assert rebuilt.json['session_id'] != initial.json['session_id']
    assert rebuilt.json['card']['translation'] == 'boulangerie'
    assert NativeSRSState.query.filter_by(user_id=test_user.id).one().state['word_locale'] == 'fr-FR'
    assert authenticated_client.post(path, json=body, headers=headers).json == rebuilt.json
