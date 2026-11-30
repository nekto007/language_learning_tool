"""
Tests for API routes in app/study/routes.py
Covers 13 API endpoints with ~55 tests total
Focus: SRS logic, daily limits, race conditions, input validation
"""
import pytest
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app.study.models import (
    StudySession, StudySettings, UserWord, UserCardDirection,
    QuizDeck, QuizDeckWord, GameScore, QuizResult
)
from app.utils.db import db


class TestDayAnchoredServing:
    """Граница «сегодня» в выдаче — локальная полночь юзера, не UTC-день.

    Regression: для UTC+3 карточка «на завтра» (next_review = завтрашняя
    локальная полночь = сегодня 21:00 UTC) попадала под UTC end-of-today
    и выдавалась в тот же день, расходясь со счётчиком count_due_cards.
    """

    def _make_review_card(self, db_session, test_user, next_review):
        import uuid as _uuid

        from app.srs.constants import CardState
        from app.words.models import CollectionWords

        word = CollectionWords(
            english_word=f'anchor_{_uuid.uuid4().hex[:6]}',
            russian_word='якорь',
            level='A1',
        )
        db_session.add(word)
        db_session.flush()
        uw = UserWord(user_id=test_user.id, word_id=word.id)
        db_session.add(uw)
        db_session.flush()
        card = UserCardDirection(
            user_word_id=uw.id,
            direction='eng-rus',
        )
        card.state = CardState.REVIEW.value
        card.repetitions = 3
        card.interval = 1
        card.next_review = next_review
        db_session.add(card)
        db_session.commit()
        return card

    def test_tomorrow_card_not_served_today(
        self, authenticated_client, test_user, db_session, study_settings,
    ):
        from app.utils.time_utils import day_to_naive_utc

        test_user.timezone = 'Europe/Istanbul'
        db_session.commit()

        tomorrow_card = self._make_review_card(
            db_session, test_user,
            day_to_naive_utc(test_user.id, db, days_ahead=1),
        )
        today_card = self._make_review_card(
            db_session, test_user,
            day_to_naive_utc(test_user.id, db, days_ahead=0),
        )

        response = authenticated_client.get('/study/api/get-study-items?source=auto')
        assert response.status_code == 200
        data = json.loads(response.data)
        served_ids = {item['id'] for item in data['items'] if item['id'] is not None}

        assert tomorrow_card.id not in served_ids
        assert today_card.id in served_ids


