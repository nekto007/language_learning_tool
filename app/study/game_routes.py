import logging
import random
from datetime import datetime, timezone

from flask import abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError, OperationalError

from app.modules.decorators import module_required
from app.srs.constants import DIRECTION_ENG_RUS, DIRECTION_RUS_ENG
from app.study.blueprint import get_audio_url_for_word, study
from app.study.models import GameScore, StudySession, StudySettings, UserCardDirection, UserWord
from app.study.services import DeckService, QuizService, SessionService, StatsService
from app.utils.db import db
from app.utils.db_utils import not_blank
from app.words.models import CollectionWords

logger = logging.getLogger(__name__)


def _studied_word_ids_subquery(user_id: int):
    """Word ids the user is actively studying and that may be served right now.

    Games used to pick their pool from ``UserWord.status``, which is a lagging
    label and carries neither the exclusion nor the rest rule — so a word the
    user had excluded, or one resting after repeated failures, still turned up
    in the quiz and the matching game. Select on the authoritative direction
    state instead, behind the shared visibility filter.
    """
    from app.srs.constants import CardState
    from app.srs.visibility import not_buried_filter, srs_scope_filter

    return (
        db.session.query(UserWord.word_id)
        .join(UserCardDirection, UserCardDirection.user_word_id == UserWord.id)
        .filter(
            srs_scope_filter(user_id),
            not_buried_filter(),
            UserCardDirection.state.in_((
                CardState.LEARNING.value,
                CardState.RELEARNING.value,
                CardState.REVIEW.value,
            )),
        )
    )


# ============ Game XP / achievement helpers (inlined from former XPService) ============

_XP_PER_CORRECT_ANSWER = 10
_XP_STREAK_BONUS = 5  # Per correct answer when streak >= 5
_XP_QUIZ_COMPLETION = 20
_XP_MATCHING_COMPLETION = 25
_XP_MATCHING_PERFECT = 15  # Bonus for 100% accuracy


def _calculate_quiz_xp(correct_answers, total_questions, time_taken, has_streak=False):
    """Quiz XP breakdown. Returns dict with base_xp, streak_bonus, completion_bonus, total_xp."""
    if total_questions == 0:
        return {'base_xp': 0, 'streak_bonus': 0, 'completion_bonus': 0, 'total_xp': 0}

    base_xp = correct_answers * _XP_PER_CORRECT_ANSWER
    streak_bonus = (_XP_STREAK_BONUS * correct_answers) if has_streak else 0
    completion_bonus = _XP_QUIZ_COMPLETION
    return {
        'base_xp': base_xp,
        'streak_bonus': streak_bonus,
        'completion_bonus': completion_bonus,
        'total_xp': base_xp + streak_bonus + completion_bonus,
    }


def _calculate_matching_xp(score, total_pairs):
    """Matching game XP. score is percentage 0-100."""
    base_xp = _XP_MATCHING_COMPLETION
    perfect_bonus = _XP_MATCHING_PERFECT if score == 100 else 0
    return {
        'base_xp': base_xp,
        'perfect_bonus': perfect_bonus,
        'total_xp': base_xp + perfect_bonus,
    }


def _check_quiz_achievements(user_id, quiz_data):
    """Check and grant quiz-related achievements. Returns list of newly earned Achievement rows."""
    from app.achievements.services import grant_achievement
    from app.achievements.xp_service import award_xp as _award_xp_unified
    from app.study.models import Achievement, QuizResult, UserAchievement

    newly_earned = []

    existing_codes = set(
        ach.achievement.code
        for ach in UserAchievement.query
            .join(Achievement)
            .filter(UserAchievement.user_id == user_id)
            .all()
    )

    def _grant(code):
        achievement = Achievement.query.filter_by(code=code).first()
        if not achievement:
            return None
        _, is_new = grant_achievement(user_id, achievement.id)
        if not is_new:
            return None
        if achievement.xp_reward > 0:
            _award_xp_unified(user_id, achievement.xp_reward, f'achievement:{code}')
        db.session.commit()
        return achievement

    if 'first_quiz' not in existing_codes:
        if QuizResult.query.filter_by(user_id=user_id).count() == 1:
            newly_earned.append(_grant('first_quiz'))

    if 'perfect_score' not in existing_codes and quiz_data.get('score') == 100:
        newly_earned.append(_grant('perfect_score'))

    if 'perfect_quiz' not in existing_codes and quiz_data.get('score') == 100:
        newly_earned.append(_grant('perfect_quiz'))

    if 'speed_demon' not in existing_codes:
        if quiz_data.get('total_questions', 0) >= 10 and quiz_data.get('time_taken', 999) <= 120:
            newly_earned.append(_grant('speed_demon'))

    if 'quiz_streak_5' not in existing_codes and quiz_data.get('has_streak'):
        newly_earned.append(_grant('quiz_streak_5'))

    if 'high_score_90' not in existing_codes:
        if quiz_data.get('score', 0) >= 90 and quiz_data.get('total_questions', 0) >= 10:
            newly_earned.append(_grant('high_score_90'))

    if 'quiz_master_10' not in existing_codes:
        if QuizResult.query.filter_by(user_id=user_id).count() >= 10:
            newly_earned.append(_grant('quiz_master_10'))

    if 'quiz_master_50' not in existing_codes:
        if QuizResult.query.filter_by(user_id=user_id).count() >= 50:
            newly_earned.append(_grant('quiz_master_50'))

    now = datetime.now(timezone.utc)
    if 'early_bird' not in existing_codes and now.hour < 8:
        newly_earned.append(_grant('early_bird'))

    if 'night_owl' not in existing_codes and now.hour >= 23:
        newly_earned.append(_grant('night_owl'))

    return newly_earned


LINEAR_PLAN_DECK_QUIZ_SOURCE = 'linear_plan_deck_quiz'
LINEAR_PLAN_DECK_QUIZ_DEFAULT_LIMIT = 30
LINEAR_PLAN_DECK_QUIZ_MAX_LIMIT = 30

WORD_SET_QUIZ_SOURCE = 'word_set'
WORD_SET_QUIZ_DEFAULT_LIMIT = 20

# Session types that count as "a quiz was played". Every quiz variant that the
# server has to tell apart later gets its own type, because the type is the one
# thing the client cannot choose: the themed set quiz must not advance SRS
# scheduling, and the daily-plan deck quiz is the only entry point allowed to
# close the plan's SRS slot. Anything reading "was this a quiz session" must
# consult this tuple rather than compare against the bare 'quiz' string, or
# those variants silently lose their XP.
QUIZ_SESSION_TYPE = 'quiz'
LINEAR_PLAN_QUIZ_SESSION_TYPE = 'quiz_linear_plan'
WORD_SET_QUIZ_SESSION_TYPE = 'quiz_word_set'
QUIZ_SESSION_TYPES = (
    QUIZ_SESSION_TYPE,
    LINEAR_PLAN_QUIZ_SESSION_TYPE,
    WORD_SET_QUIZ_SESSION_TYPE,
)


