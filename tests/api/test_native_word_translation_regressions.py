"""Language-sensitive native word enrollment and review against PostgreSQL."""
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.curriculum.models import ExplanationLocale
from app.study.models import NativeSRSState, UserCardDirection, UserWord
from app.utils.jwt_auth import create_tokens_for_user
from app.words.models import CollectionWords, WordTranslation


def _headers(user):
    return {'Authorization': f"Bearer {create_tokens_for_user(user)['access_token']}"}


def test_native_dictionary_enrollment_keeps_legacy_russian_requirement(authenticated_client, test_user, db_session):
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    published = CollectionWords(english_word='bookshop')
    legacy = CollectionWords(english_word='fishmonger', russian_word='рыбник')
    db_session.add_all([published, legacy])
    db_session.flush()
    db_session.add_all([
        WordTranslation(word_id=published.id, locale='fr-FR', status='published', translation='librairie'),
    ])
    db_session.commit()
    headers = _headers(test_user)
    path = '/api/native/vocabulary/{}/study'
    assert authenticated_client.post(path.format(published.id), json={}, headers=headers).status_code == 422

    test_user.explanation_locale = 'fr-FR'
    db_session.commit()
    assert authenticated_client.post(path.format(published.id), json={}, headers=headers).status_code == 422
    response = authenticated_client.post(path.format(legacy.id), json={}, headers=headers)
    assert response.status_code == 200, response.json
    assert response.json['in_study'] is True
    enrolled = UserWord.query.filter_by(user_id=test_user.id, word_id=legacy.id).one()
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


@pytest.mark.parametrize('already_enrolled', [False, True], ids=['new', 'due'])
@pytest.mark.parametrize('locale', ['ru', 'fr-FR'])
def test_native_srs_renders_examples_in_the_word_locale(
    authenticated_client, test_user, db_session, monkeypatch, already_enrolled: bool, locale: str,
) -> None:
    from app.api import native_srs

    monkeypatch.setattr(native_srs, '_guard', lambda: None)
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    word = CollectionWords(english_word='bookshop', russian_word='книжный магазин',
                           sentences='[{"en": "The bookshop is open.", "ru": "Книжный магазин открыт."}]')
    db_session.add(word)
    db_session.flush()
    test_user.explanation_locale = locale
    db_session.add(WordTranslation(word_id=word.id, locale='fr-FR', status='published',
                                   translation='librairie', example_translation='La librairie est ouverte.'))
    if already_enrolled:
        owned = UserWord.get_or_create(test_user.id, word.id)
        now = datetime.now(UTC).replace(tzinfo=None)
        db_session.add(UserCardDirection(user_word_id=owned.id, direction='eng-rus', state='review',
                                        next_review=now - timedelta(days=1), first_reviewed=now - timedelta(days=2)))
    db_session.commit()

    response = authenticated_client.post('/api/native/srs/session', headers=_headers(test_user),
                                         json={'request_id': str(uuid4())})
    assert response.status_code == 200, response.json
    card = response.json['card']
    assert card['word_id'] == word.id
    expected = 'La librairie est ouverte.' if locale == 'fr-FR' else 'Книжный магазин открыт.'
    assert card['examples'] == f'The bookshop is open.\n{expected}'