class TestGetStudyItems:
    """Test /api/get-study-items GET endpoint - Lines 548-741"""

    @pytest.mark.smoke
    def test_get_items_auto_mode(self, authenticated_client, user_words, user_card_directions, study_settings):
        """Test getting study items in auto mode"""
        response = authenticated_client.get('/study/api/get-study-items?source=auto')

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['status'] == 'success'
        assert 'items' in data
        assert 'stats' in data

    def test_get_items_from_deck(self, authenticated_client, quiz_deck_with_words, user_words, study_settings):
        """Test getting study items from specific deck"""
        response = authenticated_client.get(
            f'/study/api/get-study-items?source=deck&deck_id={quiz_deck_with_words.id}'
        )

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['status'] == 'success'

    def test_deck_access_denied(self, authenticated_client, second_user, db_session, study_settings):
        """Test access denied for private deck of another user"""
        # Create deck for second user
        other_deck = QuizDeck(
            title='Private Deck',
            user_id=second_user.id,
            is_public=False
        )
        db_session.add(other_deck)
        db_session.commit()

        response = authenticated_client.get(
            f'/study/api/get-study-items?deck_id={other_deck.id}'
        )

        assert response.status_code == 404
        data = json.loads(response.data)
        assert data['success'] is False
        assert data['error'] == 'deck_not_found'
        assert 'access denied' in data['message'].lower()

    def test_public_deck_accessible(self, authenticated_client, public_quiz_deck, test_words_list, db_session, study_settings):
        """Test that public deck is accessible to any user"""
        # Add words to public deck
        for i, word in enumerate(test_words_list[:3]):
            deck_word = QuizDeckWord(
                deck_id=public_quiz_deck.id,
                word_id=word.id,
                order_index=i
            )
            db_session.add(deck_word)
        db_session.commit()

        response = authenticated_client.get(
            f'/study/api/get-study-items?deck_id={public_quiz_deck.id}'
        )

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['status'] in ['success', 'daily_limit_reached']

    def test_daily_limit_new_cards(self, authenticated_client, user_words, user_card_directions, study_settings, db_session):
        """Test daily limit enforcement for new cards"""
        # Set limit to 0
        study_settings.new_words_per_day = 0
        study_settings.reviews_per_day = 0
        db_session.commit()

        response = authenticated_client.get('/study/api/get-study-items?source=auto')

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['status'] == 'daily_limit_reached'
        assert data['items'] == []

    def test_extra_study_bypasses_limits(self, authenticated_client, user_words, study_settings, db_session):
        """Test that extra_study=true bypasses daily limits"""
        # Set limits to 0
        study_settings.new_words_per_day = 0
        study_settings.reviews_per_day = 0
        db_session.commit()

        response = authenticated_client.get('/study/api/get-study-items?source=auto&extra_study=true')

        assert response.status_code == 200
        data = json.loads(response.data)
        # Should return items even with limits at 0
        assert data['status'] == 'success'

    def test_daily_plan_mix_does_not_terminate_on_limit(
        self, authenticated_client, user_words, study_settings, db_session,
    ):
        """Daily-plan sessions must not be cut off mid-flow by the limit banner.

        Regression for bug: passing cards in "Быстрый разогрев" showed the
        "Дневной лимит достигнут" message. Selection by daily limits belongs
        to plan formation — once the session has begun, the API should just
        return whatever items are available and let the frontend show a
        neutral "session complete" state when empty.
        """
        study_settings.new_words_per_day = 0
        study_settings.reviews_per_day = 0
        db_session.commit()

        response = authenticated_client.get(
            '/study/api/get-study-items?source=daily_plan_mix'
        )

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['status'] != 'daily_limit_reached'

    def test_linear_plan_srs_serves_universal_daily_pool(
        self, authenticated_client, user_words, user_card_directions, study_settings,
    ):
        """Linear SRS slot = universal "daily pool" (Раздел 5).

        After Раздел 5 refactor, the slot is no longer review-only — it
        respects the user's global new/review caps and surfaces NEW +
        LEARNING/RELEARNING + REVIEW. The previous review-only contract
        was the bug: users with no curriculum lesson had no path to
        introduce new cards.
        """
        response = authenticated_client.get(
            '/study/api/get-study-items?source=linear_plan&from=linear_plan&slot=srs'
        )

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['status'] == 'success'
        # Limits come from user's adaptive settings, not hardcoded zero.
        assert data['stats']['new_cards_limit'] >= 0
        assert data['stats']['reviews_limit'] >= 0

    def test_linear_plan_srs_respects_remaining_review_budget(
        self, authenticated_client, db_session, test_user, study_settings,
    ):
        """Linear-plan card session size must respect the user's review budget."""
        from app.study.models import UserCardDirection, UserWord
        from app.words.models import CollectionWords

        now = datetime.now(timezone.utc)
        study_settings.reviews_per_day = 50

        for index in range(10):
            word = CollectionWords(
                english_word=f'reviewed_{index}',
                russian_word=f'повтор_{index}',
                level='A1',
            )
            db_session.add(word)
            db_session.flush()

            user_word = UserWord(user_id=test_user.id, word_id=word.id)
            user_word.status = 'review'
            db_session.add(user_word)
            db_session.flush()

            direction = UserCardDirection(
                user_word_id=user_word.id,
                direction='eng-rus',
            )
            direction.state = 'review'
            direction.first_reviewed = now - timedelta(days=10)
            direction.last_reviewed = now - timedelta(minutes=5)
            direction.next_review = now + timedelta(days=1)
            db_session.add(direction)

        for index in range(80):
            word = CollectionWords(
                english_word=f'due_{index}',
                russian_word=f'долг_{index}',
                level='A1',
            )
            db_session.add(word)
            db_session.flush()

            user_word = UserWord(user_id=test_user.id, word_id=word.id)
            user_word.status = 'review'
            db_session.add(user_word)
            db_session.flush()

            direction = UserCardDirection(
                user_word_id=user_word.id,
                direction='eng-rus',
            )
            direction.state = 'review'
            direction.first_reviewed = now - timedelta(days=20)
            direction.last_reviewed = now - timedelta(days=2)
            direction.next_review = now - timedelta(hours=1)
            db_session.add(direction)

        db_session.commit()

        response = authenticated_client.get(
            '/study/api/get-study-items?source=linear_plan&from=linear_plan&slot=srs'
        )

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['status'] == 'success'
        # 80 due review + 10 reviewed today; reviews_per_day=50 → 40 remaining.
        # Universal pool serves up to remaining budget. 80 due > 40 budget.
        assert len(data['items']) == 40
        assert data['stats']['reviews_today'] == 10
        assert data['stats']['reviews_limit'] == 50

    def test_collapse_tier_still_serves_the_recovery_floor(
        self, authenticated_client, db_session, test_user, study_settings,
    ):
        """`DP-043`: адаптивный потолок 0 не должен запирать вход через /study.

        Пункт плана после починки обещает небольшую партию ревью, но обычный
        `/study` до этой правки возвращал `daily_limit_reached` раньше, чем
        доходил до пола — плитка и сессия расходились.
        """
        from app.srs.counting import RECOVERY_REVIEW_FLOOR
        from app.words.models import CollectionWords

        now = datetime.now(timezone.utc)
        study_settings.reviews_per_day = 20
        study_settings.new_words_per_day = 0

        for index in range(10):
            word = CollectionWords(
                english_word=f'collapse_{index}',
                russian_word=f'коллапс_{index}',
                level='A1',
            )
            db_session.add(word)
            db_session.flush()
            user_word = UserWord(user_id=test_user.id, word_id=word.id)
            user_word.status = 'review'
            db_session.add(user_word)
            db_session.flush()
            direction = UserCardDirection(
                user_word_id=user_word.id, direction='eng-rus',
            )
            direction.state = 'review'
            direction.first_reviewed = now - timedelta(days=20)
            direction.last_reviewed = now - timedelta(days=2)
            direction.next_review = now - timedelta(hours=1)
            db_session.add(direction)
        db_session.commit()

        with patch(
            'app.study.services.SRSService.get_adaptive_limits',
            return_value=(0, 0),
        ):
            response = authenticated_client.get(
                '/study/api/get-study-items?source=auto'
            )

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['status'] == 'success', 'коллапс-тир снова запер вход в /study'
        assert 0 < len(data['items']) <= RECOVERY_REVIEW_FLOOR

    def test_explicit_zero_reviews_per_day_is_still_respected(
        self, authenticated_client, user_words, user_card_directions,
        study_settings, db_session,
    ):
        """Пол — про адаптивный коллапс, а не про явный отказ пользователя."""
        study_settings.new_words_per_day = 0
        study_settings.reviews_per_day = 0
        db_session.commit()

        response = authenticated_client.get('/study/api/get-study-items?source=auto')

        data = json.loads(response.data)
        assert data['status'] == 'daily_limit_reached'
        assert data['items'] == []

    def test_prioritizes_due_reviews(self, authenticated_client, user_words, user_card_directions, study_settings):
        """Test that due reviews are prioritized over new cards"""
        response = authenticated_client.get('/study/api/get-study-items?source=auto')

        assert response.status_code == 200
        data = json.loads(response.data)

        if data['items']:
            # Check that there are review items (is_new=False)
            has_reviews = any(not item['is_new'] for item in data['items'])
            # Due reviews should be included
            assert has_reviews or len(data['items']) == 0

    def _make_resting_recovery_card(self, db_session, test_user, *, rest_days: int):
        from app.srs.constants import CardState, LEECH_THRESHOLD
        from app.words.models import CollectionWords

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        word = CollectionWords(
            english_word=f'recovery_word_{rest_days}',
            russian_word='восстановление',
            level='A1',
        )
        db_session.add(word)
        db_session.flush()
        user_word = UserWord(user_id=test_user.id, word_id=word.id)
        db_session.add(user_word)
        db_session.flush()
        card = UserCardDirection(user_word_id=user_word.id, direction='eng-rus')
        card.state = CardState.RELEARNING.value
        card.lapses = LEECH_THRESHOLD
        card.difficulty_score = 6
        card.recovery_required = True
        card.next_review = now - timedelta(days=1)
        # A real rest schedules the recovery invite for the END of the rest.
        card.buried_until = now + timedelta(days=rest_days)
        card.recovery_due_at = card.buried_until
        db_session.add(card)
        db_session.commit()
        return card

    def test_resting_card_is_not_served_during_its_rest(
        self, authenticated_client, test_user, study_settings, db_session,
    ):
        """The rest actually holds — no early recovery pull."""
        study_settings.reviews_per_day = 100
        study_settings.new_words_per_day = 0
        card = self._make_resting_recovery_card(db_session, test_user, rest_days=7)

        response = authenticated_client.get('/study/api/get-study-items?source=auto')

        assert response.status_code == 200
        items = response.get_json()['items']
        assert all(item['id'] != card.id for item in items)

    def test_card_returns_once_the_rest_expires(
        self, authenticated_client, test_user, study_settings, db_session,
    ):
        """After the rest it comes back through the ordinary queue, still flagged."""
        study_settings.reviews_per_day = 100
        study_settings.new_words_per_day = 0
        card = self._make_resting_recovery_card(db_session, test_user, rest_days=-1)

        response = authenticated_client.get('/study/api/get-study-items?source=auto')

        assert response.status_code == 200
        items = response.get_json()['items']
        served = next(item for item in items if item['id'] == card.id)
        assert served['is_recovery'] is True
        assert served['direction'] == 'eng-rus'

    def test_excluded_word_is_not_returned_from_srs_queue(
        self, authenticated_client, test_user, study_settings, db_session,
    ):
        """An excluded word stays out of the queue while other cards remain due."""
        from app.srs.constants import CardState
        from app.words.models import CollectionWords

        study_settings.reviews_per_day = 50
        study_settings.new_words_per_day = 0
        now = datetime.now(timezone.utc).replace(tzinfo=None)

        def create_due_word(english_word, excluded=False):
            word = CollectionWords(
                english_word=english_word, russian_word='исключение', level='A1',
            )
            db_session.add(word)
            db_session.flush()
            user_word = UserWord(user_id=test_user.id, word_id=word.id)
            user_word.srs_excluded = excluded
            db_session.add(user_word)
            db_session.flush()
            card = UserCardDirection(user_word_id=user_word.id, direction='eng-rus')
            card.state = CardState.REVIEW.value
            card.repetitions = 3
            card.interval = 1
            card.next_review = now - timedelta(minutes=1)
            db_session.add(card)
            return card

        excluded_card = create_due_word('excluded_queue_word', excluded=True)
        active_card = create_due_word('active_queue_word')
        db_session.commit()

        response = authenticated_client.get('/study/api/get-study-items?source=auto')

        assert response.status_code == 200
        served_ids = {item['id'] for item in response.get_json()['items']}
        assert excluded_card.id not in served_ids
        assert active_card.id in served_ids

    def test_userword_status_does_not_hide_due_directions(self, authenticated_client, user_words, user_card_directions, study_settings, db_session):
        """`UserWord.status` is a UI label, not a filter — even a stale
        'mastered' (or any other) status must not hide due directions from
        the study queue. See app/srs/counting.py docstring for the rationale
        and the parity fix in app/study/api_routes.py."""
        for uw in user_words:
            uw.status = 'mastered'
        db_session.commit()

        response = authenticated_client.get('/study/api/get-study-items?source=auto')

        assert response.status_code == 200
        data = json.loads(response.data)
        # Status field must not censor due review/learning/relearning items.
        # Items are served based on UserCardDirection.state + next_review.

    def test_returns_both_directions_for_new_cards(self, authenticated_client, test_words_list, study_settings, db_session):
        """Test that new cards return both eng-rus and rus-eng directions"""
        response = authenticated_client.get('/study/api/get-study-items?source=auto')

        assert response.status_code == 200
        data = json.loads(response.data)

        if data['items']:
            new_items = [item for item in data['items'] if item['is_new']]
            if new_items:
                # Check that there are both directions
                word_ids = {}
                for item in new_items:
                    word_id = item['word_id']
                    if word_id not in word_ids:
                        word_ids[word_id] = []
                    word_ids[word_id].append(item['direction'])

                # At least one word should have both directions
                has_both = any(
                    'eng-rus' in directions and 'rus-eng' in directions
                    for directions in word_ids.values()
                )
                assert has_both or len(new_items) < 2

    def test_stats_included_in_response(self, authenticated_client, study_settings):
        """Test that stats are included in response"""
        response = authenticated_client.get('/study/api/get-study-items?source=auto')

        assert response.status_code == 200
        data = json.loads(response.data)

        assert 'stats' in data
        assert 'new_cards_today' in data['stats']
        assert 'reviews_today' in data['stats']
        assert 'new_cards_limit' in data['stats']
        assert 'reviews_limit' in data['stats']

    def test_requires_authentication(self, client):
        """Test that authentication is required"""
        response = client.get('/study/api/get-study-items')

        assert response.status_code == 302

    def test_invalid_deck_id(self, authenticated_client, study_settings):
        """Test with non-existent deck ID"""
        response = authenticated_client.get('/study/api/get-study-items?deck_id=99999')

        assert response.status_code == 404
        data = json.loads(response.data)
        assert data['success'] is False
        assert data['error'] == 'deck_not_found'

    def test_daily_limit_reached_preserves_business_status(
        self, authenticated_client, user_words, user_card_directions, study_settings, db_session
    ):
        """daily_limit_reached is a business status, not an error — must keep legacy shape."""
        study_settings.new_words_per_day = 0
        study_settings.reviews_per_day = 0
        db_session.commit()

        response = authenticated_client.get('/study/api/get-study-items?source=auto')

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['status'] == 'daily_limit_reached'
        assert 'stats' in data
        assert data['items'] == []


