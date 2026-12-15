"""Opt-in starter catalogue follows the learner's effective study language."""
from app.curriculum.models import CEFRLevel, ExplanationLocale, Lessons, Module
from app.utils.jwt_auth import create_tokens_for_user


def test_starter_catalogue_respects_locale_without_changing_legacy_catalogue(
    app, db_session, test_user,
) -> None:
    level = CEFRLevel(code='A0', name='Pre-A1', order=-1)
    module = Module(level=level, number=1, title='Starter', curriculum_version=2, publication_status='published')
    draft = Module(level=level, number=2, title='Draft', curriculum_version=2, publication_status='draft')
    for row in (module, draft):
        row.lessons.append(Lessons(number=1, order=1, title='Greetings', type='vocabulary',
                                  content={'vocabulary': [{'english': 'hello', 'russian': 'привет'}]}))
    db_session.add_all([module, draft, ExplanationLocale(code='fr-FR', name='French', enabled=True)])
    test_user.onboarding_level = 'A0'
    test_user.explanation_locale = 'ru'
    db_session.flush()
    headers = {'Authorization': 'Bearer ' + create_tokens_for_user(test_user)['access_token']}
    client = app.test_client()
    course = '/api/native/courses'
    lessons = f'/api/native/modules/{module.id}/lessons'
    flag = '?starter_catalog=v1'

    def get(path: str) -> dict:
        response = client.get(path, headers=headers)
        assert response.status_code == 200, response.json
        return response.json

    assert get(course + flag) == get(course)
    assert [row['id'] for row in get(course + '/A0/modules' + flag)['modules']] == [module.id]
    assert get(lessons + flag)['lessons'][0]['is_accessible']
    test_user.explanation_locale = 'fr-FR'
    db_session.flush()
    assert any(row['code'] == 'A0' for row in get(course)['levels'])
    assert all(row['code'] != 'A0' for row in get(course + flag)['levels'])
    assert get(course + '/A0/modules' + flag)['modules'] == []
    assert get(lessons)['lessons'][0]['is_accessible']
    assert not get(lessons + flag)['lessons'][0]['is_accessible']
    gap = get('/api/daily-status')['plan']['locale_gap']
    assert gap['locale'] == 'fr-FR' and gap['level'] == 'A0'
    settings = get('/api/native/settings')
    assert settings['explanation_locale'] == 'fr-FR'
    assert 'native_lesson_profile_v1' in settings['capabilities']
    unavailable = client.get(f'/api/native/lessons/{module.lessons[0].id}?lesson_locale=profile', headers=headers)
    assert unavailable.status_code == 404 and unavailable.json['error'] == 'lesson_locale_unavailable'


def test_a1_and_b1_password_login_keep_pinned_next_step(app, db_session, test_user, second_user) -> None:
    from datetime import UTC, datetime, timedelta

    from app.curriculum.models import LessonProgress

    client = app.test_client()
    a0 = CEFRLevel(code='A0', name='Pre-A1', order=-1)
    starter = Module(level=a0, number=1, title='Starter', curriculum_version=2, publication_status='published')
    starter.lessons.append(Lessons(number=1, order=1, type='vocabulary', title='Greetings',
                                   content={'vocabulary': [{'english':'hello', 'russian':'привет'}]}))
    db_session.add(starter)
    for code, order, user in (('A1', 0, test_user), ('B1', 2, second_user)):
        level = CEFRLevel(code=code, name=code, order=order)
        module = Module(level=level, number=1, title=code, curriculum_version=1, publication_status='published')
        for n in (1, 2):
            module.lessons.append(Lessons(number=n, order=n, type='quiz', title=f'{code} {n}', content={
                'questions': [{'type': 'multiple_choice', 'question': 'I ___ here', 'options': ['am','is'], 'correct': 0}],
            }))
        db_session.add(module)
        db_session.flush()
        user.onboarding_level = code
        user.onboarding_completed = True
        user.course_entry_module_id = module.id
        user.course_entry_is_pin = True
        user.set_password('Long!QA-native-Pass34')
        yesterday = datetime.now(UTC) - timedelta(days=1)
        db_session.add(LessonProgress(user_id=user.id, lesson_id=module.lessons[0].id, status='completed',
                                      completed_at=yesterday, last_activity=yesterday, score=100))
        db_session.flush()
        before = (user.onboarding_level, user.course_entry_module_id, user.course_entry_is_pin)
        response = client.post('/api/login', json={'username': user.username, 'password': 'Long!QA-native-Pass34'})
        assert response.status_code == 200, response.json
        headers = {'Authorization': 'Bearer ' + response.json['access_token']}
        daily = client.get('/api/daily-status', headers=headers)
        assert daily.status_code == 200, daily.json
        next_lesson = next(row['data']['lesson_id'] for row in daily.json['plan']['required']
                           if row.get('data', {}).get('lesson_id'))
        assert next_lesson == module.lessons[1].id
        assert (user.onboarding_level, user.course_entry_module_id, user.course_entry_is_pin) == before


