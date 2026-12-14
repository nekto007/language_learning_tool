# ruff: noqa: RUF001
from datetime import UTC, datetime, timedelta

import pytest
from bs4 import BeautifulSoup
from flask_babel import force_locale, gettext

from app.curriculum.models import (
    ExplanationLocale, LessonAttempt, LessonLocalization, LessonProgress, LevelTranslationInterest, Module,
)
from app.daily_plan.items.setup import build_setup_book_item, build_setup_level_item
from app.daily_plan.linear.progression import find_locale_gap, find_next_lesson_state
from app.study.models import StudySession
from app.utils.db import db
from app.utils.jwt_auth import create_tokens_for_user
from tests.curriculum.test_curriculum_v2_localizations import _choice, _complete_translation, _entry, _language_module
from tests.test_dashboard_badges_showcase import words_module_access as words_module_access


@pytest.fixture
def course(db_session, test_user) -> tuple[list[Module], Module]:
    db_session.add_all([
        ExplanationLocale(code='fr-FR', name='Français', enabled=True),
        ExplanationLocale(code='pt-BR', name='Português (Brasil)', enabled=True),
    ])
    starter = [
        _language_module(test_user, *(_entry('quiz', {'questions': [_choice()]}, number=n) for n in range(1, 6)),
                         _entry('final_test', {'test_sections': [{'title': 'Итог', 'exercises': [_choice()]}]}, number=6),
                         level='A0', number=module_number)
        for module_number in range(1, 5)
    ]
    following = _language_module(test_user, _entry('quiz', {'questions': [_choice()]}), level='A1')
    db_session.flush()
    for module in starter:
        for lesson in module.lessons:
            for locale in ('fr-FR', 'pt-BR'):
                db_session.add(_complete_translation(lesson, locale, {'Первый': '1', 'Второй': '2'}))
    db_session.commit()
    return starter, following


def _dashboard(client) -> BeautifulSoup:
    with client.application.app_context():
        response = client.get('/dashboard')
    assert response.status_code == 200
    return BeautifulSoup(response.text, 'html.parser')


@pytest.mark.usefixtures('words_module_access')
def test_french_graduate_can_subscribe_and_close_the_day(
    app, authenticated_client, test_user, db_session, course, monkeypatch,
) -> None:
    test_user.onboarding_level = 'A0'
    test_user.explanation_locale = 'fr-FR'
    starter, _ = course
    yesterday = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=1)
    for module in starter:
        for lesson in module.lessons:
            db_session.add(LessonProgress(user_id=test_user.id, lesson_id=lesson.id, status='completed',
                                          score=100, completed_at=yesterday, last_activity=yesterday))
    db_session.commit()

    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    document = _dashboard(authenticated_client)
    card = document.select_one('[data-locale-gap]')
    assert 'Bravo, tu as terminé le niveau A0 !' in card.h2.text
    assert 'en français' in card.h2.text
    assert 'réviser ton vocabulaire' in card.text
    assert 'Préviens-moi quand ce sera prêt' in card.text
    assert not card.select('form[action$="/russian"]')
    assert not document.select('[data-course-locale-gap] a')
    assert not document.select('[data-course-locale-gap] ~ .learning-journey')

    interest = card.form['action']
    data = {field['name']: field['value'] for field in card.form.select('input')}
    no_token = authenticated_client.post(interest, headers={'Accept': 'application/json'})
    assert no_token.status_code == 400 and no_token.json['csrf_expired']
    assert authenticated_client.post(interest, data=data | {'level': 'B1'}).status_code == 303
    assert LevelTranslationInterest.query.count() == 0
    assert authenticated_client.post(interest, data=data).status_code == 303
    stamp = LevelTranslationInterest.query.one().created_at
    assert authenticated_client.post(interest, data=data).status_code == 303
    assert LevelTranslationInterest.query.one().created_at == stamp
    status = _dashboard(authenticated_client).select_one('[data-locale-gap] [role="status"]')
    assert status.get_text(strip=True) == 'C’est noté ! Dès que le niveau sera prêt, il apparaîtra ici, dans ton programme.'

    headers = {'Authorization': 'Bearer ' + create_tokens_for_user(test_user)['access_token']}
    native = app.test_client()
    plan = native.get('/api/daily-plan', headers=headers).json
    assert plan['locale_gap'] == {
        'level': 'A1', 'locale': 'fr-FR', 'completed_translated': True, 'can_return_to_russian': False,
    }
    assert not plan['required'] and not plan['day_secured']
    db_session.add(StudySession(user_id=test_user.id, start_time=datetime.now(UTC).replace(tzinfo=None)))
    db_session.commit()
    assert native.get('/api/daily-plan', headers=headers).json['day_secured']