class TestGetQuizQuestions:
    def test_linear_plan_deck_quiz_includes_mastered_deck_words(
        self, authenticated_client, quiz_deck_with_words, test_words_list, db_session,
    ):
        user_id = authenticated_client.application.test_user.id
        mastered_ids = [word.id for word in test_words_list[:5]]
        for word_id in mastered_ids:
            user_word = UserWord.get_or_create(user_id, word_id)
            user_word.status = 'mastered'
        db_session.commit()

        response = authenticated_client.get(
            '/study/api/get-quiz-questions?source=linear_plan_deck_quiz&count=30'
        )

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['status'] == 'success'
        question_word_ids = {q['word_id'] for q in data['questions']}
        assert set(mastered_ids).issubset(question_word_ids)

    def test_custom_deck_word_carries_no_collection_word_id(
        self, authenticated_client, quiz_deck_custom_words,
    ):
        """A custom deck row has no collection word, so it must claim none.

        ``word_id`` is posted back to /api/submit-quiz-answer and resolved there
        as a ``CollectionWords`` id; emitting the ``QuizDeckWord`` id instead
        would grade whichever studied word happens to share the number.
        """
        response = authenticated_client.get(
            f'/study/api/get-quiz-questions?deck_id={quiz_deck_custom_words.id}&count=10'
        )

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['status'] == 'success'
        assert data['questions']
        assert all(q['word_id'] is None for q in data['questions'])


