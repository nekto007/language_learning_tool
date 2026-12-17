"""premium_required_for and every gate that uses it — on, and off by default."""
from datetime import datetime, timedelta, timezone

import pytest
from flask_jwt_extended import create_access_token
from flask_login import login_user

from app.admin.site_settings import SettingValidationError, validate_setting_value
from app.books.access import accessible_books_filter, app_store_book_denial, can_user_access_book
from app.books.models import Book
from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.curriculum.security import check_lesson_access
from app.grammar_lab.models import GrammarAttempt, GrammarExercise, GrammarTopic
from app.premium.gates import (
    enabled_premium_features,
    lesson_premium_blocked,
    premium_required_for,
    srs_free_caps,
)
from app.premium.service import grant
from app.study.services import SRSService
from app.utils.db import db
from tests.premium.conftest import configure_premium, login

ALL_PAID = dict(free_levels='', feature_grammar_lab_full='true', feature_srs_unlimited='true',
                feature_certificates='true', feature_books='true', books_scope='all',
                free_srs_new_per_day='1', free_srs_reviews_per_day='1', grammar_free_topics_per_day='0')


@pytest.fixture
def spine(db_session):
    """A1 (free when premium is on) then A2 (paid), two text lessons each."""
    levels = {}
    for code, order in (('A1', 0), ('A2', 1)):
        levels[code] = CEFRLevel.query.filter_by(code=code).first() or CEFRLevel(code=code, name=code, order=order)
    modules = []
    for code in ('A1', 'A2'):
        module = Module(level=levels[code], number=1, title=f'{code} module')
        for number in (1, 2):
            module.lessons.append(Lessons(number=number, order=number, title=f'{code} lesson {number}',
                                          type='text', content={'text': 'Sample lesson'}))
        modules.append(module)
    db_session.add_all(modules)
    db_session.flush()
    return modules


def complete(user, lesson):
    db.session.add(LessonProgress(user_id=user.id, lesson_id=lesson.id, status='completed', score=100,
                                  completed_at=datetime.now(timezone.utc)))
    db.session.flush()


def bearer(user):
    token = create_access_token(identity=str(user.id), additional_claims={'auth_version': user.auth_version()})
    return {'Authorization': f'Bearer {token}'}


@pytest.fixture
def books(db_session):
    public = Book(title='Public book', author='A', chapters_cnt=1, rights_status='public_domain', is_published=True)
    licensed = Book(title='Licensed book', author='B', chapters_cnt=1, rights_status='licensed', is_free_access=True,
                    is_published=True)
    db_session.add_all([public, licensed])
    db_session.flush()
    return public, licensed


# ── Default: everything free ──────────────────────────────────────────────


def test_premium_is_off_by_default_and_every_gate_is_open(app, db_session, learner, spine, books):
    a2_lesson = spine[1].lessons[0]
    with app.test_request_context():
        assert enabled_premium_features() == []
        for feature in ('curriculum', 'grammar_lab_full', 'srs_unlimited', 'certificates', 'books'):
            assert premium_required_for(learner, feature, level_code='C2', topic=1, book=books[1]) is False
        assert lesson_premium_blocked(learner, a2_lesson) is False
        assert srs_free_caps(learner.id) == (None, None)


def test_with_premium_switched_off_configured_flags_change_nothing(app, db_session, learner, spine, books):
    """Every flag set to «paid» but the master switch off: identical to before."""
    public, licensed = books
    a1_lesson = spine[0].lessons[0]
    with app.test_request_context():
        before = (
            can_user_access_book(learner, public), can_user_access_book(learner, licensed),
            app_store_book_denial(learner, licensed),
            {b.id for b in Book.query.filter(accessible_books_filter(learner)).all()},
            SRSService.get_adaptive_limits(learner.id),
        )
        login_user(learner)
        before_lesson = check_lesson_access(a1_lesson.id)
    configure_premium(db_session, enabled='false', **ALL_PAID)
    with app.test_request_context():
        assert enabled_premium_features() == []
        after = (
            can_user_access_book(learner, public), can_user_access_book(learner, licensed),
            app_store_book_denial(learner, licensed),
            {b.id for b in Book.query.filter(accessible_books_filter(learner)).all()},
            SRSService.get_adaptive_limits(learner.id),
        )
        login_user(learner)
        assert check_lesson_access(a1_lesson.id) == before_lesson
        assert lesson_premium_blocked(learner, spine[1].lessons[0]) is False
    assert after == before


def test_paid_lesson_opens_normally_while_premium_is_off(app, client, db_session, learner, spine):
    for lesson in spine[0].lessons:
        complete(learner, lesson)
    configure_premium(db_session, enabled='false', **ALL_PAID)
    login(app, client, learner)
    response = client.get(f'/learn/{spine[1].lessons[0].id}/')
    assert response.status_code == 200
    assert b'data-premium-paywall' not in response.data