@study.route('/quiz')
@login_required
@module_required('study')
def quiz():
    my_decks = DeckService.get_user_decks(current_user.id, include_public=False)

    from app.study.models import QuizDeck
    public_decks = QuizDeck.query.filter(
        QuizDeck.is_public == True,
        QuizDeck.user_id != current_user.id
    ).order_by(QuizDeck.times_played.desc()).limit(10).all()

    return render_template(
        'study/quiz_deck_select.html',
        my_decks=my_decks,
        public_decks=public_decks
    )


@study.route('/quiz/auto')
@login_required
@module_required('study')
def quiz_auto():
    settings = StudySettings.get_settings(current_user.id)
    word_limit = request.args.get('limit', type=int)
    session = SessionService.start_session(current_user.id, 'quiz')

    return render_template(
        'study/quiz.html',
        session_id=session.id,
        settings=settings,
        word_source='auto',
        deck_id=None,
        word_limit=word_limit
    )


@study.route('/quiz/linear-plan')
@login_required
@module_required('study')
def quiz_linear_plan():
    from app.daily_plan.linear.lesson_context import build_lesson_context
    from app.utils.db import db as _db

    settings = StudySettings.get_settings(current_user.id)
    word_limit = request.args.get(
        'limit',
        default=LINEAR_PLAN_DECK_QUIZ_DEFAULT_LIMIT,
        type=int,
    )
    word_limit = min(
        max(word_limit or LINEAR_PLAN_DECK_QUIZ_DEFAULT_LIMIT, 1),
        LINEAR_PLAN_DECK_QUIZ_MAX_LIMIT,
    )
    # Own session type, not the generic 'quiz': this route is the only entry
    # point the daily plan links to, so the type is the server's own record
    # that the run really started from the plan's SRS slot. /quiz/auto and
    # /quiz/deck/<id> open generic sessions, and completion only trusts this
    # row — otherwise any owned quiz session could be relabelled
    # `source=linear_plan_deck_quiz` at completion time and close the slot.
    session = SessionService.start_session(
        current_user.id, LINEAR_PLAN_QUIZ_SESSION_TYPE,
    )

    # Bug #4: deck-quiz invoked from the daily-plan SRS slot — the
    # completion screen must show the same dashboard / next-slot CTAs
    # the lesson pages use, instead of bare «Назад».
    daily_plan_ctx = build_lesson_context(
        current_user.id, _db,
        from_param='linear_plan',
        slot_param='srs',
    )

    return render_template(
        'study/quiz.html',
        session_id=session.id,
        settings=settings,
        word_source=LINEAR_PLAN_DECK_QUIZ_SOURCE,
        deck_id=None,
        deck_title='Квиз по словам из колод',
        word_limit=word_limit,
        daily_plan_ctx=daily_plan_ctx,
    )


@study.route('/quiz/deck/<int:deck_id>')
@login_required
@module_required('study')
def quiz_deck(deck_id):
    from app.study.models import QuizDeck

    deck = QuizDeck.query.get_or_404(deck_id)

    if not deck.is_public and deck.user_id != current_user.id:
        flash('У вас нет доступа к этой колоде', 'danger')
        return redirect(url_for('study.quiz'))

    if deck.word_count == 0:
        flash('В колоде нет слов', 'warning')
        return redirect(url_for('study.quiz'))

    reader_card = request.args.get('reader_card')
    reader_return = None
    if reader_card:
        from app.api.native_reader import _context_key, reader_quiz_card
        word, _ = reader_quiz_card(reader_card, deck.id)
        context_id = request.args.get('reader_context')
        if context_id and not any(_context_key(context) == context_id for context in word['contexts']):
            abort(404)
        reader_return = url_for(
            'reader_words.open_context', word_id=reader_card, context_id=context_id,
            plan=request.args.get('reader_plan'), back=request.args.get('reader_back'),
        ) if context_id else url_for('reader_words.collection')

    settings = StudySettings.get_settings(current_user.id)
    word_limit = request.args.get('limit', type=int)

    session = SessionService.start_session(current_user.id, 'quiz')

    deck.times_played += 1
    db.session.commit()

    return render_template(
        'study/quiz.html',
        session_id=session.id,
        settings=settings,
        word_source='deck',
        deck_id=deck_id,
        deck_title=deck.title,
        word_limit=word_limit, reader_card=reader_card, reader_return=reader_return
    )


@study.route('/quiz/set/<slug>')
@login_required
@module_required('study')
def quiz_word_set(slug):
    """Themed quiz over one curated set.

    The session is opened with its own type so ``submit_quiz_answer`` can tell
    server-side that this run must not advance SRS scheduling — a learner
    testing themselves on «Цвета» should not thereby schedule review cards for
    words they never chose to study. It also carries ``word_set_id`` so the
    result lands on the set the run actually started from.
    """
    from app.study.models import LIVING_ENGLISH_COURSE
    from app.study.services import WordSetService
    from app.study.services.word_set_service import localized_set, set_locales_for
    from app.study.word_set_routes import learner_visible_set

    # A «Живой английский» set opens only from today's plan (or after it was
    # finished today) — the same gate as its detail page.
    word_set = learner_visible_set(slug)
    if word_set is None:
        abort(404)

    locales = set_locales_for(word_set, current_user.id)
    words = WordSetService.get_words(word_set.id, locales)
    if not words:
        flash('В этом наборе пока нет слов', 'warning')
        return redirect(url_for('study.word_sets'))
    title = localized_set(word_set, locales).name or word_set.name

    settings = StudySettings.get_settings(current_user.id)
    # The set id is pinned to the session here: completion reads it back from
    # the row instead of believing the slug the client posts, so a run started
    # on one set cannot be filed under another.
    session = SessionService.start_session(
        current_user.id, WORD_SET_QUIZ_SESSION_TYPE, word_set_id=word_set.id,
    )

    return render_template(
        'study/quiz.html',
        session_id=session.id,
        settings=settings,
        word_source=WORD_SET_QUIZ_SOURCE,
        deck_id=None,
        set_slug=word_set.slug,
        deck_title=title,
        word_limit=min(len(words), WORD_SET_QUIZ_DEFAULT_LIMIT),
        # The detail page of a Living English set is not browsable, so the
        # result screen carries «добавить фразы в изучение» itself.
        add_to_study_url=(
            url_for('study.add_word_set', slug=word_set.slug)
            if word_set.course == LIVING_ENGLISH_COURSE else None
        ),
    )


@study.route('/quiz/shared/<code>')
def quiz_deck_shared(code):
    from flask import abort

    from app.study.models import QuizDeck, QuizDeckWord
    from app.words.models import CollectionWords

    deck = QuizDeck.query.filter_by(share_code=code, is_public=True).first()
    if not deck:
        abort(404)

    if current_user.is_authenticated:
        return redirect(url_for('study.quiz_deck', deck_id=deck.id))

    word_count = deck.words.count()
    preview_words = (
        db.session.query(CollectionWords)
        .join(QuizDeckWord, QuizDeckWord.word_id == CollectionWords.id)
        .filter(QuizDeckWord.deck_id == deck.id)
        .limit(5)
        .all()
    )

    deck_level = None
    if preview_words:
        levels = [w.level for w in preview_words if w.level]
        if levels:
            deck_level = max(set(levels), key=levels.count)

    meta_description = f'Quiz: {deck.title} — {word_count} слов'
    if deck_level:
        meta_description += f', уровень {deck_level}'

    return render_template(
        'study/quiz_shared_public.html',
        deck=deck,
        word_count=word_count,
        preview_words=preview_words,
        deck_level=deck_level,
        meta_description=meta_description,
    )