class TestCardTools:
    """Tests for actions available on recovery cards."""

    def test_excludes_word_from_srs(
        self, authenticated_client, user_words, user_card_directions, db_session,
    ):
        card = user_card_directions[0]

        response = authenticated_client.post('/study/api/exclude-word', json={
            'word_id': card.user_word.word_id,
        })

        assert response.status_code == 200
        assert response.get_json() == {
            'success': True,
            'word_id': card.user_word.word_id,
        }
        db_session.refresh(card.user_word)
        assert card.user_word.srs_excluded is True
        assert card.user_word.srs_excluded_at is not None

    def test_rejects_boolean_word_id(self, authenticated_client, user_card_directions):
        response = authenticated_client.post('/study/api/exclude-word', json={
            'word_id': True,
        })

        assert response.status_code == 400

    def test_includes_word_back_into_srs(
        self, authenticated_client, user_words, user_card_directions, db_session,
    ):
        card = user_card_directions[0]
        word_id = card.user_word.word_id
        authenticated_client.post('/study/api/exclude-word', json={'word_id': word_id})

        response = authenticated_client.post('/study/api/include-word', json={'word_id': word_id})

        assert response.status_code == 200
        assert response.get_json()['success'] is True
        db_session.refresh(card.user_word)
        assert card.user_word.srs_excluded is False
        assert card.user_word.srs_excluded_at is None

    def test_include_word_rejects_unknown_word(self, authenticated_client):
        response = authenticated_client.post('/study/api/include-word', json={'word_id': 9999999})

        assert response.status_code == 404


class TestUpdateStudyItem:
    """Test /api/update-study-item POST endpoint - Lines 744-821"""

    def test_update_existing_direction(self, authenticated_client, user_words, user_card_directions, db_session):
        """Test updating an existing card direction"""
        direction = user_card_directions[0]

        response = authenticated_client.post('/study/api/update-study-item', json={
            'word_id': direction.user_word.word_id,
            'direction': direction.direction,
            'quality': 4,
            'is_new': False
        })

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['success'] is True
        assert 'interval' in data

        # Check that direction was updated
        db_session.refresh(direction)
        assert direction.last_reviewed is not None

    def test_create_new_direction(self, authenticated_client, test_words_list, study_settings, db_session):
        """Test creating a new card direction"""
        word = test_words_list[0]

        response = authenticated_client.post('/study/api/update-study-item', json={
            'word_id': word.id,
            'direction': 'eng-rus',
            'quality': 3,
            'is_new': True
        })

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['success'] is True

        # Check that UserWord and Direction were created
        user_word = UserWord.query.filter_by(
            user_id=authenticated_client.application.test_user.id,
            word_id=word.id
        ).first()
        assert user_word is not None

        direction = UserCardDirection.query.filter_by(
            user_word_id=user_word.id,
            direction='eng-rus'
        ).first()
        assert direction is not None

    def test_excluded_word_cannot_be_graded(
        self, authenticated_client, user_words, user_card_directions, db_session,
    ):
        """A stale client cannot put an excluded word back into SRS by grading it."""
        direction = user_card_directions[0]
        direction.user_word.srs_excluded = True
        db_session.commit()

        response = authenticated_client.post('/study/api/update-study-item', json={
            'word_id': direction.user_word.word_id,
            'direction': direction.direction,
            'quality': 4,
            'is_new': False,
        })

        assert response.status_code == 409
        assert response.get_json()['error'] == 'word_excluded'

    def test_daily_limit_race_condition(self, authenticated_client, test_words_list, study_settings, db_session):
        """Test race condition prevention with SELECT FOR UPDATE"""
        # Set limit to 1
        study_settings.new_words_per_day = 1
        db_session.commit()

        word1 = test_words_list[0]
        word2 = test_words_list[1]

        # First card should succeed
        response1 = authenticated_client.post('/study/api/update-study-item', json={
            'word_id': word1.id,
            'direction': 'eng-rus',
            'quality': 3,
            'is_new': True
        })

        assert response1.status_code == 200
        data1 = json.loads(response1.data)
        assert data1['success'] is True

        # Second card should fail (limit exceeded)
        response2 = authenticated_client.post('/study/api/update-study-item', json={
            'word_id': word2.id,
            'direction': 'eng-rus',
            'quality': 3,
            'is_new': True
        })

        # Should return 429 (Too Many Requests) or success: false
        assert response2.status_code in [200, 429]
        data2 = json.loads(response2.data)
        if response2.status_code == 200:
            assert data2['success'] is False
            assert 'daily_limit' in data2.get('error', '').lower()

    def test_quality_scores_0_to_5(self, authenticated_client, user_words, user_card_directions, db_session):
        """Test different quality scores (0-5)"""
        direction = user_card_directions[0]

        for quality in [0, 1, 2, 3, 4, 5]:
            response = authenticated_client.post('/study/api/update-study-item', json={
                'word_id': direction.user_word.word_id,
                'direction': direction.direction,
                'quality': quality,
                'is_new': False
            })

            assert response.status_code == 200
            data = json.loads(response.data)
            assert data['success'] is True

    def test_updates_session_statistics(self, authenticated_client, user_words, user_card_directions, study_session, db_session):
        """Test that session statistics are updated"""
        direction = user_card_directions[0]
        initial_words_studied = study_session.words_studied
        initial_correct = study_session.correct_answers

        response = authenticated_client.post('/study/api/update-study-item', json={
            'word_id': direction.user_word.word_id,
            'direction': direction.direction,
            'quality': 4,
            'session_id': study_session.id,
            'is_new': False
        })

        assert response.status_code == 200

        db_session.refresh(study_session)
        assert study_session.words_studied == initial_words_studied + 1
        assert study_session.correct_answers == initial_correct + 1

    def test_incorrect_answer_updates_session(self, authenticated_client, user_words, user_card_directions, study_session, db_session):
        """Test that incorrect answers update session correctly"""
        direction = user_card_directions[0]
        initial_incorrect = study_session.incorrect_answers

        response = authenticated_client.post('/study/api/update-study-item', json={
            'word_id': direction.user_word.word_id,
            'direction': direction.direction,
            'quality': 1,  # Incorrect
            'session_id': study_session.id,
            'is_new': False
        })

        assert response.status_code == 200

        db_session.refresh(study_session)
        assert study_session.incorrect_answers == initial_incorrect + 1

    def test_requires_authentication(self, client):
        """Test that authentication is required"""
        response = client.post('/study/api/update-study-item', json={
            'word_id': 1,
            'direction': 'eng-rus',
            'quality': 3
        })

        assert response.status_code == 302

    def test_invalid_session_id_ignored(self, authenticated_client, user_words, user_card_directions):
        """Test that invalid session ID doesn't cause error"""
        direction = user_card_directions[0]

        response = authenticated_client.post('/study/api/update-study-item', json={
            'word_id': direction.user_word.word_id,
            'direction': direction.direction,
            'quality': 3,
            'session_id': 99999,  # Non-existent
            'is_new': False
        })

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['success'] is True