# ── Curriculum ────────────────────────────────────────────────────────────


def test_curriculum_gate_follows_the_free_levels(app, premium_on, learner, admin_user, spine):
    a1, a2 = spine[0].lessons[0], spine[1].lessons[0]
    with app.test_request_context():
        assert lesson_premium_blocked(learner, a1) is False
        assert lesson_premium_blocked(learner, a2) is True
        assert lesson_premium_blocked(admin_user, a2) is False
        assert premium_required_for(learner, 'curriculum', level_code='a1') is False
        assert premium_required_for(learner, 'curriculum', level_code='B2') is True
        assert premium_required_for(None, 'curriculum', level_code='B2') is False


def test_premium_learner_and_completed_review_pass(app, premium_on, learner, spine):
    a2 = spine[1].lessons
    complete(learner, a2[0])
    with app.test_request_context():
        assert lesson_premium_blocked(learner, a2[0]) is False  # own completed lesson: review
        assert lesson_premium_blocked(learner, a2[1]) is True
    grant(learner.id, 30, 'admin_grant')
    premium_on.commit()
    with app.test_request_context():
        assert lesson_premium_blocked(learner, a2[1]) is False


def test_expired_premium_closes_the_gate_again(app, premium_on, learner, spine):
    grant(learner.id, 1, 'trial', now=datetime.now(timezone.utc) - timedelta(days=2))
    premium_on.commit()
    with app.test_request_context():
        assert lesson_premium_blocked(learner, spine[1].lessons[0]) is True


def test_web_lesson_shows_the_paywall(app, client, premium_on, learner, spine):
    for lesson in spine[0].lessons:
        complete(learner, lesson)
    login(app, client, learner)
    paid = spine[1].lessons[0]
    response = client.get(f'/learn/{paid.id}/')
    assert response.status_code == 403
    assert b'data-premium-paywall="curriculum"' in response.data
    assert b'/premium' in response.data
    assert client.get(f'/learn/{spine[0].lessons[0].id}/').status_code == 200


def test_web_json_request_gets_premium_required(app, client, premium_on, learner, spine):
    login(app, client, learner)
    paid = spine[1].lessons[0]
    response = client.post(f'/curriculum/api/lesson/{paid.id}/progress', json={'status': 'in_progress'})
    assert response.status_code == 403
    assert response.json['error'] == 'premium_required'
    assert response.json['success'] is False


def test_native_lesson_returns_structured_premium_error(app, client, premium_on, learner, spine):
    for lesson in spine[0].lessons:
        complete(learner, lesson)
    paid = spine[1].lessons[0]
    response = client.get(f'/api/native/lessons/{paid.id}', headers=bearer(learner))
    assert response.status_code == 403
    body = response.get_json()
    # iOS build 31 decodes {"error": <string>} and maps an unknown 403 code to
    # «Этот материал недоступен для твоего аккаунта.» — no crash, no sign-out.
    assert body['success'] is False
    assert body['error'] == 'premium_required'
    assert body['feature'] == 'curriculum'
    assert isinstance(body['message'], str) and body['message']
    for word in ('₽', 'купить', 'Купить', 'premium', 'Премиум'):
        assert word not in body['message']


# ── Grammar lab ───────────────────────────────────────────────────────────


@pytest.fixture
def topics(db_session):
    rows = []
    for index, level in enumerate(('A1', 'B1', 'B1')):
        topic = GrammarTopic(slug=f'prem-topic-{index}', title=f'Topic {index}', title_ru='Тема',
                             level=level, order=900 + index, content={})
        db_session.add(topic)
        db_session.flush()
        db_session.add(GrammarExercise(topic_id=topic.id, exercise_type='fill_blank', order=1, difficulty=1,
                                       content={'question': 'I ___ here.', 'correct_answer': 'am'}))
        rows.append(topic)
    db_session.flush()
    return rows


def attempt(user, topic):
    exercise = GrammarExercise.query.filter_by(topic_id=topic.id).first()
    db.session.add(GrammarAttempt(user_id=user.id, exercise_id=exercise.id, is_correct=True, user_answer='am',
                                  created_at=datetime.now(timezone.utc).replace(tzinfo=None)))
    db.session.flush()