@study.route('/matching')
@login_required
@module_required('study')
def matching():
    settings = StudySettings.get_settings(current_user.id)
    session = SessionService.start_session(current_user.id, 'matching')

    return render_template(
        'study/matching.html',
        session_id=session.id,
        settings=settings,
        word_source='auto'
    )


@study.route('/leaderboard')
@login_required
def leaderboard():
    from app.curriculum.cache import cache

    cache_key_xp = 'leaderboard_xp_top100'
    cache_key_ach = 'leaderboard_achievements_top100'

    top_xp_users = cache.get(cache_key_xp)
    if not top_xp_users:
        top_xp_users = StatsService.get_xp_leaderboard(limit=100)
        cache.set(cache_key_xp, top_xp_users, timeout=300)

    top_achievement_users = cache.get(cache_key_ach)
    if not top_achievement_users:
        top_achievement_users = StatsService.get_achievement_leaderboard(limit=100)
        cache.set(cache_key_ach, top_achievement_users, timeout=300)

    current_user_xp_rank = StatsService.get_user_xp_rank(current_user.id)
    current_user_achievement_rank = StatsService.get_user_achievement_rank(current_user.id)

    return render_template(
        'study/leaderboard.html',
        top_xp_users=top_xp_users,
        top_achievement_users=top_achievement_users,
        current_user_xp_rank=current_user_xp_rank,
        current_user_achievement_rank=current_user_achievement_rank
    )


@study.route('/achievements')
@login_required
def achievements():
    data = StatsService.get_achievements_by_category(current_user.id)

    from app.study.models import Achievement
    total_xp_available = sum(
        ach.xp_reward for ach in Achievement.query.all()
    )

    from app.achievements.certificates import get_completed_levels
    try:
        level_certificates = get_completed_levels(current_user.id)
    except Exception:
        logger.exception("level certificates failed for user %s", current_user.id)
        level_certificates = []

    return render_template(
        'study/achievements.html',
        achievements_by_category=data['by_category'],
        total_achievements=data['total_achievements'],
        earned_count=data['earned_count'],
        total_xp_available=total_xp_available,
        earned_xp=data['total_xp_earned'],
        level_certificates=level_certificates,
    )


# ============ Game API Endpoints ============