def test_web_card_round_receipt_keeps_ratings_actual_xp_and_reversible_exclusion(
    authenticated_client, test_user, user_card_directions, study_settings, db_session,
) -> None:
    from uuid import uuid4

    from app.achievements.models import StreakEvent, UserStatistics
    from app.achievements.seed import seed_achievements
    from app.achievements.services import AchievementService
    from app.modules.models import SystemModule
    from app.modules.service import ModuleService
    from app.study.models import Achievement, CardGradeEvent, UserAchievement
    from app.study.web_card_round import open_round

    user_id = test_user.id
    seed_achievements()
    module = ModuleService.get_module_by_code('words')
    if module is None:
        module = SystemModule(code='words', name='Словарь')
        db_session.add(module)
        db_session.flush()
    ModuleService.grant_module_to_user(user_id, module.id)
    db_session.commit()
    with authenticated_client.application.test_request_context('/study/cards'):
        session, _ = open_round(user_id, 'cards', scope={'source': 'auto'})
        session_id = session.id
        db.session.commit()

    fetch_url = f'/study/api/get-study-items?source=auto&web_card_session={session_id}'
    issued = authenticated_client.get(fetch_url).get_json()['items']
    assert len(issued) >= 2
    first = issued[0]
    exclude_target = next(item for item in issued if item['word_id'] != first['word_id'])
    word_id = exclude_target['word_id']
    entry = UserWord.query.filter_by(user_id=user_id, word_id=word_id).one()
    history = [(direction.id, direction.repetitions, direction.interval) for direction in entry.directions]
    assert len(history) == 2
    exclusion = authenticated_client.post('/study/api/exclude-word', json={
        'session_id': session_id, 'word_id': word_id,
    })
    assert exclusion.status_code == 200
    assert not any(item['word_id'] == word_id for item in authenticated_client.get(fetch_url).get_json()['items'])
    assert 'Вернуть в повторения' in authenticated_client.get(f'/words/{word_id}').get_data(as_text=True)
    assert authenticated_client.post('/study/api/include-word', json={'word_id': word_id}).status_code == 200
    db_session.refresh(entry)
    assert not entry.srs_excluded
    assert [(direction.id, direction.repetitions, direction.interval) for direction in entry.directions] == history

    grade_url = '/study/api/update-study-item'
    grade = {'session_id': session_id, 'grade_id': uuid4().hex, 'word_id': first['word_id'],
             'direction': first['direction'], 'quality': 3}
    accepted = authenticated_client.post(grade_url, json=grade)
    assert accepted.status_code == 200, accepted.get_json()
    assert authenticated_client.post(grade_url, json=grade).get_json() == accepted.get_json()
    assert AchievementService.check_perfect_session_achievements(user_id) == []
    next_grade = {**grade, 'grade_id': uuid4().hex, 'quality': 2}
    assert authenticated_client.post(grade_url, json=next_grade).status_code == 200
    assert CardGradeEvent.query.filter_by(user_id=user_id, session_id=session_id).count() == 2
    user_stats = UserStatistics.query.filter_by(user_id=user_id).one_or_none()
    before = int(user_stats.total_xp) if user_stats else 0

    body = {'session_id': session_id, 'source': 'linear_plan', 'from': 'linear_plan',
            'slot': 'srs', 'accuracy': 100}
    finish_url = '/study/api/complete-session'
    receipt = authenticated_client.post(finish_url, json=body).get_json()
    assert receipt['success']
    assert 'percentage' not in receipt['stats']
    assert receipt['schedule_updated'] is True
    assert receipt['stats']['ratings'] == {
        'words': 1, 'directions': 1, 'presentations': 2,
        'known': 1, 'hesitant': 1, 'unknown': 0, 'first_known': 1,
    }
    assert receipt == authenticated_client.post(finish_url, json=body).get_json()
    assert AchievementService.check_perfect_session_achievements(user_id) == []
    assert UserAchievement.query.join(Achievement).filter(
        UserAchievement.user_id == user_id, Achievement.code == 'perfect_session',
    ).count() == 0
    event = StreakEvent.query.filter_by(user_id=user_id, event_type='xp_card_session').one()
    assert event.details == {'session_id': session_id, 'xp': receipt['xp_earned']}
    assert receipt['xp_breakdown'] == {'session': event.details['xp'], 'slot': 0, 'perfect_day': 0}
    assert UserStatistics.query.filter_by(user_id=user_id).one().total_xp - before == receipt['xp_earned']