@pytest.mark.parametrize(('locale', 'history'), [
    ('fr-FR', 'attempt'), ('fr-FR', 'progress'), ('fr-FR', 'draft'), ('fr-FR', 'reviewed'),
    ('fr-FR', 'published'), ('pt-BR', None),
])
@pytest.mark.usefixtures('words_module_access')
def test_pinned_learner_sees_gap_and_return_uses_russian_history(
    authenticated_client, test_user, db_session, course, locale: str, history: str | None,
) -> None:
    _, following = course
    test_user.explanation_locale = locale
    test_user.course_entry_module_id = following.id
    test_user.course_entry_is_pin = True
    if history == 'attempt':
        db_session.add(LessonAttempt(user_id=test_user.id, lesson_id=following.lessons[0].id,
                                     attempt_number=1, explanation_locale='ru'))
    if history in ('progress', 'draft', 'reviewed', 'published'):
        db_session.add(LessonProgress(user_id=test_user.id, lesson_id=following.lessons[0].id, status='in_progress'))
    if history in ('draft', 'reviewed', 'published'):
        translated_locale = 'pt-BR' if history == 'published' else locale
        translation = _complete_translation(following.lessons[0], translated_locale, {'Первый': '1', 'Второй': '2'})
        translation.status = history
        db_session.add(translation)
    db_session.commit()

    can_return = history in ('attempt', 'progress', 'draft', 'reviewed')
    document = _dashboard(authenticated_client)
    card = document.select_one('[data-locale-gap]')
    assert ('Ton niveau A1 n’est pas encore disponible' if locale == 'fr-FR' else 'Seu nível A1 ainda não está disponível') in card.h2.text
    journey = document.select_one('[data-course-locale-gap]')
    assert 'A1' in journey.h2.text and 'A0' not in journey.text and not journey.select('a')
    assert bool(card.select('form[action$="/russian"]')) == can_return
    response = authenticated_client.post('/study/level-gap/russian', data={'locale': locale, 'level': 'A1'})
    assert response.status_code == 303
    assert test_user.explanation_locale == ('ru' if can_return else locale)
    assert bool(_dashboard(authenticated_client).select('[data-locale-gap]')) == (not can_return)


@pytest.mark.parametrize('locale', ['ru', 'fr-FR'])
@pytest.mark.usefixtures('words_module_access')
def test_starter_still_gets_first_lesson(authenticated_client, test_user, db_session, course, locale: str) -> None:
    test_user.explanation_locale = locale
    test_user.onboarding_level = 'A0'
    db_session.commit()
    document = _dashboard(authenticated_client)
    assert not document.select('[data-locale-gap], [data-course-locale-gap]')
    assert document.select_one('.learning-journey').find('a')


def test_native_interest_requires_bearer_and_csrf_and_observation_counts_once(
    app, admin_client, test_user, db_session, course, monkeypatch,
) -> None:
    _, following = course
    test_user.explanation_locale = 'pt-BR'
    test_user.course_entry_module_id = following.id
    test_user.course_entry_is_pin = True
    db_session.commit()
    auth = {'Authorization': 'Bearer ' + create_tokens_for_user(test_user)['access_token']}
    native = app.test_client()
    anonymous = app.test_client()
    path = '/api/native/level-gap/interest'
    origin = 'https://localhost'
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    with app.app_context():
        assert anonymous.get(path).status_code == 401
        assert native.get('/api/native/courses', headers=auth).json['locale_gap'] == {
            'level': 'A1', 'locale': 'pt-BR', 'completed_translated': False, 'can_return_to_russian': False,
        }
        assert native.get(f'/api/native/modules/{course[0][0].id}/lessons', headers=auth).json['lessons'][0]['title'] == 'Приветствие'
        body = {'locale': 'pt-BR', 'level': 'A1'}
        assert native.post(path, base_url=origin, headers=auth, json=body).status_code == 400
        token = native.get(path, base_url=origin, headers=auth).json['csrf_token']
        csrf = {'X-CSRFToken': token, 'Referer': origin + path}
        assert native.post(path, base_url=origin, headers=csrf, json=body).status_code == 401
        assert native.post(path, base_url=origin, headers=auth | csrf, json=body | {'locale': 'fr-FR'}).status_code == 409
        assert native.post(path, base_url=origin, headers=auth | csrf, json=body).status_code == 200
        assert native.post(path, base_url=origin, headers=auth | csrf, json=body).status_code == 200
    assert LevelTranslationInterest.query.count() == 1
    with app.app_context():
        document = BeautifulSoup(anonymous.get('/login').text, 'html.parser')
        csrf_token = document.select_one('input[name="csrf_token"]')['value']
        response = anonymous.post('/study/level-gap/interest', data={'csrf_token': csrf_token})
        assert response.status_code == 302 and '/login' in response.location
    with app.app_context():
        page = admin_client.get('/admin/course-v2/observation')
    assert page.status_code == 200
    section = BeautifulSoup(page.text, 'html.parser').select_one('[aria-labelledby="translation-interest-title"]')
    assert 'Ждут перевода' in section.text
    assert [cell.text for cell in section.select('tbody th, tbody td')] == ['Português (Brasil) (pt-BR)', 'A1', '1']