def test_localized_registration_revalidates_current_starter_and_commits_language(app, db_session) -> None:
    from datetime import timedelta
    from uuid import uuid4
    from app.api.mobile_auth import make_challenge
    from app.auth.models import User
    from app.auth.mobile_models import MobileAuthChallenge, MobileAuthMail, MobileAuthThrottle, utcnow
    from tests.api.test_mobile_auth import PREFIX, start, code
    from tests.api.test_native_lessons import publish_profile_translation
    from app.curriculum.models import LessonLocalization
    from app.curriculum.localizations import source_rows

    level = CEFRLevel(code='A0', name='A0', order=-1)
    modules = []
    for number in range(1, 5):
        module = Module(level=level, number=number, title=f'Starter {number}', curriculum_version=2,
                        publication_status='published')
        db_session.add(module)
        for position in range(1, 7):
            starter = (number, position) == (1, 1)
            lesson = Lessons(module=module, number=position, order=position, title='Начало',
                             description='Проверьте ответ', type='vocabulary' if starter else 'grammar',
                             content={'vocabulary': [{'english': 'hello', 'russian': 'привет'}]} if starter else
                             {'exercises': [{'type': 'multiple_choice', 'question': 'I ___ here.',
                                             'options': ['am', 'is'], 'correct': 0}]})
            db_session.add(lesson)
            db_session.flush()
            publish_profile_translation(lesson, db_session, 'fr-FR', 'Bienvenue')
            if starter:
                translation = db_session.get(LessonLocalization, (lesson.id, 'fr-FR'))
                gloss = next(row for row in source_rows(lesson) if row['source'] == 'привет')
                translation.translations = {**translation.translations, gloss['key']: {
                    **translation.translations[gloss['key']], gloss['field']: 'bonjour',
                }}
        modules.append(module)
    db_session.flush()

    client = app.test_client()
    pair = {'explanation_locale': 'fr-FR', 'level': 'A0'}
    config = client.get(PREFIX + '/config').json
    assert pair in config['registration_locale_pairs']
    assert {'explanation_locale': 'fr-FR', 'level': 'A1'} not in config['registration_locale_pairs']
    assert any(row['code'] == 'es-419' for row in config['ui_locales'])
    challenge, original = start(client, **pair, ui_locale='es-419')
    row = db_session.get(MobileAuthChallenge, challenge['challenge_id'])
    assert row.payload['explanation_locale'] == 'fr-FR' and row.payload['ui_locale'] == 'es-419'

    MobileAuthThrottle.query.update({'last_at': utcnow() - timedelta(seconds=90)})
    db_session.flush()
    renewed = client.post(PREFIX + '/code/resend', json={'challenge_id': row.id})
    assert renewed.status_code == 200, renewed.json
    identifier = renewed.json['challenge_id']
    next_proof = db_session.get(MobileAuthChallenge, identifier)
    assert (next_proof.payload['explanation_locale'], next_proof.payload['ui_locale']) == ('fr-FR', 'es-419')

    french = db_session.get(ExplanationLocale, 'fr-FR')
    french.enabled = False
    db_session.flush()
    confirm = {'challenge_id': identifier, 'code': code(identifier)}
    blocked = client.post(PREFIX + '/register/verify', json=confirm)
    assert blocked.status_code == 409 and blocked.json['error'] == 'registration_locale_unavailable'
    assert pair not in blocked.json['registration_locale_pairs']
    assert not db_session.get(MobileAuthChallenge, identifier).used_at
    assert User.query.filter_by(email=original['email']).count() == 0

    french.enabled = True
    broken_lesson = next(row for row in modules[0].lessons if row.number == 2)
    content = broken_lesson.content
    broken_lesson.content = {**content, 'audio_url': '/static/audio/no-such-starter-clip.mp3'}
    db_session.flush()
    assert pair not in client.get(PREFIX + '/config').json['registration_locale_pairs']
    broken_lesson.content = content
    db_session.flush()

    verified = client.post(PREFIX + '/register/verify', json=confirm)
    assert verified.status_code == 200, verified.json
    user = User.query.filter_by(email=original['email']).one()
    assert (user.onboarding_level, user.explanation_locale, user.strict_course_locale) == ('A0', 'fr-FR', True)
    assert MobileAuthMail.query.filter_by(challenge_id=identifier).count() == 1
    for provider in ('apple', 'google'):
        ticket = make_challenge('social_join', email=f'{uuid4().hex}@example.com',
                                payload={'provider': provider, 'subject': uuid4().hex})
        db_session.flush()
        joined = client.post(PREFIX + '/social/profile', json={
            'ticket': ticket.id, 'username': 'strict' + uuid4().hex[:8], 'terms_accepted': True, **pair,
        })
        assert joined.status_code == 200, joined.json
        newcomer = db_session.get(User, joined.json['user']['id'])
        assert (newcomer.explanation_locale, newcomer.strict_course_locale) == ('fr-FR', True)