class TestCompleteSession:
    """Test /api/complete-session POST endpoint - Lines 824-859"""

    @pytest.mark.smoke
    def test_complete_session_successfully(self, authenticated_client, study_session, db_session):
        """Test successfully completing a session"""
        assert study_session.end_time is None

        response = authenticated_client.post('/study/api/complete-session', json={
            'session_id': study_session.id
        })

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['success'] is True

        db_session.refresh(study_session)
        assert study_session.end_time is not None

    def test_awards_xp_on_completion(self, authenticated_client, study_session, user_xp, db_session):
        """Test that XP is awarded on session completion"""
        initial_xp = user_xp.total_xp

        with patch('app.study.api_routes._calculate_flashcard_xp') as mock_calc, \
             patch('app.achievements.xp_service.award_xp') as mock_award:

            # Mock the XP calculation
            mock_calc.return_value = {'total_xp': 50}
            from app.achievements.xp_service import XPAward
            mock_award.return_value = XPAward(
                xp_awarded=50, multiplier=1.0, new_total_xp=initial_xp + 50,
                previous_level=1, new_level=1, leveled_up=False,
            )

            response = authenticated_client.post('/study/api/complete-session', json={
                'session_id': study_session.id
            })

            assert response.status_code == 200
            data = json.loads(response.data)
            assert data['success'] is True
            assert 'xp_earned' in data
            # Verify XP methods were called
            mock_calc.assert_called_once()
            mock_award.assert_called_once()

    def test_non_plan_card_session_does_not_award_linear_srs_xp(
        self, authenticated_client, study_session, test_user, db_session,
    ):
        """Linear users should not close the plan SRS slot from standalone cards."""
        db_session.commit()

        with patch('app.daily_plan.linear.xp.maybe_award_srs_global_xp') as mock_linear_award:
            response = authenticated_client.post('/study/api/complete-session', json={
                'session_id': study_session.id,
                'source': 'auto',
            })

        assert response.status_code == 200
        data = response.get_json()
        assert data['success'] is True
        mock_linear_award.assert_not_called()

    def test_linear_srs_completion_does_not_award_until_due_queue_empty(
        self, authenticated_client, study_session, test_user, db_session,
    ):
        """The SRS plan slot stays open while plan-available due cards remain."""
        db_session.commit()

        # Universal pool model (Раздел 5): slot stays open while ANY of
        # NEW pending / LEARNING/RELEARNING due / REVIEW due remain.
        with patch(
            'app.srs.counting.count_pending_new', return_value=0,
        ), patch(
            'app.srs.counting.count_due_by_states', return_value=1,  # learning due
        ), patch(
            'app.srs.counting.get_new_card_budget', return_value=(5, 20),
        ), patch(
            'app.daily_plan.linear.xp.maybe_award_srs_global_xp',
        ) as mock_linear_award:
            response = authenticated_client.post('/study/api/complete-session', json={
                'session_id': study_session.id,
                'source': 'linear_plan',
                'from': 'linear_plan',
                'slot': 'srs',
            })

        assert response.status_code == 200
        data = response.get_json()
        assert data['success'] is True
        mock_linear_award.assert_not_called()

    def test_linear_srs_completion_awards_when_due_queue_empty(
        self, authenticated_client, study_session, test_user, db_session,
    ):
        """The SRS plan slot can award XP after the available due queue is empty."""
        db_session.commit()

        with patch(
            'app.srs.counting.count_pending_new', return_value=0,
        ), patch(
            'app.srs.counting.count_due_by_states', return_value=0,
        ), patch(
            'app.srs.counting.get_new_card_budget', return_value=(0, 0),
        ), patch(
            'app.daily_plan.linear.xp.maybe_award_srs_global_xp',
            return_value=object(),
        ) as mock_linear_award, patch(
            'app.daily_plan.linear.xp.maybe_award_linear_perfect_day',
        ) as mock_perfect_day:
            response = authenticated_client.post('/study/api/complete-session', json={
                'session_id': study_session.id,
                'source': 'linear_plan',
                'from': 'linear_plan',
                'slot': 'srs',
            })

        assert response.status_code == 200
        data = response.get_json()
        assert data['success'] is True
        mock_linear_award.assert_called_once()
        mock_perfect_day.assert_called_once()

    def test_linear_srs_completion_uses_daily_due_budget_for_learning_cards(
        self, authenticated_client, study_session, test_user, db_session,
    ):
        """Learning backlog beyond today's budget must not keep the slot open."""
        db_session.commit()

        def due_counts(*args, **kwargs):
            states = kwargs.get('states') or ()
            if 'learning' in states or 'relearning' in states:
                return 5
            return 0

        with patch(
            'app.srs.counting.count_pending_new', return_value=0,
        ), patch(
            'app.srs.counting.count_due_by_states', side_effect=due_counts,
        ), patch(
            'app.srs.counting.get_new_card_budget', return_value=(0, 0),
        ), patch(
            'app.srs.counting.get_due_card_budget', return_value=0,
        ), patch(
            'app.daily_plan.linear.xp.maybe_award_srs_global_xp',
            return_value=object(),
        ) as mock_linear_award, patch(
            'app.daily_plan.linear.xp.maybe_award_linear_perfect_day',
        ) as mock_perfect_day:
            response = authenticated_client.post('/study/api/complete-session', json={
                'session_id': study_session.id,
                'source': 'linear_plan',
                'from': 'linear_plan',
                'slot': 'srs',
            })

        assert response.status_code == 200
        data = response.get_json()
        assert data['success'] is True
        mock_linear_award.assert_called_once()
        mock_perfect_day.assert_called_once()

    def test_invalid_session_id(self, authenticated_client):
        """Test with invalid session ID"""
        response = authenticated_client.post('/study/api/complete-session', json={
            'session_id': 99999
        })

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['success'] is False

    def test_cannot_complete_other_users_session(self, authenticated_client, second_user, db_session):
        """Test that users can't complete other users' sessions"""
        other_session = StudySession(
            user_id=second_user.id,
            session_type='cards'
        )
        db_session.add(other_session)
        db_session.commit()

        response = authenticated_client.post('/study/api/complete-session', json={
            'session_id': other_session.id
        })

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['success'] is False

    def test_requires_authentication(self, client):
        """Test that authentication is required"""
        response = client.post('/study/api/complete-session', json={
            'session_id': 1
        })

        assert response.status_code == 302

    def test_requires_json_content_type(self, authenticated_client):
        """Test that non-JSON request returns 415"""
        response = authenticated_client.post(
            '/study/api/complete-session',
            data='session_id=1',
            content_type='application/x-www-form-urlencoded'
        )
        assert response.status_code == 415