def test_grammar_limits_new_paid_topics_per_day(app, db_session, learner, topics):
    free_topic, first_paid, second_paid = topics
    configure_premium(db_session, enabled='true', free_levels='A0,A1', feature_grammar_lab_full='true',
                      grammar_free_topics_per_day='1')
    with app.test_request_context():
        assert premium_required_for(learner, 'grammar_lab_full', topic=free_topic) is False
        assert premium_required_for(learner, 'grammar_lab_full', topic=first_paid.id) is False
    attempt(learner, first_paid)
    with app.test_request_context():
        assert premium_required_for(learner, 'grammar_lab_full', topic=first_paid) is False  # started: review
        assert premium_required_for(learner, 'grammar_lab_full', topic=second_paid) is True
    configure_premium(db_session, grammar_free_topics_per_day='0')
    with app.test_request_context():
        assert premium_required_for(learner, 'grammar_lab_full', topic=first_paid) is False
        assert premium_required_for(learner, 'grammar_lab_full', topic=second_paid) is True


def test_grammar_of_a_free_course_level_stays_free(app, db_session, learner, topics, spine):
    paid_topic = topics[2]
    spine[0].lessons[0].grammar_topic_id = paid_topic.id
    db_session.flush()
    configure_premium(db_session, enabled='true', free_levels='A1', feature_grammar_lab_full='true',
                      grammar_free_topics_per_day='0')
    with app.test_request_context():
        assert premium_required_for(learner, 'grammar_lab_full', topic=paid_topic) is False
        assert premium_required_for(learner, 'grammar_lab_full', topic=topics[1]) is True


def test_grammar_practice_routes_show_paywall(app, client, db_session, learner, topics):
    configure_premium(db_session, enabled='true', free_levels='A1', feature_grammar_lab_full='true',
                      grammar_free_topics_per_day='0')
    login(app, client, learner)
    page = client.get(f'/grammar-lab/practice/topic/{topics[1].id}')
    assert page.status_code == 403 and b'data-premium-paywall="grammar_lab_full"' in page.data
    api = client.post(f'/grammar-lab/api/topic/{topics[1].id}/start-practice', json={})
    assert api.status_code == 403 and api.json['error'] == 'premium_required'
    assert client.get(f'/grammar-lab/practice/topic/{topics[0].id}').status_code == 200


# ── SRS limits ────────────────────────────────────────────────────────────


def test_srs_caps_apply_only_to_free_learners(app, db_session, learner):
    configure_premium(db_session, enabled='true', feature_srs_unlimited='true',
                      free_srs_new_per_day='3', free_srs_reviews_per_day='0')
    with app.test_request_context():
        assert srs_free_caps(learner.id) == (3, None)
        new_limit, _ = SRSService.get_adaptive_limits(learner.id)
        assert new_limit <= 3
    grant(learner.id, 30, 'admin_grant')
    db_session.commit()
    with app.test_request_context():
        assert srs_free_caps(learner.id) == (None, None)


# ── Certificates and books ────────────────────────────────────────────────


def test_certificate_flag(app, db_session, learner):
    configure_premium(db_session, enabled='true', feature_certificates='true')
    with app.test_request_context():
        assert premium_required_for(learner, 'certificates') is True
    grant(learner.id, 30, 'promo', external_ref='SPRING')
    db_session.commit()
    with app.test_request_context():
        assert premium_required_for(learner, 'certificates') is False


@pytest.mark.parametrize(('scope', 'public_open'), [('licensed', True), ('all', False)])
def test_books_gate_and_listing_agree(app, db_session, learner, books, scope, public_open):
    public, licensed = books
    configure_premium(db_session, enabled='true', feature_books='true', books_scope=scope)
    with app.test_request_context():
        assert can_user_access_book(learner, public) is public_open
        assert can_user_access_book(learner, licensed) is False
        assert app_store_book_denial(learner, licensed) == 'premium_required'
        listed = {b.id for b in Book.query.filter(accessible_books_filter(learner)).all()}
        assert (public.id in listed) is public_open
        assert licensed.id not in listed


def test_web_reader_shows_the_paywall_for_a_paid_book(app, client, db_session, learner, books):
    configure_premium(db_session, enabled='true', feature_books='true', books_scope='licensed')
    login(app, client, learner)
    response = client.get(f'/read/{books[1].id}')
    assert response.status_code == 403
    assert b'data-premium-paywall="books"' in response.data


# ── Settings validation ───────────────────────────────────────────────────


def test_free_levels_setting_is_normalised_and_validated():
    assert validate_setting_value('premium_free_levels', ' b1, a0;A1 ') == 'A0,A1,B1'
    assert validate_setting_value('premium_free_levels', '') == ''
    with pytest.raises(SettingValidationError):
        validate_setting_value('premium_free_levels', 'A1,Z9')
    with pytest.raises(SettingValidationError):
        validate_setting_value('premium_price_days30', '99.5')
    assert validate_setting_value('premium_price_days30', '') == ''