@pytest.mark.parametrize('failed_final', [False, True])
def test_ordinary_prerequisite_is_not_a_translation_gap(app, test_user, db_session, course, failed_final: bool) -> None:
    starter, _ = course
    test_user.explanation_locale = 'fr-FR'
    test_user.onboarding_level = 'A0'
    if failed_final:
        for module in starter:
            for lesson in module.lessons:
                score = 0 if module == starter[-1] and lesson.type == 'final_test' else 100
                db_session.add(LessonProgress(user_id=test_user.id, lesson_id=lesson.id, status='completed', score=score))
    else:
        starter[0].prerequisites = [{'type': 'module', 'id': starter[1].id}]
    db_session.flush()
    with app.app_context():
        assert find_locale_gap(test_user.id, db) is None


@pytest.mark.parametrize(('prerequisite', 'translated', 'following_state'), [
    ('final', True, 'untranslated'), ('score', True, 'untranslated'),
    ('final', False, 'untranslated'), ('score', False, 'untranslated'),
    ('final', False, 'draft'), ('score', False, 'translated'),
])
def test_translation_gap_beats_a_prerequisite_the_learner_cannot_retry(
    app, test_user, db_session, course, prerequisite: str, translated: bool, following_state: str,
) -> None:
    starter, following = course
    blocked = starter[-1]
    test_user.onboarding_level = 'A0'
    test_user.explanation_locale = 'fr-FR'
    if prerequisite == 'score':
        following.prerequisites = [{'type': 'module', 'id': blocked.id, 'min_score': 99}]
    if following_state == 'draft':
        following.publication_status = Module.PUBLICATION_STATUS_DRAFT
    elif following_state == 'translated':
        db_session.add(_complete_translation(following.lessons[0], 'fr-FR', {'Первый': '1', 'Второй': '2'}))
    for module in starter:
        for lesson in module.lessons:
            low_score = module == blocked and (lesson.type == 'final_test') == (prerequisite == 'final')
            db_session.add(LessonProgress(user_id=test_user.id, lesson_id=lesson.id, status='completed',
                                          score=0 if low_score else 100))
            if low_score and not translated:
                db_session.get(LessonLocalization, (lesson.id, 'fr-FR')).status = 'draft'
    db_session.commit()

    auth = {'Authorization': 'Bearer ' + create_tokens_for_user(test_user)['access_token']}
    with app.app_context():
        expected = blocked.id if not translated or prerequisite == 'final' else following.id
        assert find_next_lesson_state(test_user.id, db) == (None, expected)
        plan = app.test_client().get('/api/daily-plan', headers=auth).json
        assert plan['blocked_module']['module_id'] == expected
        if translated:
            assert 'locale_gap' not in plan
            assert plan['blocked_module']['reasons']
        else:
            assert plan['locale_gap']['level'] == 'A0'
            assert plan['blocked_module']['locale_message']


def test_native_gap_removes_only_the_unavailable_course_setup(app, test_user, db_session, course, monkeypatch) -> None:
    _, following = course
    test_user.explanation_locale = 'fr-FR'
    test_user.course_entry_module_id = following.id
    test_user.course_entry_is_pin = True
    db_session.commit()
    auth = {'Authorization': 'Bearer ' + create_tokens_for_user(test_user)['access_token']}
    client = app.test_client()
    plan = client.get('/api/daily-plan', headers=auth).json
    assert plan['locale_gap']['level'] == 'A1'
    assert not plan['setup']

    # Guard the shared payload even if setup builders supply a course action.
    monkeypatch.setattr('app.daily_plan.plan.build_setup', lambda *_: [build_setup_book_item(), build_setup_level_item()])
    with app.app_context():
        plan = client.get('/api/daily-plan', headers=auth).json
    assert [item['kind'] for item in plan['setup']] == ['setup_book']


@pytest.mark.parametrize(('locale', 'expected'), [
    ('ru', 'Записали! Как только уровень будет готов, он появится здесь, в плане.'),
    ('en', 'Got it! The level will appear here in your plan as soon as it’s ready.'),
    ('fr', 'C’est noté ! Dès que le niveau sera prêt, il apparaîtra ici, dans ton programme.'),
    ('es', '¡Anotado! En cuanto el nivel esté listo, aparecerá aquí, en tu plan.'),
    ('es_419', '¡Anotado! En cuanto el nivel esté listo, aparecerá aquí, en tu plan.'),
    ('pt_BR', 'Anotado! Assim que o nível estiver pronto, ele vai aparecer aqui no seu plano.'),
    ('pt_PT', 'Já registámos! Assim que o nível estiver pronto, vai aparecer aqui no teu plano.'),
])
def test_interest_confirmation_in_learner_catalogues(app, locale: str, expected: str) -> None:
    with app.test_request_context(), force_locale(locale):
        assert gettext('Записали! Как только уровень будет готов, он появится здесь, в плане.') == expected