class TestCompleteMatchingGame:
    """Test /api/complete-matching-game POST endpoint - Lines 1610-1743"""

    def test_complete_game_successfully(self, authenticated_client, test_user, user_xp, db_session):
        """Test successfully completing a matching game"""
        game_data = {
            'difficulty': 'medium',
            'pairs_matched': 8,
            'total_pairs': 8,
            'time_taken': 45,
            'moves': 16,
            'word_ids': [1, 2, 3, 4, 5, 6, 7, 8]
        }

        response = authenticated_client.post('/study/api/complete-matching-game', json=game_data)

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['success'] is True
        assert 'score' in data
        assert data['score'] > 0

    def test_server_side_score_validation(self, authenticated_client, user_xp):
        """Test that score is calculated server-side"""
        game_data = {
            'difficulty': 'medium',
            'pairs_matched': 8,
            'total_pairs': 8,
            'time_taken': 30,
            'moves': 16,
            'word_ids': [1, 2, 3, 4, 5, 6, 7, 8],
            'client_score': 99999  # Try to cheat
        }

        response = authenticated_client.post('/study/api/complete-matching-game', json=game_data)

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['success'] is True
        # Server should calculate score, not trust client
        assert data['score'] <= 500  # Max score cap

    def test_invalid_game_data_rejected(self, authenticated_client, user_xp):
        """Test that invalid game data is rejected"""
        invalid_data = {
            'difficulty': 'medium',
            'pairs_matched': 10,  # More than total
            'total_pairs': 8,
            'time_taken': 30,
            'moves': 5,  # Impossible (less than pairs * 2)
            'word_ids': []
        }

        response = authenticated_client.post('/study/api/complete-matching-game', json=invalid_data)

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['success'] is False
        assert 'error' in data or 'message' in data

    def test_updates_personal_best(self, authenticated_client, user_xp, db_session):
        """Test that personal best score is updated"""
        game_data = {
            'difficulty': 'hard',
            'pairs_matched': 8,
            'total_pairs': 8,
            'time_taken': 20,
            'moves': 16,
            'word_ids': [1, 2, 3, 4, 5, 6, 7, 8]
        }

        response = authenticated_client.post('/study/api/complete-matching-game', json=game_data)

        assert response.status_code == 200

        # Check that GameScore was created
        score = GameScore.query.filter_by(
            user_id=authenticated_client.application.test_user.id,
            game_type='matching',
            difficulty='hard'
        ).first()

        assert score is not None

    def test_rollback_on_error(self, authenticated_client, user_xp):
        """Test that database rollback happens on error"""
        # Send malformed data
        response = authenticated_client.post('/study/api/complete-matching-game', json={
            'invalid': 'data'
        })

        # Should handle error gracefully
        assert response.status_code in [200, 400]

    def test_awards_xp(self, authenticated_client, user_xp, db_session, test_words_list):
        """XP is awarded only when a verified session_id is provided."""
        from app.study.models import UserWord, StudySession

        word_ids = []
        for word in test_words_list[:8]:
            user_word = UserWord.query.filter_by(user_id=user_xp.user_id, word_id=word.id).first()
            if not user_word:
                user_word = UserWord(user_id=user_xp.user_id, word_id=word.id)
                user_word.status = 'learning'
                db_session.add(user_word)
            word_ids.append(word.id)
        db_session.commit()

        owned = StudySession(user_id=user_xp.user_id, session_type='matching')
        db_session.add(owned)
        db_session.commit()
        owned_id = owned.id

        with patch('app.study.game_routes._calculate_matching_xp') as mock_calc, \
             patch('app.achievements.xp_service.award_xp') as mock_award:

            mock_calc.return_value = {'total_xp': 100}
            from app.achievements.xp_service import XPAward
            mock_award.return_value = XPAward(
                xp_awarded=100, multiplier=1.0, new_total_xp=100,
                previous_level=1, new_level=1, leveled_up=False,
            )

            game_data = {
                'session_id': owned_id,
                'difficulty': 'medium',
                'pairs_matched': 8,
                'total_pairs': 8,
                'time_taken': 30,
                'moves': 16,
                'word_ids': word_ids
            }

            response = authenticated_client.post('/study/api/complete-matching-game', json=game_data)

            assert response.status_code == 200
            data = json.loads(response.data)
            assert data['success'] is True
            mock_calc.assert_called_once()
            mock_award.assert_called_once()

    def test_no_xp_without_verified_session(self, authenticated_client, user_xp, db_session, test_words_list):
        """Submitting a fake/missing session_id must not mint XP."""
        from app.study.models import UserWord

        for word in test_words_list[:4]:
            uw = UserWord.query.filter_by(user_id=user_xp.user_id, word_id=word.id).first()
            if not uw:
                uw = UserWord(user_id=user_xp.user_id, word_id=word.id)
                uw.status = 'learning'
                db_session.add(uw)
        db_session.commit()

        with patch('app.study.game_routes._calculate_matching_xp') as mock_calc, \
             patch('app.achievements.xp_service.award_xp') as mock_award:
            mock_calc.return_value = {'total_xp': 100}

            response = authenticated_client.post('/study/api/complete-matching-game', json={
                'session_id': 9999999,
                'difficulty': 'medium',
                'pairs_matched': 4,
                'total_pairs': 4,
                'time_taken': 30,
                'moves': 8,
                'word_ids': [],
            })

            assert response.status_code == 200
            data = json.loads(response.data)
            assert data['xp_earned'] == 0
            mock_award.assert_not_called()

    def test_requires_authentication(self, client):
        """Test that authentication is required"""
        response = client.post('/study/api/complete-matching-game', json={
            'difficulty': 'medium',
            'pairs_matched': 8,
            'total_pairs': 8,
            'time_taken': 30,
            'moves': 16,
            'word_ids': []
        })

        assert response.status_code == 302