@study.route('/api/get-quiz-questions', methods=['GET'])
@login_required
def get_quiz_questions():
    from app.study.models import QuizDeck, QuizDeckWord

    source = request.args.get('source', 'auto')
    requested_count = request.args.get('count', type=int)
    if source == WORD_SET_QUIZ_SOURCE:
        question_count = min(max(requested_count or WORD_SET_QUIZ_DEFAULT_LIMIT, 1), 200)
    elif source == LINEAR_PLAN_DECK_QUIZ_SOURCE:
        question_count = min(
            max(requested_count or LINEAR_PLAN_DECK_QUIZ_DEFAULT_LIMIT, 1),
            LINEAR_PLAN_DECK_QUIZ_MAX_LIMIT,
        )
    else:
        question_count = min(max(requested_count or 20, 1), 200)
    deck_id = request.args.get('deck_id', type=int)
    reader_card = request.args.get('reader_card')
    if reader_card and (source != 'deck' or not deck_id):
        abort(400)

    words = []
    distractor_pool = None
    usage_notes: dict = {}
    quiz_locale = None
    fallback_distractors = True

    class DeckWordAdapter:
        """Presents a deck row to the quiz generator as if it were a word.

        ``id`` must stay a ``CollectionWords`` id or nothing: the generator
        serialises it as the question's ``word_id``, quiz.html posts it back to
        /api/submit-quiz-answer, and grading resolves it there as a collection
        word. A custom deck entry has no collection word, and ``QuizDeckWord``
        ids come from their own sequence — reusing one would grade whichever
        studied word happens to share the number.
        """

        def __init__(self, deck_word: QuizDeckWord, reader_word: dict | None = None) -> None:
            self.id = None
            self.english_word = reader_word["english"] if reader_word is not None else deck_word.english_word
            self.russian_word = reader_word["translation"] if reader_word is not None else deck_word.russian_word
            self.get_download = 0
            self.listening = None
            if deck_word.word_id and deck_word.word:
                self.id = deck_word.word_id
                self.get_download = deck_word.word.get_download
                self.listening = deck_word.word.listening

    if source == WORD_SET_QUIZ_SOURCE:
        from app.study.services import WordSetService
        from app.study.services.word_set_service import RUSSIAN_CHAIN, set_locales_for
        from app.study.word_set_routes import learner_visible_set

        word_set = learner_visible_set(request.args.get('set', ''))
        if word_set is None:
            return jsonify({
                'status': 'error',
                'message': 'Word set not found',
                'questions': []
            }), 404

        locales = set_locales_for(word_set, current_user.id)
        if locales != RUSSIAN_CHAIN:
            # Answers, wrong options and labels all in the learner's language.
            quiz_locale = locales[0] if locales else None
            fallback_distractors = False
        set_words = WordSetService.get_words(word_set.id, locales)
        if not set_words:
            return jsonify({
                'status': 'error',
                'message': 'No words in set',
                'questions': []
            })

        # The whole set feeds the distractors even when only a slice becomes
        # questions — a «Цвета» question must be able to offer any colour as a
        # wrong option, not only the handful that got sampled.
        distractor_pool = set_words
        # Phrase sets («Живой английский») carry a usage note per entry; the
        # quiz shows it under the verdict. Ordinary sets return {} here.
        usage_notes = WordSetService.get_entry_notes(word_set.id, locales)
        words = (
            random.sample(set_words, question_count)
            if len(set_words) > question_count
            else list(set_words)
        )

    elif deck_id:
        deck = QuizDeck.query.get_or_404(deck_id)

        if not deck.is_public and deck.user_id != current_user.id:
            return jsonify({
                'status': 'error',
                'message': 'Access denied',
                'questions': []
            }), 403

        deck_words_query = deck.words.order_by(QuizDeckWord.order_index)
        reader_word = None
        if reader_card:
            from app.api.native_reader import reader_quiz_card
            reader_word, entry_id = reader_quiz_card(reader_card, deck.id)
            deck_words_query = deck_words_query.filter(QuizDeckWord.id == entry_id)
        deck_words = deck_words_query.all()

        if not deck_words:
            return jsonify({
                'status': 'error',
                'message': 'No words in deck',
                'questions': []
            })

        words = [DeckWordAdapter(dw, reader_word) for dw in deck_words]

        if len(words) > question_count:
            words = random.sample(words, question_count)

    elif source == LINEAR_PLAN_DECK_QUIZ_SOURCE:
        # Same ``not_blank`` rule as ``_count_user_deck_quiz_words``, which
        # decided this quiz was worth offering: a raw ``!= ''`` here would
        # admit tab-only words the generator drops, so the plan's count and
        # the quiz it produces would disagree.
        valid_collection_word = and_(
            QuizDeckWord.word_id.isnot(None),
            not_blank(CollectionWords.english_word),
            not_blank(CollectionWords.russian_word),
        )
        valid_custom_word = and_(
            not_blank(QuizDeckWord.custom_english),
            not_blank(QuizDeckWord.custom_russian),
        )
        deck_words = (
            db.session.query(QuizDeckWord)
            .join(QuizDeck, QuizDeckWord.deck_id == QuizDeck.id)
            .outerjoin(CollectionWords, QuizDeckWord.word_id == CollectionWords.id)
            .filter(
                QuizDeck.user_id == current_user.id,
                or_(valid_collection_word, valid_custom_word),
            )
            .order_by(func.random())
            .limit(max(question_count * 10, 100))
            .all()
        )

        seen: set[object] = set()
        for deck_word in deck_words:
            if not (deck_word.english_word or '').strip():
                continue
            if not (deck_word.russian_word or '').strip():
                continue
            key = (
                deck_word.word_id
                if deck_word.word_id is not None
                else (
                    'custom',
                    deck_word.english_word.strip().lower(),
                    deck_word.russian_word.strip().lower(),
                )
            )
            if key in seen:
                continue
            seen.add(key)
            words.append(DeckWordAdapter(deck_word))
            if len(words) >= question_count:
                break

    else:
        learning_words = CollectionWords.query.filter(
            CollectionWords.id.in_(_studied_word_ids_subquery(current_user.id)),
            CollectionWords.russian_word != None,
            CollectionWords.russian_word != ''
        ).order_by(func.random()).limit(question_count // 2).all()

        words.extend(learning_words)

        if len(words) < question_count:
            new_words = CollectionWords.query.filter(
                ~CollectionWords.id.in_(
                    db.session.query(UserWord.word_id)
                    .filter(UserWord.user_id == current_user.id)
                ),
                CollectionWords.russian_word != None,
                CollectionWords.russian_word != ''
            ).order_by(func.random()).limit(question_count - len(words)).all()

            words.extend(new_words)

    if not words:
        return jsonify({
            'status': 'error',
            'message': 'No words available for quiz',
            'questions': []
        })

    questions = QuizService.generate_quiz_questions(
        words, question_count, get_audio_url_for_word, distractor_pool=distractor_pool,
        fallback_distractors=fallback_distractors,
    )
    if quiz_locale:
        from app.study.services.quiz_service import localize_quiz_questions

        localize_quiz_questions(questions, quiz_locale)
    if usage_notes:
        for question in questions:
            note = usage_notes.get(question.get('word_id'))
            if note:
                question['usage'] = note

    return jsonify({
        'status': 'success',
        'questions': questions
    })


def _record_word_set_result(
    *,
    session_id,
    set_slug,
    total_questions: int,
    correct_answers: int,
    score: float,
    time_taken: int,
    session_already_completed: bool,
) -> 'WordSet | None':  # noqa: F821 -- imported inside the function
    """Persist a finished themed quiz. Returns the set when a row was written, else None.

    The returned set is the one pinned to the session — the only attribution
    the caller may build on (the «Живой английский» XP reads its ``course``).

    Which set the run belongs to is read off the session row (``word_set_id``,
    written when ``quiz_word_set`` opened it), never off the request body: the
    posted slug is only compared against it. Trusting the body meant a learner
    could start set A and report set B — both real, both visible — and skew
    B's attempt count, best score and the «what next» suggestion. The session
    must also be this user's and of the themed-quiz type, or any client could
    post arbitrary rows into a table the daily plan reads for completion.

    Ownership and type are necessary but not sufficient: the counts still
    arrive in the body, so a bare POST naming a freshly opened session used to
    file a 100 % row without a single question having been generated. Two
    server-owned facts close that, mirroring ``_deck_quiz_run_is_real``:

    * ``words_studied`` — raised only by /api/submit-quiz-answer, one call per
      answered question — must be non-zero, so the run has to have happened;
    * the session must not have been completed already. ``complete_quiz``
      closes it on the way in, so a replay of the same body would otherwise
      file a second row each time, inflating the set's attempt count and
      `best_score` and, through ``suggest_for_user``, the «what next» pick.

    Best-effort: bookkeeping must never sink a quiz the learner already
    finished, so failures are logged and swallowed.
    """
    # The body is arbitrary JSON: a non-string slug (`5`, `{}`) survives
    # `or ''` and used to blow up on `.strip()`, taking the whole quiz
    # completion down with it before GameScore and XP were written.
    slug = set_slug.strip() if isinstance(set_slug, str) else ''
    if not slug or not session_id or total_questions <= 0:
        return None

    # A session this request did not close was closed by an earlier one: this
    # is a replay, and the first POST already filed the row.
    if session_already_completed:
        return None

    from app.study.models import WordSet, WordSetQuizResult

    # `session_id` reached us through `_session_pk`, so it is already an int.
    session = StudySession.query.get(session_id)

    if (
        session is None
        or session.user_id != current_user.id
        or session.session_type != WORD_SET_QUIZ_SESSION_TYPE
    ):
        return None

    # The only evidence the server owns that questions were actually answered.
    if int(session.words_studied or 0) <= 0:
        return None

    # Sessions opened before the `word_set_id` column existed carry NULL — they
    # simply cannot be attributed, and inventing an attribution from the body is
    # exactly what this guard exists to stop.
    if not session.word_set_id:
        return None

    word_set = db.session.get(WordSet, session.word_set_id)
    if word_set is None or slug != word_set.slug:
        # Mismatch means the client is reporting a different set than the one
        # the server started this session for. Drop the row rather than file it
        # anywhere: neither set has a truthful claim to it.
        return None

    # The insert lives in its own savepoint: the caller has already staged
    # `session.complete_session()` without committing it, and for a themed quiz
    # (no deck branch) this is the first commit that would persist it. A bare
    # `db.session.rollback()` here would throw that `end_time` away and leave
    # the study session open forever.
    try:
        with db.session.begin_nested():
            db.session.add(WordSetQuizResult(
                user_id=current_user.id,
                set_id=word_set.id,
                total_questions=total_questions,
                correct_answers=correct_answers,
                score_percentage=score,
                time_taken=time_taken,
            ))
    except Exception:
        logger.warning(
            'word_set_quiz: failed to record result user=%s set=%s',
            current_user.id, slug, exc_info=True,
        )
        return None

    try:
        db.session.commit()
        return word_set
    except Exception:
        logger.warning(
            'word_set_quiz: failed to commit result user=%s set=%s',
            current_user.id, slug, exc_info=True,
        )
        db.session.rollback()
        return None


def _award_living_english_xp(recorded_set: 'WordSet | None') -> int:  # noqa: F821
    """Pay the day's «Живой английский» XP for a verified run. Returns the XP paid.

    ``recorded_set`` comes from ``_record_word_set_result``, so every server
    check has already passed: the session is this user's, of the themed-quiz
    type, questions were really answered, it is not a replay, and the set is
    the one pinned to the session at start. Anything else posted in the body
    (slug, counts) never reaches this decision. Idempotent per study day;
    best-effort — a failed award must not sink the finished quiz.
    """
    from app.study.models import LIVING_ENGLISH_COURSE

    if recorded_set is None or recorded_set.course != LIVING_ENGLISH_COURSE:
        return 0
    try:
        from app.daily_plan.linear.xp import maybe_award_living_english_xp

        award = maybe_award_living_english_xp(
            current_user.id, set_id=recorded_set.id, db_session=db,
        )
        db.session.commit()
    except Exception:
        logger.warning(
            'living_english: XP award failed user=%s set=%s',
            current_user.id, recorded_set.id, exc_info=True,
        )
        db.session.rollback()
        return 0
    return int(award.xp_awarded) if award is not None else 0


@study.route('/api/submit-quiz-answer', methods=['POST'])
@login_required
def submit_quiz_answer():
    if not request.is_json:
        return jsonify({'error': 'Content-Type must be application/json'}), 415
    data = request.json or {}
    session_id = _session_pk(data.get('session_id'))
    is_correct = data.get('is_correct', False)
    word_id = data.get('word_id')
    direction_str = data.get('direction')

    # Fail closed: grading only happens once the answer is tied to a session
    # this user owns. An unresolvable session_id used to fall through to
    # `skip_srs = False` and grade anyway, which handed a themed quiz the SM-2
    # advance it is specifically excluded from just by omitting the field.
    session = None
    if session_id:
        candidate = StudySession.query.get(session_id)
        if candidate is not None and candidate.user_id == current_user.id:
            session = candidate

    # Only an answer that could have come from a generated question counts.
    # `words_studied` is not just a statistic: `_deck_quiz_run_is_real` reads it
    # as the server's evidence that the plan's deck quiz was actually played, so
    # a body that names no question at all must not advance it (nor skew the
    # correct/incorrect split the session stats and quiz achievements read).
    if session is not None and _quiz_answer_is_answerable(word_id, direction_str):
        session.words_studied += 1
        if is_correct:
            session.correct_answers += 1
        else:
            session.incorrect_answers += 1
        db.session.commit()

    # Read the source off the session, never off the request body: a
    # client-supplied flag would also let a deck quiz opt out of the
    # grading it is specifically meant to perform.
    skip_srs = session is None or session.session_type == WORD_SET_QUIZ_SESSION_TYPE

    # Advance the card's SM-2 state. The quiz used to write only QuizResult /
    # GameScore / XP, so the daily plan's SRS slot could be satisfied by a
    # deck quiz that moved no card at all.
    #
    # Themed set quizzes are the deliberate exception: they range over curated
    # vocabulary the learner has not chosen to study, so grading them would
    # seed review cards for words nobody asked for.
    graded = False if skip_srs else _grade_quiz_answer(word_id, direction_str, bool(is_correct))

    return jsonify({
        'success': True,
        'srs_graded': graded,
    })


def _session_pk(value) -> "int | None":
    """Coerce a request-body ``session_id`` to an int primary key, or None.

    ``session_id`` arrives as arbitrary JSON, and ``StudySession.query.get()``
    hands a non-integer straight to an INTEGER primary key: on PostgreSQL that
    is a ``DataError`` that aborts the transaction, so the request 500s before
    reaching any of the guards below instead of just ignoring an unusable id.
    ``bool`` is rejected explicitly — ``True`` would otherwise look up row 1.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


#: The quiz generator and the SRS schema name the same two directions
#: differently: questions carry ``eng_to_rus``/``rus_to_eng`` (see
#: ``QuizService.generate_quiz_questions``) and the client posts that value
#: back verbatim, while ``UserCardDirection.direction`` stores
#: ``eng-rus``/``rus-eng``. Matching the posted string against the column
#: vocabulary directly makes grading a silent no-op — the endpoint answers
#: ``srs_graded: false`` for every real answer and no card ever moves.
QUIZ_DIRECTION_TO_CARD = {
    'eng_to_rus': DIRECTION_ENG_RUS,
    'eng-rus': DIRECTION_ENG_RUS,
    'rus_to_eng': DIRECTION_RUS_ENG,
    'rus-eng': DIRECTION_RUS_ENG,
}


def _quiz_answer_is_answerable(word_id, direction_str) -> bool:
    """Could this submission be an answer to a question the server generated?

    Every question ``QuizService`` emits carries a ``direction`` from the pair
    above and a ``word_id`` that is either a ``CollectionWords`` id or ``None``
    — a custom deck entry has no collection word, so ``DeckWordAdapter.id``
    stays ``None`` on purpose and those answers are legitimate.

    Anything outside that shape (no direction, a direction the generator never
    produces, a string/list/dict where the id belongs) cannot be an answer to a
    real question, so it neither grades nor counts.
    """
    if not isinstance(direction_str, str) or direction_str not in QUIZ_DIRECTION_TO_CARD:
        return False
    if word_id is None:
        return True
    return isinstance(word_id, int) and not isinstance(word_id, bool)


def _grade_quiz_answer(word_id, direction_str, is_correct: bool, *, commit: bool = True) -> bool:
    """Grade one quiz answer through the shared SM-2 engine.

    Best-effort: a quiz answer must never fail because of SRS bookkeeping.
    Honours the same rules as every other grading surface — excluded words are
    skipped, and an unseen card only activates within the new-card budget.
    """
    from app.srs.constants import RATING_DONT_KNOW, RATING_KNOW
    from app.srs.visibility import is_word_in_srs

    if not isinstance(word_id, int) or isinstance(word_id, bool):
        return False
    # The body is arbitrary JSON, so `direction` can be a list or a dict —
    # unhashable, and `dict.get` raises on it rather than answering None.
    if not isinstance(direction_str, str):
        return False
    card_direction = QUIZ_DIRECTION_TO_CARD.get(direction_str)
    if card_direction is None:
        return False

    try:
        user_word = UserWord.query.filter_by(
            user_id=current_user.id, word_id=word_id,
        ).first()
        if user_word is None or not is_word_in_srs(user_word):
            return False

        direction = UserCardDirection.query.filter_by(
            user_word_id=user_word.id, direction=card_direction,
        ).first()

        # An unseen card only activates within the new-card budget — the rule
        # every grading surface follows. «Missing» counts as unseen: bulk
        # «добавить в изучение» (set/topic/collection) writes UserWord and deck
        # membership but no direction rows, and /study provisions them lazily
        # on the first grade (get-study-items PRIORITY 4 → update-study-item →
        # ensure_card_directions). Declining them here instead would let a deck
        # quiz over freshly added words close the plan's SRS slot while moving
        # no card at all — the very thing grading was added to prevent.
        from app.srs.counting import get_new_card_budget, is_unseen_card
        if is_unseen_card(direction):
            remaining_new, _ = get_new_card_budget(current_user.id, db)
            if remaining_new <= 0:
                return False
        else:
            from app.premium.gates import premium_review_refused

            if premium_review_refused(current_user.id, direction):
                return False

        if direction is None:
            from app.srs.cards import ensure_card_directions
            direction = next(
                (
                    row for row in ensure_card_directions(user_word)
                    if row.direction == card_direction
                ),
                None,
            )
            if direction is None:
                return False

        direction.update_after_review(RATING_KNOW if is_correct else RATING_DONT_KNOW, context='game')
        if commit:
            db.session.commit()
        else:
            db.session.flush()
        return True
    except Exception:
        if not commit:
            raise
        db.session.rollback()
        logger.exception('Quiz SRS grading failed for word %s', word_id)
        return False


@study.route('/api/get-matching-words', methods=['GET'])
@login_required
def get_matching_words():
    word_count = min(int(request.args.get('count', 10)), 20)

    words = []

    learning_words = CollectionWords.query.filter(
        CollectionWords.id.in_(_studied_word_ids_subquery(current_user.id)),
        CollectionWords.russian_word != None,
        CollectionWords.russian_word != ''
    ).order_by(func.random()).limit(word_count // 2).all()

    words.extend(learning_words)

    if len(words) < word_count:
        new_words = CollectionWords.query.filter(
            ~CollectionWords.id.in_(
                db.session.query(UserWord.word_id)
                .filter(UserWord.user_id == current_user.id)
            ),
            CollectionWords.russian_word != None,
            CollectionWords.russian_word != ''
        ).order_by(func.random()).limit(word_count - len(words)).all()

        words.extend(new_words)

    if not words:
        return jsonify({
            'status': 'error',
            'message': 'No words available for matching game',
            'words': []
        })

    game_words = []
    for word in words:
        if not word.russian_word or word.russian_word.strip() == '':
            continue

        example = None
        if word.sentences:
            example = word.sentences

        audio_url = get_audio_url_for_word(word)

        game_words.append({
            'id': word.id,
            'word': word.english_word,
            'translation': word.russian_word,
            'example': example,
            'audio_url': audio_url
        })

    return jsonify({
        'status': 'success',
        'words': game_words
    })


def _calculate_matching_score(difficulty, pairs_matched, total_pairs, time_taken, moves):
    if difficulty not in ['easy', 'medium', 'hard']:
        return 0

    settings = {
        'easy': {'time_limit': 60, 'multiplier': 1},
        'medium': {'time_limit': 120, 'multiplier': 1.5},
        'hard': {'time_limit': 180, 'multiplier': 2}
    }

    config = settings[difficulty]
    time_limit = config['time_limit']
    multiplier = config['multiplier']

    if not (0 <= pairs_matched <= total_pairs):
        return 0
    if time_taken < 0 or moves < 0:
        return 0
    if total_pairs == 0:
        return 0
    if moves < pairs_matched * 2:
        return 0

    time_bonus = max(0, time_limit - time_taken)
    move_efficiency = min(1.0, (total_pairs * 2) / moves) if moves > 0 else 0

    base_score = (
        (pairs_matched * 10) +
        (time_bonus * 2) +
        (move_efficiency * 30)
    )

    score = int(base_score * multiplier)

    return max(0, min(score, 500))


@study.route('/api/complete-matching-game', methods=['POST'])
@login_required
def complete_matching_game():
    if not request.is_json:
        return jsonify({'success': False, 'error': 'Content-Type must be application/json'}), 415
    data = request.json or {}
    session_id = _session_pk(data.get('session_id'))
    difficulty = data.get('difficulty', 'easy')

    try:
        pairs_matched = max(0, min(int(data.get('pairs_matched', 0)), 200))
        total_pairs = max(0, min(int(data.get('total_pairs', 0)), 200))
        moves = max(0, int(data.get('moves', 0)))
        time_taken = max(0, int(data.get('time_taken', 0)))
        word_ids = data.get('word_ids', [])
    except (ValueError, TypeError):
        return jsonify({
            'success': False,
            'error': 'Invalid game data'
        }), 400

    score = _calculate_matching_score(difficulty, pairs_matched, total_pairs, time_taken, moves)

    if score == 0 and (pairs_matched > 0 or total_pairs > 0):
        if pairs_matched > total_pairs or moves < pairs_matched * 2:
            return jsonify({
                'success': False,
                'error': 'Invalid game data detected'
            }), 200

    from app.achievements.models import UserStatistics as _UserStats
    from app.achievements.xp_service import award_game_xp_idempotent, get_level_info
    score_percentage = min(100.0, (pairs_matched / total_pairs * 100) if total_pairs > 0 else 0)
    xp_breakdown = _calculate_matching_xp(
        score=score_percentage,
        total_pairs=total_pairs,
    )
    verified_session_id = None
    if session_id:
        _sess = StudySession.query.get(session_id)
        if (
            _sess
            and _sess.user_id == current_user.id
            and _sess.session_type == 'matching'
        ):
            verified_session_id = session_id
    xp_award = None
    if xp_breakdown['total_xp'] > 0 and verified_session_id is not None:
        from app.utils.time_utils import get_user_local_date
        xp_award = award_game_xp_idempotent(
            current_user.id,
            verified_session_id,
            'matching',
            xp_breakdown['total_xp'],
            get_user_local_date(current_user.id, db),
        )
        db.session.commit()
    # Intentionally no maybe_award_srs_global_xp() here.
    # The matching game is a free-play gamified activity; it does not carry
    # plan_slot/source parameters that would identify it as the daily SRS slot.
    # Adding SRS-slot XP would double-credit users who play matching AND complete
    # the dedicated SRS slot (/study?source=linear_plan).  Game XP is handled
    # exclusively through award_game_xp_idempotent() above.
    _matching_stats = _UserStats.query.filter_by(user_id=current_user.id).first()
    _matching_total_xp = int(_matching_stats.total_xp or 0) if _matching_stats else 0
    _matching_level = get_level_info(_matching_total_xp).current_level

    if word_ids and pairs_matched > 0:
        performance = pairs_matched / total_pairs if total_pairs > 0 else 0
        efficiency = (total_pairs * 2) / moves if moves > 0 else 0

        if performance >= 1.0 and efficiency > 0.8:
            quality = 4
        elif performance >= 1.0:
            quality = 3
        elif performance >= 0.7:
            quality = 2
        else:
            quality = 0

        # Игра — free-play поверх клиентских word_ids: активация НОВЫХ
        # карточек уважает дневной бюджет (как Разогрев/deck/free study),
        # иначе одна игра с произвольными id создавала бы неограниченное
        # число карточек и сжигала весь new-card бюджет (first_reviewed).
        from app.premium.gates import premium_review_refused
        from app.srs.counting import get_new_card_budget, is_unseen_card
        remaining_new, _ = get_new_card_budget(current_user.id, db)
        MAX_MATCHING_SRS_WORDS = 50

        from app.srs.visibility import is_word_in_srs

        srs_errors = []
        skipped_excluded = 0
        for word_id in word_ids[:MAX_MATCHING_SRS_WORDS]:
            try:
                with db.session.begin_nested():
                    user_word = UserWord.query.filter_by(
                        user_id=current_user.id, word_id=word_id
                    ).first()
                    if user_word is not None and not is_word_in_srs(user_word):
                        # Same rule the /api/update-study-item guard enforces:
                        # a word the user excluded must not be graded here.
                        skipped_excluded += 1
                        continue
                    if user_word is None:
                        if remaining_new <= 0:
                            continue
                        user_word = UserWord.get_or_create(current_user.id, word_id)

                    for direction_str in ['eng-rus', 'rus-eng']:
                        direction = UserCardDirection.query.filter_by(
                            user_word_id=user_word.id,
                            direction=direction_str
                        ).first()

                        if not direction:
                            if remaining_new <= 0:
                                continue
                            direction = UserCardDirection(user_word_id=user_word.id, direction=direction_str)
                            db.session.add(direction)
                            db.session.flush()

                        if is_unseen_card(direction):
                            # Грейд unseen-карточки = активация новой.
                            if remaining_new <= 0:
                                continue
                            remaining_new -= 1
                        elif premium_review_refused(current_user.id, direction):
                            continue

                        direction.update_after_review(quality, context='game')

            except (IntegrityError, OperationalError) as e:
                srs_errors.append(f'word_id={word_id}: {e}')
                logger.exception('SRS update failed for word %s in matching game: %s', word_id, e)
            except Exception as e:
                srs_errors.append(f'word_id={word_id}: {e}')
                logger.exception('Unexpected error in SRS update for word %s in matching game: %s', word_id, e)

        if srs_errors:
            logger.warning(f'Matching game SRS update had {len(srs_errors)} errors out of {len(word_ids)} words')
        if skipped_excluded:
            logger.info(
                'Matching game skipped %s excluded word(s) for user %s',
                skipped_excluded, current_user.id,
            )

        db.session.commit()

        # Card achievements — best-effort, fired after SRS commit.
        try:
            from app.achievements.services import AchievementService, StatisticsService
            _stats = StatisticsService.get_or_create_statistics(current_user.id)
            AchievementService.check_card_achievements(current_user.id, _stats)
        except Exception:
            logger.exception('Card achievement check failed for user %s', current_user.id)

    if session_id:
        session = StudySession.query.get(session_id)
        if session and session.user_id == current_user.id:
            session.words_studied = total_pairs
            session.correct_answers = pairs_matched
            session.complete_session()
            db.session.commit()
            logger.info(
                'study_session_complete user=%s session=%s session_type=%s duration=%s words_studied=%s',
                current_user.id, session.id, session.session_type, session.duration, session.words_studied
            )

    try:
        game_score = GameScore(
            user_id=current_user.id,
            game_type='matching',
            difficulty=difficulty,
            score=score,
            time_taken=time_taken,
            pairs_matched=pairs_matched,
            total_pairs=total_pairs,
            moves=moves,
            date_achieved=datetime.now(timezone.utc)
        )

        db.session.add(game_score)
        db.session.commit()

        try:
            from app.achievements.services import AchievementService
            AchievementService.check_matching_achievements(
                current_user.id,
                score_percentage=score_percentage,
                duration_sec=time_taken,
            )
        except Exception as _ach_err:
            logger.exception('Error checking matching achievements for user %s: %s', current_user.id, _ach_err)

        rank = game_score.get_rank()

        personal_best = db.session.query(func.max(GameScore.score)).filter(
            GameScore.user_id == current_user.id,
            GameScore.game_type == 'matching',
            GameScore.difficulty == difficulty
        ).scalar() or 0

        is_personal_best = score >= personal_best

        return jsonify({
            'success': True,
            'score': score,
            'rank': rank,
            'is_personal_best': is_personal_best,
            'game_score_id': game_score.id,
            'xp_earned': xp_award.xp_awarded if xp_award else 0,
            'total_xp': _matching_total_xp,
            'level': _matching_level
        })
    except Exception as e:
        logger.exception('Error saving matching game score: %s', e)
        db.session.rollback()

        return jsonify({
            'success': False,
            'error': 'Внутренняя ошибка сервера'
        }), 500


def _deck_quiz_run_is_real(verified_session) -> bool:
    """Did the plan's deck quiz actually happen, or is this just a POST?

    ``source``/``from``/``slot`` and the counts all arrive in the request body,
    so on their own they let a bare POST close the daily plan's required SRS
    slot (and pay its XP) without a quiz ever being opened. Two things here are
    the server's own, and both are required:

    * the session row must exist, belong to this user, and carry the session
      type that only ``/study/quiz/linear-plan`` writes — the single entry
      point the plan item links to. Matching the generic ``'quiz'`` type
      instead would accept any owned ``/quiz/auto`` or ``/quiz/deck/<id>``
      session relabelled as the plan run at completion time;
    * ``words_studied``, which only /api/submit-quiz-answer increments, one
      call per answered question — and only for a body shaped like an answer to
      a question the generator could have produced (see
      ``_quiz_answer_is_answerable``), so a malformed body cannot raise it.
      Note the limit of that check: a custom deck entry legitimately carries
      ``word_id: null``, so a well-formed body naming no word still counts.
      Closing that would mean recording the emitted question keys per session;
      until then the guard bounds self-fraud, it does not eliminate it.

    Deliberately NOT gated on cards having moved (``srs_graded``): a deck may
    hold custom entries or words the learner never added to study, and those
    grade to nothing by design. Requiring a grade there would leave the
    required slot unclosable all day and freeze streak, rank and perfect-day
    with it.

    Sessions opened before this type existed carry ``'quiz'`` and no longer
    match — a quiz left open across the deploy has to be restarted, the same
    trade-off ``word_set_id`` makes for pre-migration rows.
    """
    if verified_session is None:
        return False
    if verified_session.session_type != LINEAR_PLAN_QUIZ_SESSION_TYPE:
        return False
    return int(verified_session.words_studied or 0) > 0


@study.route('/api/complete-quiz', methods=['POST'])
@login_required
def complete_quiz():
    from app.study.models import QuizDeck, QuizResult

    if not request.is_json:
        return jsonify({'success': False, 'error': 'Content-Type must be application/json'}), 415
    data = request.json or {}
    session_id = _session_pk(data.get('session_id'))
    deck_id = data.get('deck_id')
    source = data.get('source')
    plan_from = data.get('from')
    plan_slot = data.get('slot')
    try:
        total_questions = max(0, min(int(data.get('total_questions', 0) or 0), 200))
        correct_answers = max(0, int(data.get('correct_answers', 0) or 0))
        time_taken = max(0, int(data.get('time_taken', 0) or 0))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Invalid quiz data'}), 400
    correct_answers = min(correct_answers, total_questions)
    score = round((correct_answers / total_questions) * 100, 2) if total_questions > 0 else 0
    has_streak = bool(data.get('has_streak', False))

    # Captured before `complete_session()` overwrites it: it is the marker that
    # separates the POST that finishes a run from a replay of the same body.
    session_already_completed = False
    if session_id:
        session = StudySession.query.get(session_id)
        if session and session.user_id == current_user.id:
            session_already_completed = session.end_time is not None
            session.complete_session()
            logger.info(
                'study_session_complete user=%s session=%s session_type=%s duration=%s words_studied=%s',
                current_user.id, session.id, session.session_type, session.duration, session.words_studied
            )

    if deck_id:
        deck = QuizDeck.query.get(deck_id)
        if deck:
            quiz_result = QuizResult(
                deck_id=deck_id,
                user_id=current_user.id,
                total_questions=total_questions,
                correct_answers=correct_answers,
                score_percentage=score,
                time_taken=time_taken
            )
            db.session.add(quiz_result)

            deck.average_score = db.session.query(func.avg(QuizResult.score_percentage)).filter(
                QuizResult.deck_id == deck_id
            ).scalar() or 0

            db.session.commit()

    recorded_set = _record_word_set_result(
        session_id=session_id,
        set_slug=data.get('set_slug'),
        total_questions=total_questions,
        correct_answers=correct_answers,
        score=score,
        time_taken=time_taken,
        session_already_completed=session_already_completed,
    )

    living_english_xp = _award_living_english_xp(recorded_set)

    game_score = GameScore(
        user_id=current_user.id,
        game_type='quiz',
        score=score,
        time_taken=time_taken,
        correct_answers=correct_answers,
        total_questions=total_questions,
        date_achieved=datetime.now(timezone.utc)
    )
    db.session.add(game_score)
    db.session.commit()

    xp_breakdown = _calculate_quiz_xp(
        correct_answers=correct_answers,
        total_questions=total_questions,
        time_taken=time_taken,
        has_streak=has_streak,
    )

    from app.achievements.models import UserStatistics as _UserStats
    from app.achievements.xp_service import award_game_xp_idempotent, get_level_info
    verified_session = None
    if session_id:
        # Same row the block above already resolved — one lookup, one place
        # that decides what "this user's session" means.
        _sess = session
        if (
            _sess
            and _sess.user_id == current_user.id
            and _sess.session_type in QUIZ_SESSION_TYPES
        ):
            verified_session = _sess
    verified_session_id = verified_session.id if verified_session else None
    xp_award = None
    if xp_breakdown['total_xp'] > 0 and verified_session_id is not None:
        from app.utils.time_utils import get_user_local_date
        xp_award = award_game_xp_idempotent(
            current_user.id,
            verified_session_id,
            'quiz',
            xp_breakdown['total_xp'],
            get_user_local_date(current_user.id, db),
        )
        db.session.commit()

    if (
        source == LINEAR_PLAN_DECK_QUIZ_SOURCE
        and plan_from == 'linear_plan'
        and plan_slot == 'srs'
        and int(total_questions or 0) > 0
        and _deck_quiz_run_is_real(verified_session)
    ):
        from app.daily_plan.linear.xp import (
            maybe_award_linear_perfect_day,
            maybe_award_srs_global_xp,
            record_deck_quiz_completion,
        )
        # The slot's own signal, committed on its own BEFORE the XP attempt:
        # the award is idempotent per day, so a /study session that already
        # paid `linear_srs_global` makes it return None — and a marker derived
        # from the award would then be missing for a quiz that really ran
        # (DP-042). Its own transaction matters just as much: the slot has no
        # XP-derived fallback left, so an award that raises must not take the
        # marker down with it and leave the required slot open all day.
        marker_written = False
        try:
            record_deck_quiz_completion(current_user.id, db_session=db)
            db.session.commit()
            marker_written = True
        except Exception:
            logger.warning(
                'linear_xp: deck quiz completion marker failed user=%s',
                current_user.id,
                exc_info=True,
            )
            db.session.rollback()

        if marker_written:
            try:
                if maybe_award_srs_global_xp(current_user.id, db_session=db) is not None:
                    maybe_award_linear_perfect_day(current_user.id, db_session=db)
                db.session.commit()
            except Exception:
                logger.warning(
                    'linear_xp: deck quiz award failed user=%s',
                    current_user.id,
                    exc_info=True,
                )
                db.session.rollback()

    quiz_data = {
        'score': score,
        'total_questions': total_questions,
        'correct_answers': correct_answers,
        'time_taken': time_taken,
        'has_streak': has_streak
    }
    newly_earned = _check_quiz_achievements(current_user.id, quiz_data)

    _quiz_stats = _UserStats.query.filter_by(user_id=current_user.id).first()
    _quiz_total_xp = int(_quiz_stats.total_xp or 0) if _quiz_stats else 0
    _quiz_level = get_level_info(_quiz_total_xp).current_level

    achievements_list = [
        {
            'code': ach.code,
            'name': ach.name,
            'description': ach.description,
            'icon': ach.icon,
            'xp_reward': ach.xp_reward
        }
        for ach in newly_earned if ach is not None
    ] if newly_earned else []

    return jsonify({
        'success': True,
        'score': score,
        'xp_earned': (xp_award.xp_awarded if xp_award else 0) + living_english_xp,
        'living_english_xp': living_english_xp,
        'xp_breakdown': xp_breakdown,
        'total_xp': _quiz_total_xp,
        'level': _quiz_level,
        'achievements': achievements_list
    })


@study.route('/api/leaderboard/<game_type>')
@login_required
def get_leaderboard(game_type):
    difficulty = request.args.get('difficulty')
    limit = min(int(request.args.get('limit', 10)), 50)

    leaderboard_entries = GameScore.get_leaderboard(game_type, difficulty, limit)

    leaderboard_data = []
    for i, entry in enumerate(leaderboard_entries):
        user_data = {
            'rank': i + 1,
            'username': entry.user.username,
            'score': entry.score,
            'time_taken': entry.time_taken,
            'date': entry.date_achieved.strftime('%Y-%m-%d %H:%M')
        }

        if game_type == 'matching':
            user_data.update({
                'pairs_matched': entry.pairs_matched,
                'total_pairs': entry.total_pairs,
                'moves': entry.moves
            })
        elif game_type == 'quiz':
            user_data.update({
                'correct_answers': entry.correct_answers,
                'total_questions': entry.total_questions
            })

        leaderboard_data.append(user_data)

    user_best = db.session.query(GameScore).filter(
        GameScore.user_id == current_user.id,
        GameScore.game_type == game_type
    )

    if difficulty:
        user_best = user_best.filter_by(difficulty=difficulty)

    user_best = user_best.order_by(GameScore.score.desc()).first()

    user_best_data = None
    if user_best:
        user_rank = user_best.get_rank()
        user_best_data = {
            'rank': user_rank,
            'score': user_best.score,
            'time_taken': user_best.time_taken,
            'date': user_best.date_achieved.strftime('%Y-%m-%d %H:%M')
        }

        if game_type == 'matching':
            user_best_data.update({
                'pairs_matched': user_best.pairs_matched,
                'total_pairs': user_best.total_pairs,
                'moves': user_best.moves
            })
        elif game_type == 'quiz':
            user_best_data.update({
                'correct_answers': user_best.correct_answers,
                'total_questions': user_best.total_questions
            })

    return jsonify({
        'status': 'success',
        'leaderboard': leaderboard_data,
        'user_best': user_best_data
    })