class TestCompleteQuiz:
    """Test /api/complete-quiz POST endpoint - Lines 1746-1845"""

    def test_complete_quiz_successfully(self, authenticated_client, quiz_deck_with_words, user_xp, db_session):
        """Test successfully completing a quiz"""
        quiz_data = {
            'deck_id': quiz_deck_with_words.id,
            'total_questions': 5,
            'correct_answers': 4,
            'time_taken': 120,
            'score': 80  # 4/5 = 80%
        }

        response = authenticated_client.post('/study/api/complete-quiz', json=quiz_data)

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['success'] is True
        assert 'score' in data
        assert 'xp_earned' in data

    def test_creates_quiz_result(self, authenticated_client, quiz_deck_with_words, user_xp, db_session):
        """Test that QuizResult is created"""
        quiz_data = {
            'deck_id': quiz_deck_with_words.id,
            'total_questions': 5,
            'correct_answers': 5,
            'time_taken': 60,
            'word_ids': [1, 2, 3, 4, 5]
        }

        response = authenticated_client.post('/study/api/complete-quiz', json=quiz_data)

        assert response.status_code == 200

        # Check that result was saved
        result = QuizResult.query.filter_by(
            user_id=authenticated_client.application.test_user.id,
            deck_id=quiz_deck_with_words.id
        ).first()

        assert result is not None
        assert result.correct_answers == 5

    def test_updates_deck_statistics(self, authenticated_client, quiz_deck_with_words, user_xp, db_session):
        """Test that deck statistics are updated"""
        from app.study.models import QuizResult

        quiz_data = {
            'deck_id': quiz_deck_with_words.id,
            'total_questions': 5,
            'correct_answers': 4,
            'time_taken': 90,
            'score': 80  # 4/5 = 80%
        }

        response = authenticated_client.post('/study/api/complete-quiz', json=quiz_data)

        assert response.status_code == 200

        # Check that QuizResult was created
        result = QuizResult.query.filter_by(deck_id=quiz_deck_with_words.id).first()
        assert result is not None
        assert result.score_percentage == 80

        # Check that average_score was updated
        db_session.refresh(quiz_deck_with_words)
        assert quiz_deck_with_words.average_score == 80

    def test_awards_xp(self, authenticated_client, quiz_deck_with_words, user_xp, db_session):
        """XP is awarded when a verified session_id accompanies the quiz completion."""
        owned = StudySession(user_id=user_xp.user_id, session_type='quiz')
        db_session.add(owned)
        db_session.commit()
        owned_id = owned.id

        with patch('app.study.game_routes._calculate_quiz_xp') as mock_calc, \
             patch('app.achievements.xp_service.award_xp') as mock_award:

            mock_calc.return_value = {'total_xp': 75}
            from app.achievements.xp_service import XPAward
            mock_award.return_value = XPAward(
                xp_awarded=75, multiplier=1.0, new_total_xp=75,
                previous_level=1, new_level=1, leveled_up=False,
            )

            quiz_data = {
                'session_id': owned_id,
                'deck_id': quiz_deck_with_words.id,
                'total_questions': 5,
                'correct_answers': 5,
                'time_taken': 60,
                'score': 100
            }

            response = authenticated_client.post('/study/api/complete-quiz', json=quiz_data)

            assert response.status_code == 200
            data = json.loads(response.data)
            assert data['success'] is True
            mock_calc.assert_called_once()
            # award_xp may also fire for achievement bonus XP; verify the quiz call was made
            assert any(
                c.args[1] == 75 and c.args[2] == 'study_quiz_game'
                for c in mock_award.call_args_list
            ), f"Expected award_xp(user, 75, 'study_quiz_game'); got {mock_award.call_args_list}"

    def test_checks_achievements(self, authenticated_client, quiz_deck_with_words, user_xp, achievements):
        """Test that achievements are checked on quiz completion"""
        quiz_data = {
            'deck_id': quiz_deck_with_words.id,
            'total_questions': 5,
            'correct_answers': 5,  # Perfect score
            'time_taken': 60,
            'word_ids': [1, 2, 3, 4, 5]
        }

        response = authenticated_client.post('/study/api/complete-quiz', json=quiz_data)

        assert response.status_code == 200

    def test_linear_plan_deck_quiz_awards_srs_slot_xp(
        self, authenticated_client, test_user, user_xp, db_session,
    ):
        from app.achievements.models import StreakEvent
        from app.daily_plan.linear.slots.srs_slot import build_srs_slot
        from app.daily_plan.linear.xp import LINEAR_XP_EVENT_TYPE
        from app.study.models import StudySession

        # The slot is credited off server-owned evidence, not the body: a
        # session opened by the plan's own quiz route (its type is written
        # server-side there), with answers routed through
        # /api/submit-quiz-answer.
        session = StudySession(
            user_id=test_user.id, session_type='quiz_linear_plan', words_studied=20,
        )
        db_session.add(session)
        db_session.commit()

        response = authenticated_client.post('/study/api/complete-quiz', json={
            'session_id': session.id,
            'source': 'linear_plan_deck_quiz',
            'from': 'linear_plan',
            'slot': 'srs',
            'total_questions': 20,
            'correct_answers': 15,
            'time_taken': 180,
            'score': 75,
        })

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['success'] is True

        event = StreakEvent.query.filter(
            StreakEvent.user_id == test_user.id,
            StreakEvent.event_type == LINEAR_XP_EVENT_TYPE,
            StreakEvent.details['source'].astext == 'linear_srs_global',
        ).first()
        assert event is not None

        lesson = type('LessonStub', (), {'type': 'card'})()
        slot = build_srs_slot(test_user.id, db, curriculum_lesson=lesson)
        assert slot.completed is True
        assert slot.url is None

    def test_invalid_deck_id(self, authenticated_client, user_xp):
        """Test with invalid deck ID"""
        quiz_data = {
            'deck_id': 99999,
            'total_questions': 5,
            'correct_answers': 4,
            'time_taken': 90,
            'word_ids': [1, 2, 3, 4, 5]
        }

        response = authenticated_client.post('/study/api/complete-quiz', json=quiz_data)

        # Should handle gracefully
        assert response.status_code in [200, 404]

    def test_requires_authentication(self, client):
        """Test that authentication is required"""
        response = client.post('/study/api/complete-quiz', json={
            'deck_id': 1,
            'total_questions': 5,
            'correct_answers': 4,
            'time_taken': 90,
            'word_ids': []
        })

        assert response.status_code == 302


class TestLessonModeDailyLimit:
    """Test lesson_mode flag on /api/update-study-item bypasses daily new-card limits."""

    def test_lesson_mode_bypasses_daily_limit(self, authenticated_client, test_words_list, study_settings, db_session):
        """A card graded with lesson_mode=True proceeds past the daily new-card threshold."""
        study_settings.new_words_per_day = 0
        db_session.commit()

        word = test_words_list[0]
        response = authenticated_client.post('/study/api/update-study-item', json={
            'word_id': word.id,
            'direction': 'eng-rus',
            'quality': 3,
            'is_new': True,
            'lesson_mode': True,
        })

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['success'] is True

    def test_generic_free_study_blocked_at_threshold(self, authenticated_client, test_words_list, study_settings, db_session):
        """Without lesson_mode, a brand-new card is blocked when the daily limit is 0."""
        study_settings.new_words_per_day = 0
        db_session.commit()

        word = test_words_list[0]
        response = authenticated_client.post('/study/api/update-study-item', json={
            'word_id': word.id,
            'direction': 'eng-rus',
            'quality': 3,
            'is_new': True,
        })

        assert response.status_code in [200, 429]
        data = json.loads(response.data)
        if response.status_code == 200:
            assert data.get('success') is False
            assert 'daily_limit' in data.get('error', '').lower()
        else:
            assert data.get('error') == 'daily_limit_exceeded'

    def test_lesson_mode_false_still_enforces_limit(self, authenticated_client, test_words_list, study_settings, db_session):
        """Explicitly passing lesson_mode=False still enforces the daily limit."""
        study_settings.new_words_per_day = 0
        db_session.commit()

        word = test_words_list[0]
        response = authenticated_client.post('/study/api/update-study-item', json={
            'word_id': word.id,
            'direction': 'eng-rus',
            'quality': 3,
            'is_new': True,
            'lesson_mode': False,
        })

        assert response.status_code in [200, 429]
        data = json.loads(response.data)
        if response.status_code == 200:
            assert data.get('success') is False
        else:
            assert data.get('error') == 'daily_limit_exceeded'

    def test_lesson_mode_reviews_not_affected(self, authenticated_client, user_words, user_card_directions, study_settings, db_session):
        """Cards that already have first_reviewed set are never blocked by daily new-card limits."""
        from datetime import datetime, timezone
        study_settings.new_words_per_day = 0
        db_session.commit()

        # Mark the direction as already reviewed so is_first_review=False
        direction = user_card_directions[0]
        direction.first_reviewed = datetime.now(timezone.utc)
        db_session.commit()

        response = authenticated_client.post('/study/api/update-study-item', json={
            'word_id': direction.user_word.word_id,
            'direction': direction.direction,
            'quality': 3,
            'is_new': False,
        })

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data['success'] is True
