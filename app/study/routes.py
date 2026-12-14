import logging
from datetime import UTC, date, datetime, timezone

from flask import Response, abort, current_app, flash, redirect, render_template, request, url_for
from flask_babel import gettext as _
from flask_login import current_user, login_required
from sqlalchemy import and_, case, func, or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.modules.decorators import module_required
from app.srs.cards import ensure_card_directions
from app.srs.counting import count_due_cards, count_pending_new, count_resting_words, next_card_review_at, reader_phrase_summary
from app.srs.visibility import srs_servable_filter
from app.study.blueprint import is_auto_deck, study
from app.study.deck_utils import get_daily_plan_mix_word_ids
from app.study.forms import StudySettingsForm
from app.study.models import PLAN_SRS_SESSION_TYPE, QuizDeck, QuizDeckWord, StudySettings, UserCardDirection, UserWord
from app.study.services import DeckService, SRSService, StatsService
from app.utils.db import db

logger = logging.getLogger(__name__)


def _preload_deck_word_counts(decks: list) -> None:
    """Batch-load word counts for a list of QuizDeck objects.

    Sets ``deck._word_count`` on each instance so the ``word_count`` property
    returns it without issuing per-deck COUNT queries (avoids N+1).
    """
    if not decks:
        return
    deck_ids = [d.id for d in decks]
    rows = db.session.query(
        QuizDeckWord.deck_id, func.count(QuizDeckWord.id)
    ).filter(
        QuizDeckWord.deck_id.in_(deck_ids)
    ).group_by(QuizDeckWord.deck_id).all()
    counts = {deck_id: cnt for deck_id, cnt in rows}
    for deck in decks:
        deck._word_count = counts.get(deck.id, 0)


@study.route('/')
@login_required
@module_required('study')
def index():
    if request.args.get('from') == 'linear_plan' and request.args.get('slot') == 'srs':
        return redirect(url_for('study.cards', **request.args.to_dict(flat=True)))

    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)

    due_items_count = count_due_cards(current_user.id, db, now_utc=now_naive)
    new_items_count = count_pending_new(current_user.id, db, now_utc=now_naive)

    # Words the SRS put to rest — they are excluded from every count above, so
    # without this the user sees them vanish with no explanation.
    resting_words_count = count_resting_words(current_user.id, db)

    mastered_count = db.session.query(func.count(UserWord.id)).filter(
        UserWord.user_id == current_user.id,
        UserWord.srs_excluded.is_(False),
        UserWord.status == 'review'
    ).join(
        UserCardDirection, UserCardDirection.user_word_id == UserWord.id
    ).group_by(UserWord.id).having(
        func.min(UserCardDirection.interval) >= UserWord.MASTERED_THRESHOLD_DAYS
    ).count()

    learning_total = UserWord.query.filter(
        UserWord.user_id == current_user.id,
        UserWord.srs_excluded.is_(False),
        UserWord.status == 'learning'
    ).count()

    all_words_count = UserWord.query.filter(
        UserWord.user_id == current_user.id,
        UserWord.srs_excluded.is_(False),
    ).count()

    review_total = max(0, all_words_count - learning_total - mastered_count)

    my_decks = QuizDeck.query.filter_by(
        user_id=current_user.id
    ).order_by(QuizDeck.updated_at.desc()).all()

    deck_words_dict = {}
    user_words_dict = {}
    user_word_ids_with_cards = set()
    all_deck_word_ids = set()
    if my_decks:
        from app.study.models import QuizDeckWord

        deck_ids = [deck.id for deck in my_decks]
        deck_words = QuizDeckWord.query.filter(
            QuizDeckWord.deck_id.in_(deck_ids)
        ).all()

        for dw in deck_words:
            if dw.deck_id not in deck_words_dict:
                deck_words_dict[dw.deck_id] = []
            deck_words_dict[dw.deck_id].append(dw)

        all_deck_word_ids = set([dw.word_id for dw in deck_words if dw.word_id])

        if all_deck_word_ids:
            user_words = UserWord.query.filter(
                UserWord.user_id == current_user.id,
                UserWord.word_id.in_(all_deck_word_ids)
            ).all()
            user_words_dict = {uw.word_id: uw for uw in user_words}

            if user_words:
                user_word_ids = [uw.id for uw in user_words]
                cards_exist = db.session.query(
                    UserCardDirection.user_word_id
                ).filter(
                    UserCardDirection.user_word_id.in_(user_word_ids)
                ).distinct().all()
                user_word_ids_with_cards = set(row[0] for row in cards_exist)

    deck_stats = {}
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    end_of_today = now.replace(hour=23, minute=59, second=59, microsecond=999999)
    if my_decks and all_deck_word_ids:
        from app.study.models import QuizDeckWord

        state_category = case(
            (or_(UserCardDirection.state == 'new', UserCardDirection.state.is_(None)), 'new'),
            (UserCardDirection.state.in_(['learning', 'relearning']), 'learning'),
            (and_(
                UserCardDirection.state == 'review',
                UserCardDirection.interval >= UserWord.MASTERED_THRESHOLD_DAYS
            ), 'mastered'),
            (and_(
                UserCardDirection.state == 'review',
                or_(UserCardDirection.interval.is_(None), UserCardDirection.interval < UserWord.MASTERED_THRESHOLD_DAYS)
            ), 'review'),
            else_='new'
        ).label('category')

        stats_query = db.session.query(
            QuizDeckWord.deck_id,
            state_category,
            func.count(UserCardDirection.id)
        ).join(
            UserWord, UserWord.word_id == QuizDeckWord.word_id
        ).join(
            UserCardDirection, UserCardDirection.user_word_id == UserWord.id
        ).filter(
            QuizDeckWord.deck_id.in_([d.id for d in my_decks]),
            srs_servable_filter(current_user.id, now),
            or_(
                UserCardDirection.state == 'new',
                UserCardDirection.state.is_(None),
                UserCardDirection.next_review <= end_of_today
            )
        ).group_by(QuizDeckWord.deck_id, state_category).all()

        for deck_id, category, count in stats_query:
            if deck_id not in deck_stats:
                deck_stats[deck_id] = {'new': 0, 'learning': 0, 'review': 0, 'mastered': 0}
            deck_stats[deck_id][category] = count

    for deck in my_decks:
        deck_words_list = deck_words_dict.get(deck.id, [])
        deck_word_ids = set(dw.word_id for dw in deck_words_list if dw.word_id)

        stats = deck_stats.get(deck.id, {'new': 0, 'learning': 0, 'review': 0, 'mastered': 0})

        words_with_userword = set(uw.word_id for uw in user_words_dict.values() if uw.word_id in deck_word_ids)
        words_without_userword = len(deck_word_ids - words_with_userword)

        words_with_userword_no_cards = sum(
            1 for uw in user_words_dict.values()
            if uw.word_id in deck_word_ids and uw.id not in user_word_ids_with_cards
        )

        potential_new = (words_without_userword + words_with_userword_no_cards) * 2

        deck.new_count = stats['new'] + potential_new
        deck.learning_count = stats['learning']
        deck.review_count = stats['review']
        deck.mastered_count = stats['mastered']
        deck.total_cards = deck.new_count + deck.learning_count + deck.review_count + deck.mastered_count
        deck.is_auto = is_auto_deck(deck.title)

    public_decks = QuizDeck.query.filter(
        QuizDeck.is_public.is_(True),
        QuizDeck.user_id != current_user.id
    ).order_by(QuizDeck.times_played.desc(), QuizDeck.created_at.desc()).limit(12).all()

    # Batch-preload word counts for all decks to avoid N+1 queries in template.
    # Template accesses deck.word_count for each deck; without this, each call
    # triggers a separate COUNT query via the dynamic 'words' relationship.
    _preload_deck_word_counts(my_decks + public_decks)

    from app.telegram.models import TelegramUser
    telegram_linked = TelegramUser.query.filter_by(
        user_id=current_user.id, is_active=True
    ).first() is not None

    from app.study.insights_service import get_weak_areas as _get_weak_areas
    from app.study.insights_service import get_writing_stats as _get_writing_stats
    try:
        writing_stats = _get_writing_stats(current_user.id)
    except Exception:
        writing_stats = None

    try:
        weak_areas = _get_weak_areas(current_user.id)
    except Exception:
        weak_areas = []

    return render_template(
        'study/index.html',
        due_items_count=due_items_count,
        resting_words_count=resting_words_count,
        new_items_count=new_items_count,
        learning_total=learning_total,
        review_total=review_total,
        mastered_count=mastered_count,
        all_words_count=all_words_count,
        my_decks=my_decks,
        public_decks=public_decks,
        telegram_linked=telegram_linked,
        writing_stats=writing_stats,
        weak_areas=weak_areas,
    )


@study.route('/vocab-map')
@login_required
@module_required('study')
def vocab_map():
    """Vocabulary mastery map: grid of modules with SRS state breakdown."""
    from app.curriculum.models import CEFRLevel, Lessons, Module
    from app.words.models import CollectionWordLink

    # 1. Total words per module (from vocabulary lessons)
    total_rows = db.session.query(
        Lessons.module_id,
        func.count(func.distinct(CollectionWordLink.word_id)).label('total'),
    ).join(
        CollectionWordLink, CollectionWordLink.collection_id == Lessons.collection_id,
    ).filter(
        Lessons.type == 'vocabulary',
        Lessons.collection_id.isnot(None),
    ).group_by(Lessons.module_id).all()

    total_by_module = {row.module_id: row.total for row in total_rows}

    # 2. Mastered words per module: user_word status='review' AND min(interval) >= threshold
    mastered_subq = db.session.query(
        UserWord.word_id,
    ).join(
        UserCardDirection, UserCardDirection.user_word_id == UserWord.id,
    ).filter(
        UserWord.user_id == current_user.id,
        UserWord.status == 'review',
    ).group_by(
        UserWord.id, UserWord.word_id,
    ).having(
        func.min(UserCardDirection.interval) >= UserWord.MASTERED_THRESHOLD_DAYS,
    ).subquery()

    mastered_rows = db.session.query(
        Lessons.module_id,
        func.count(func.distinct(CollectionWordLink.word_id)).label('mastered'),
    ).join(
        CollectionWordLink, CollectionWordLink.collection_id == Lessons.collection_id,
    ).filter(
        Lessons.type == 'vocabulary',
        Lessons.collection_id.isnot(None),
        CollectionWordLink.word_id.in_(mastered_subq),
    ).group_by(Lessons.module_id).all()

    mastered_by_module = {row.module_id: row.mastered for row in mastered_rows}

    # 3. Started words per module: user has a UserWord entry (any state)
    started_rows = db.session.query(
        Lessons.module_id,
        func.count(func.distinct(UserWord.word_id)).label('started'),
    ).join(
        CollectionWordLink, CollectionWordLink.collection_id == Lessons.collection_id,
    ).join(
        UserWord, and_(
            UserWord.word_id == CollectionWordLink.word_id,
            UserWord.user_id == current_user.id,
        ),
    ).filter(
        Lessons.type == 'vocabulary',
        Lessons.collection_id.isnot(None),
    ).group_by(Lessons.module_id).all()

    started_by_module = {row.module_id: row.started for row in started_rows}

    # 4. Assemble stats per module ordered by level then module number
    from app.curriculum.security import visible_modules

    modules = visible_modules(Module.query, current_user).join(CEFRLevel).order_by(CEFRLevel.order, Module.number).all()

    module_stats = []
    for module in modules:
        total = total_by_module.get(module.id, 0)
        if total == 0:
            continue  # Skip modules with no vocabulary words
        started = started_by_module.get(module.id, 0)
        mastered = mastered_by_module.get(module.id, 0)
        in_learning = max(0, started - mastered)
        not_started = max(0, total - started)
        mastery_pct = round(mastered / total * 100) if total > 0 else 0

        if started == 0:
            color_class = 'vocab-map__module--gray'
        elif mastery_pct >= 80:
            color_class = 'vocab-map__module--green'
        elif mastery_pct >= 50:
            color_class = 'vocab-map__module--yellow'
        else:
            color_class = 'vocab-map__module--red'

        module_stats.append({
            'module': module,
            'level_code': module.level.code if module.level else '',
            'total': total,
            'mastered': mastered,
            'in_learning': in_learning,
            'not_started': not_started,
            'mastery_pct': mastery_pct,
            'color_class': color_class,
        })

    return render_template('study/vocab_map.html', module_stats=module_stats)


@study.post('/level-gap/interest')
@login_required
def level_gap_interest() -> Response:
    from app.curriculum.models import LevelTranslationInterest
    from app.daily_plan.linear.progression import find_locale_gap

    gap = find_locale_gap(current_user.id, db)
    if gap is None or (gap.locale, gap.level) != (request.form.get('locale'), request.form.get('level')):
        return redirect(url_for('words.dashboard'), code=303)
    LevelTranslationInterest.subscribe(current_user.id, gap.locale, gap.level)
    db.session.commit()
    return redirect(url_for('words.dashboard'), code=303)


@study.post('/level-gap/russian')
@login_required
def return_to_russian() -> Response:
    from app.auth.models import User
    from app.curriculum.explanation_settings import set_locale
    from app.curriculum.localizations import BASE_LOCALE
    from app.daily_plan.linear.progression import find_locale_gap

    user = User.query.filter_by(id=current_user.id).populate_existing().with_for_update().one()
    gap = find_locale_gap(user.id, db)
    if gap and gap.can_return_to_russian and (gap.locale, gap.level) == (request.form.get('locale'), request.form.get('level')):
        set_locale(user.id, BASE_LOCALE)
        db.session.commit()
    return redirect(url_for('words.dashboard'), code=303)


@study.route('/settings', methods=['GET', 'POST'])
@login_required
def settings() -> str | Response:
    from app.auth.routes import TIMEZONE_CHOICES
    from app.daily_plan.tier import difficulty_for_pace, pace_for_user
    from app.modules.service import ModuleService
    from app.curriculum.explanation_settings import locale_choices, set_locale

    if request.method == 'POST' and 'explanation_locale' in request.form:
        try:
            set_locale(current_user.id, request.form['explanation_locale'])
            db.session.commit()
        except ValueError as error:
            db.session.rollback()
            return str(error), 400
        flash(_('Настройки сохранены.'), 'success')
        return redirect(url_for('study.settings'))

    has_study = ModuleService.is_module_enabled_for_user(current_user.id, 'study')
    if request.method == 'POST' and not has_study:
        abort(403)

    form = None
    if has_study:
        user_settings = StudySettings.get_settings(current_user.id)
        form = StudySettingsForm(obj=user_settings)
        if form.validate_on_submit():
            form.populate_obj(user_settings)
            # Pace lives on the user, not on StudySettings (item 14).
            current_user.plan_difficulty = difficulty_for_pace(int(form.lessons_per_day.data))
            db.session.commit()
            flash(_('Настройки сохранены.'), 'success')
            return redirect(url_for('study.settings'))
        if not form.is_submitted():
            form.lessons_per_day.data = str(pace_for_user(current_user.id, db))
    bot_username = current_app.config.get('TELEGRAM_BOT_USERNAME', 'llt_englishbot')
    return render_template('study/settings.html', form=form, timezone_choices=TIMEZONE_CHOICES,
                           telegram_bot_username=bot_username, explanation_locales=locale_choices(current_user))


def _get_custom_list_word_ids(list_id: int, user_id: int):
    """Return CollectionWords IDs matching entries in a custom list owned by user_id.

    Returns None if the list is not found or not owned by user_id.
    Returns an empty list if the list has entries but none match CollectionWords.
    """
    from app.study.models import CustomWordList
    from app.words.models import CollectionWords

    word_list = CustomWordList.query.get(list_id)
    if not word_list or word_list.user_id != user_id:
        return None

    entry_words = [e.word.lower() for e in word_list.entries.all()]
    if not entry_words:
        return []

    matched = CollectionWords.query.filter(
        func.lower(CollectionWords.english_word).in_(entry_words)
    ).all()
    return [w.id for w in matched]


def _reset_flashcard_attempts_for_new_session(user_id: int, word_ids=None) -> None:
    """Start a browser flashcard session with a fresh per-session attempt count."""
    try:
        from app.srs.service import unified_srs_service

        with db.session.begin_nested():
            unified_srs_service.reset_session_attempts(user_id, word_ids=word_ids)
    except SQLAlchemyError as exc:
        logger.exception(
            "Failed to reset flashcard session attempts user=%s word_ids=%s: %s",
            user_id,
            "scoped" if word_ids else "all",
            exc,
        )


def _next_card_review_label(user_id: int, word_ids: list[int] | None, *, scope: dict[str, str]) -> str | None:
    from app.study.web_card_round import round_word_locale
    from app.utils.time_utils import _get_user_timezone

    next_at = next_card_review_at(user_id, db, word_ids=word_ids, word_locale=round_word_locale(user_id, scope))
    if next_at is None:
        return None
    local_zone = _get_user_timezone(user_id, db)
    return next_at.replace(tzinfo=UTC).astimezone(local_zone).strftime('%d.%m, %H:%M')


@study.route('/cards')
@login_required
@module_required('study')
def cards():
    settings = StudySettings.get_settings(current_user.id)
    source = request.args.get('source', 'auto')
    # Block plan-driven entry while the user has paused their daily plan.
    # Catalogue/auto study remains available so paused users aren't locked
    # out — only the linear-plan source path redirects back.
    if source == 'linear_plan' or request.args.get('from') == 'linear_plan':
        from app.daily_plan.service import is_plan_paused
        if is_plan_paused(current_user):
            flash('План на паузе', 'info')
            return redirect(url_for('words.dashboard'))
    extra_study = request.args.get('extra_study', 'false').lower() == 'true'
    plan_srs = source == 'linear_plan' and request.args.get('from') == 'linear_plan' and request.args.get('slot') == 'srs'
    from_daily_plan = plan_srs or request.args.get('from') == 'daily_plan'
    list_id_arg = request.args.get('list_id', type=int)
    word_id_arg = request.args.get('word_id', type=int)
    if source == 'custom_list' and list_id_arg:
        deck_word_ids = _get_custom_list_word_ids(list_id_arg, current_user.id)
    elif source == 'daily_plan_mix':
        deck_word_ids = get_daily_plan_mix_word_ids(current_user.id, servable=True)
    elif source == 'word_detail' and word_id_arg:
        deck_word_ids = [word_id_arg]
    else:
        deck_word_ids = None
    fetch_cards_params = {'source': source}
    if list_id_arg and source == 'custom_list':
        fetch_cards_params['list_id'] = str(list_id_arg)
    if word_id_arg and source == 'word_detail':
        fetch_cards_params['word_id'] = str(word_id_arg)
    if extra_study:
        fetch_cards_params['extra_study'] = 'true'
    if request.args.get('from'):
        fetch_cards_params['from'] = request.args['from']
    if request.args.get('slot'):
        fetch_cards_params['slot'] = request.args['slot']

    # Раздел 5: linear-plan SRS slot now serves the universal daily pool —
    # the same counts (new+learning+review under adaptive limits) as the
    # auto-study path. No more new_limit=0 / due-only carve-out here.
    counts = SRSService.get_card_counts(current_user.id, deck_word_ids=deck_word_ids)
    plan_completed = False
    plan_next_url = None
    if plan_srs:
        from app.daily_plan.linear.lesson_context import preview_srs_plan_navigation
        from app.daily_plan.linear.xp import has_srs_slot_award

        counts['nothing_to_study'] = False
        counts['limit_reached'] = False
        plan_completed = has_srs_slot_award(current_user.id, db)
        if plan_completed:
            context, _ = preview_srs_plan_navigation(current_user.id, db, completed=True)
            plan_next_url = context.next_slot_url or context.dashboard_url
    if source == 'word_detail' and extra_study:
        counts['nothing_to_study'] = False
        counts['limit_reached'] = False

    from app.study.web_card_round import open_round

    session, created = open_round(current_user.id, PLAN_SRS_SESSION_TYPE if plan_srs else 'cards',
                                  scope=fetch_cards_params)
    if created:
        _reset_flashcard_attempts_for_new_session(current_user.id, word_ids=deck_word_ids)
    db.session.commit()
    from_word_detail = source == 'word_detail' and bool(word_id_arg)
    back_url = url_for('words.word_detail', word_id=word_id_arg) if from_word_detail else (
        url_for('words.dashboard') if from_daily_plan else url_for('study.index')
    )
    if from_word_detail:
        from app.words.routes import PUBLIC_DICTIONARY_ORIGIN, public_dictionary_study_return_url

        if request.args.get('origin') == PUBLIC_DICTIONARY_ORIGIN:
            back_url = public_dictionary_study_return_url(word_id_arg) or back_url

    return render_template(
        'study/cards.html',
        session_id=session.id,
        settings=settings,
        word_source=source,
        fc_plan_srs=plan_srs,
        fc_plan_srs_completed=plan_completed,
        fc_plan_srs_next_url=plan_next_url,
        fc_next_review_time=(_next_card_review_label(current_user.id, deck_word_ids, scope=fetch_cards_params)
                             if counts['nothing_to_study'] else None),
        nothing_to_study=counts['nothing_to_study'],
        limit_reached=counts['limit_reached'],
        daily_limit=counts['new_limit'],
        new_cards_today=counts['new_today'],
        fc_title='Повторение слова' if from_word_detail else (
            'Дневной микс' if source == 'daily_plan_mix' else ('Мой список' if source == 'custom_list' else 'Карточки')
        ),
        fc_back_url=back_url,
        fc_cards=[],
        fc_fetch_cards_url='/study/api/get-study-items',
        fc_fetch_cards_params=fetch_cards_params,
        fc_grade_url='/study/api/update-study-item',
        fc_complete_url='/study/api/complete-session',
        fc_on_complete_url=back_url,
        fc_on_complete_text='К слову' if from_word_detail else ('К плану дня' if from_daily_plan else 'К колодам'),
        fc_single_word=from_word_detail,
        fc_session_id=session.id,
        fc_tracked_round=True,
        fc_saved_round=session.card_round.get('receipt'),
        fc_allow_exclusion=True,
        fc_show_examples=settings.include_examples if settings else True,
        fc_show_audio=settings.include_audio if settings else True,
        fc_show_book_context=False,
        fc_nothing_to_study=counts['nothing_to_study'],
        fc_limit_reached=counts['limit_reached'],
        fc_daily_limit=counts['new_limit'],
        fc_new_cards_today=counts['new_today'],
        fc_deck_id=None,
    )


@study.route('/cards/deck/<int:deck_id>')
@login_required
@module_required('study')
def cards_deck(deck_id):
    deck = DeckService.get_deck_with_words(deck_id)
    if not deck:
        flash('Колода не найдена', 'danger')
        return redirect(url_for('study.index'))

    if not deck.is_public and deck.user_id != current_user.id:
        flash('У вас нет доступа к этой колоде', 'danger')
        return redirect(url_for('study.index'))

    if deck.word_count == 0:
        flash('В колоде нет слов', 'warning')
        return redirect(url_for('study.index'))

    deck_word_ids = [dw.word_id for dw in deck.words if dw.word_id]
    if not deck_word_ids:
        flash('В колоде нет слов для SRS повторения', 'info')
        return redirect(url_for('study.index'))

    settings = StudySettings.get_settings(current_user.id)
    counts = SRSService.get_card_counts(current_user.id, deck_word_ids, deck=deck)

    from app.study.web_card_round import open_round

    deck_scope = {'source': 'deck', 'deck_id': str(deck_id)}
    session, created = open_round(current_user.id, 'cards', scope=deck_scope)
    if created:
        _reset_flashcard_attempts_for_new_session(current_user.id, word_ids=deck_word_ids)
        deck.times_played += 1
    db.session.commit()

    deck_url = (url_for('study.edit_deck', deck_id=deck.id)
                if deck.user_id == current_user.id and not is_auto_deck(deck.title)
                else url_for('study.index', _anchor=f'deck-{deck.id}'))
    return render_template(
        'study/cards.html',
        session_id=session.id,
        settings=settings,
        word_source='deck',
        deck_id=deck_id,
        deck_title=deck.title,
        nothing_to_study=counts['nothing_to_study'],
        limit_reached=counts['limit_reached'],
        daily_limit=counts['new_limit'],
        new_cards_today=counts['new_today'],
        fc_title=deck.title,
        fc_back_url=url_for('study.index'),
        fc_cards=[],
        fc_fetch_cards_url='/study/api/get-study-items',
        fc_fetch_cards_params={'source': 'deck', 'deck_id': str(deck_id)},
        fc_grade_url='/study/api/update-study-item',
        fc_complete_url='/study/api/complete-session',
        fc_on_complete_url=deck_url,
        fc_on_complete_text='К колоде',
        fc_session_id=session.id,
        fc_tracked_round=True,
        fc_saved_round=session.card_round.get('receipt'),
        fc_allow_exclusion=True,
        fc_show_examples=settings.include_examples if settings else True,
        fc_show_audio=settings.include_audio if settings else True,
        fc_show_book_context=False,
        fc_next_review_time=(_next_card_review_label(current_user.id, deck_word_ids, scope=deck_scope)
                             if counts['nothing_to_study'] else None),
        fc_nothing_to_study=counts['nothing_to_study'],
        fc_limit_reached=counts['limit_reached'],
        fc_daily_limit=counts['new_limit'],
        fc_new_cards_today=counts['new_today'],
        fc_deck_id=deck_id,
    )


@study.route('/stats')
@login_required
@module_required('study')
def stats():
    from app.study.game_routes import LINEAR_PLAN_QUIZ_SESSION_TYPE, QUIZ_SESSION_TYPE, WORD_SET_QUIZ_SESSION_TYPE
    from app.study.web_card_round import COURSE_CARD_SESSION

    session_type_labels = {
        'cards': _('Карточки'),
        PLAN_SRS_SESSION_TYPE: _('Повторение по плану'),
        COURSE_CARD_SESSION: _('Карточки курса'),
        QUIZ_SESSION_TYPE: _('Викторина'),
        LINEAR_PLAN_QUIZ_SESSION_TYPE: _('Викторина по плану'),
        WORD_SET_QUIZ_SESSION_TYPE: _('Викторина по набору'),
        'matching': _('Подбор пар'),
        'grammar': _('Грамматика'),
    }
    stats_data = StatsService.get_user_stats(current_user.id)

    accuracy_trend = StatsService.get_accuracy_trend(current_user.id)
    mastered_over_time = StatsService.get_mastered_over_time(current_user.id)
    study_heatmap = StatsService.get_study_heatmap(current_user.id)
    try:
        srs_by_source = StatsService.get_srs_accuracy_by_source(current_user.id)
    except Exception:
        logger.exception("srs_by_source failed for user %s", current_user.id)
        srs_by_source = []

    from app.daily_plan.route_progress import (
        PHASE_STEP_WEIGHTS,
        add_route_steps_idempotent,
        get_phase_step_weight,
        get_route_state,
    )
    from app.study.insights_service import get_best_study_time
    from app.study.services.session_service import SessionService
    from config.settings import DEFAULT_TIMEZONE

    tz = getattr(current_user, 'timezone', None) or DEFAULT_TIMEZONE
    try:
        best_study_time = get_best_study_time(current_user.id, tz=tz)
    except Exception:
        logger.exception("best_study_time failed for user %s", current_user.id)
        best_study_time = {'best_hour': None, 'hourly_scores': {}}
    try:
        session_stats = SessionService.get_session_stats(current_user.id, days=7)
    except Exception:
        logger.exception("session_stats failed for user %s", current_user.id)
        session_stats = {
            'period_days': 7, 'total_sessions': 0, 'total_words_studied': 0,
            'total_correct': 0, 'total_incorrect': 0, 'accuracy_percent': 0,
            'total_time_seconds': 0, 'avg_session_time_seconds': 0,
        }
    steps_today = 0
    try:
        # Sync route_progress from today's completed phases before reading state,
        # matching the dashboard path. If the sync fails, still fall back to the
        # persisted long-term route state instead of hiding the widget entirely.
        import pytz as _pytz_stats

        from app.achievements.streak_service import compute_plan_steps
        from app.daily_plan.service import get_daily_plan_unified
        from app.telegram.queries import get_daily_summary

        plan = get_daily_plan_unified(current_user.id, tz=tz)
        if plan.get('mission'):
            summary = get_daily_summary(current_user.id, tz=tz)
            plan_completion = compute_plan_steps(plan, summary)[0]
            try:
                tz_obj = _pytz_stats.timezone(tz)
            except _pytz_stats.UnknownTimeZoneError:
                tz_obj = _pytz_stats.timezone(DEFAULT_TIMEZONE)
            route_today = datetime.now(tz_obj).date()
            phases = plan.get('phases', []) or []
            for p in phases:
                if plan_completion.get(p.get('id', ''), False):
                    pk = p.get('phase', '')
                    if PHASE_STEP_WEIGHTS.get(pk, 0) > 0:
                        add_route_steps_idempotent(current_user.id, pk, route_today, db.session)
            db.session.commit()
            steps_today = sum(
                get_phase_step_weight(p.get('phase', ''))
                for p in phases
                if plan_completion.get(p.get('id', ''), False)
            )
    except Exception:
        db.session.rollback()
        logger.exception("route_progress sync failed for user %s", current_user.id)
    try:
        route_progress_state = get_route_state(current_user.id, steps_today, db.session)
    except Exception:
        # rollback обязателен: без него abort'нутая транзакция валит ВСЕ
        # последующие запросы страницы (InFailedSqlTransaction).
        db.session.rollback()
        logger.exception("route_progress_state failed for user %s", current_user.id)
        route_progress_state = None

    from app.srs.counting import get_review_forecast
    from app.study.services.difficult_words_service import get_difficult_words
    try:
        review_forecast = get_review_forecast(current_user.id, days=7)
    except Exception:
        db.session.rollback()
        logger.exception("review_forecast failed for user %s", current_user.id)
        review_forecast = []
    try:
        difficult_words_count = len(get_difficult_words(current_user.id))
    except Exception:
        db.session.rollback()
        logger.exception("difficult_words_count failed for user %s", current_user.id)
        difficult_words_count = 0

    return render_template(
        'study/stats.html',
        reader_phrases=reader_phrase_summary(current_user.id, db),
        total_items=stats_data['total'],
        mastered_items=stats_data['mastered'],
        mastery_percentage=stats_data['mastery_percentage'],
        recent_sessions=stats_data['recent_sessions'],
        study_streak=stats_data['study_streak'],
        today_words_studied=stats_data['today_words_studied'],
        today_time_spent=stats_data['today_time_spent'],
        new_words=stats_data['new'],
        learning_words=stats_data['learning'],
        mastered_words=stats_data['mastered'],
        session_type_labels=session_type_labels,
        accuracy_trend=accuracy_trend,
        mastered_over_time=mastered_over_time,
        study_heatmap=study_heatmap,
        best_study_time=best_study_time,
        session_stats=session_stats,
        route_progress_state=route_progress_state,
        srs_by_source=srs_by_source,
        review_forecast=review_forecast,
        difficult_words_count=difficult_words_count,
    )


@study.route('/difficult-words')
@login_required
@module_required('study')
def difficult_words():
    """Слова, на которых пользователь системно спотыкается (leech и около)."""
    from app.srs.constants import LEECH_THRESHOLD
    from app.study.services.difficult_words_service import get_difficult_words

    words = get_difficult_words(current_user.id)
    return render_template(
        'study/difficult_words.html',
        words=words,
        leech_threshold=LEECH_THRESHOLD,
    )


@study.route('/difficult-words/practice')
@login_required
@module_required('study')
def difficult_words_practice():
    """Контекстная проработка трудных слов: cloze-quiz по примерам."""
    from app.study.services.difficult_words_service import (
        PRACTICE_OPTIONS_COUNT,
        build_practice_questions,
        get_difficult_words,
    )
    from app.words.models import CollectionWords

    words = get_difficult_words(current_user.id)
    if not words:
        flash(_('Трудных слов сейчас нет — отличная работа!'), 'info')
        return redirect(url_for('study.difficult_words'))

    distractor_pool = []
    if len(words) < PRACTICE_OPTIONS_COUNT:
        extra_rows = (
            db.session.query(CollectionWords.english_word)
            .join(UserWord, UserWord.word_id == CollectionWords.id)
            .filter(UserWord.user_id == current_user.id)
            .order_by(func.random())
            .limit(10)
            .all()
        )
        distractor_pool = [row[0] for row in extra_rows]

    questions = build_practice_questions(words, distractor_pool=distractor_pool)
    if not questions:
        flash(_('Для проработки не хватает данных по словам.'), 'warning')
        return redirect(url_for('study.difficult_words'))

    return render_template(
        'study/difficult_words_practice.html',
        questions=questions,
    )


@study.route('/insights')
@login_required
@module_required('study')
def insights():
    from app.achievements.streak_service import get_milestone_history
    from app.study.insights_service import (
        get_accuracy_trend,
        get_activity_heatmap,
        get_best_study_time,
        get_comprehension_by_type,
        get_grammar_mastery_by_topic,
        get_grammar_weaknesses,
        get_learning_summary,
        get_level_eta,
        get_listening_stats,
        get_personal_bests,
        get_reading_speed_trend,
        get_skills_balance,
        get_study_time_distribution,
        get_words_at_risk,
    )

    try:
        heatmap = get_activity_heatmap(current_user.id)
    except Exception:
        logger.exception("activity_heatmap failed for user %s", current_user.id)
        heatmap = []
    try:
        best_time = get_best_study_time(current_user.id)
    except Exception:
        logger.exception("best_study_time failed for user %s", current_user.id)
        best_time = None
    try:
        at_risk = get_words_at_risk(current_user.id)
    except Exception:
        logger.exception("words_at_risk failed for user %s", current_user.id)
        at_risk = []
    try:
        weaknesses = get_grammar_weaknesses(current_user.id)
    except Exception:
        logger.exception("grammar_weaknesses failed for user %s", current_user.id)
        weaknesses = []
    try:
        reading_trend = get_reading_speed_trend(current_user.id)
    except Exception:
        logger.exception("reading_speed_trend failed for user %s", current_user.id)
        reading_trend = []
    try:
        summary = get_learning_summary(current_user.id)
    except Exception:
        logger.exception("learning_summary failed for user %s", current_user.id)
        summary = {
            'total_words_learned': 0,
            'total_words_review': 0,
            'total_lessons': 0,
            'total_hours': 0.0,
            'books_enrolled': 0,
            'grammar_topics_practiced': 0,
            'current_streak_days': 0,
        }
    try:
        milestone_history = get_milestone_history(current_user.id)
    except Exception:
        logger.exception("milestone_history failed for user %s", current_user.id)
        milestone_history = []
    try:
        skills_balance = get_skills_balance(current_user.id)
    except Exception:
        logger.exception("skills_balance failed for user %s", current_user.id)
        skills_balance = {'vocabulary': 0, 'grammar': 0, 'reading': 0, 'listening': 0, 'writing': 0, 'speaking': 0}
    try:
        grammar_mastery = get_grammar_mastery_by_topic(current_user.id)
    except Exception:
        logger.exception("grammar_mastery failed for user %s", current_user.id)
        grammar_mastery = []
    try:
        level_eta = get_level_eta(current_user.id)
    except Exception:
        logger.exception("level_eta failed for user %s", current_user.id)
        level_eta = None
    try:
        acc_trend = get_accuracy_trend(current_user.id)
    except Exception:
        logger.exception("accuracy_trend failed for user %s", current_user.id)
        acc_trend = {'dates': [], 'srs_accuracy': [], 'quiz_accuracy': []}
    try:
        comprehension_by_type = get_comprehension_by_type(current_user.id)
    except Exception:
        logger.exception("comprehension_by_type failed for user %s", current_user.id)
        comprehension_by_type = []
    try:
        listening_stats = get_listening_stats(current_user.id)
    except Exception:
        logger.exception("listening_stats failed for user %s", current_user.id)
        listening_stats = None
    try:
        from config.settings import DEFAULT_TIMEZONE
        tz = getattr(current_user, 'timezone', None) or DEFAULT_TIMEZONE
        study_time_dist = get_study_time_distribution(current_user.id, tz=tz)
    except Exception:
        logger.exception("study_time_distribution failed for user %s", current_user.id)
        study_time_dist = {'hours': list(range(24)), 'counts': [0] * 24, 'peak_hour': None}
    try:
        personal_bests = get_personal_bests(current_user.id)
    except Exception:
        logger.exception("personal_bests failed for user %s", current_user.id)
        personal_bests = {'longest_streak_days': 0, 'max_words_in_day': 0, 'best_week_lessons': 0}

    return render_template('study/insights.html',
        heatmap=heatmap,
        best_time=best_time,
        at_risk_words=at_risk,
        grammar_weaknesses=weaknesses,
        grammar_mastery=grammar_mastery,
        reading_trend=reading_trend,
        summary=summary,
        milestone_history=milestone_history,
        skills_balance=skills_balance,
        level_eta=level_eta,
        accuracy_trend=acc_trend,
        comprehension_by_type=comprehension_by_type,
        listening_stats=listening_stats,
        study_time_dist=study_time_dist,
        personal_bests=personal_bests,
    )


_WRITING_TYPES = ['writing_prompt', 'translation', 'sentence_correction']


@study.route('/writing')
@login_required
@module_required('study')
def writing_history():
    from app.curriculum.models import Lessons, UserWritingAttempt
    from app.curriculum import writing_reviews as reviews
    from app.curriculum.writing_review_models import WritingReview
    from app.study.writing_reviews import STATUS_LABELS

    page = request.args.get('page', 1, type=int)
    type_filter = request.args.get('type', '')
    per_page = 20
    # The importer can reuse a lesson ID for another type. A bound snapshot
    # establishes the type of that attempt independently of today's lesson.
    history_type = case(
        (UserWritingAttempt.prompt_snapshot.isnot(None), 'writing_prompt'),
        else_=Lessons.type,
    )

    query = (
        db.session.query(UserWritingAttempt, Lessons, history_type)
        .join(Lessons, UserWritingAttempt.lesson_id == Lessons.id)
        .filter(
            UserWritingAttempt.user_id == current_user.id,
            history_type.in_(_WRITING_TYPES),
        )
    )

    if type_filter in _WRITING_TYPES:
        query = query.filter(history_type == type_filter)

    query = query.order_by(UserWritingAttempt.created_at.desc())

    total = query.count()
    rows = query.offset((page - 1) * per_page).limit(per_page).all()

    review_enabled = reviews.enabled()
    review_seats = review_enabled and reviews.requests_available(current_user.id)
    review_by_attempt = {job.attempt_id: job for job in WritingReview.query.filter(
        WritingReview.attempt_id.in_([attempt.id for attempt, _, _ in rows])).all()} if rows else {}
    items = []
    for attempt, lesson, lesson_type in rows:
        content = lesson.content or {}
        snapshot = attempt.prompt_snapshot
        if lesson_type == 'writing_prompt':
            prompt = snapshot['prompt'] if snapshot else content.get('prompt', '')
        elif lesson_type == 'translation':
            prompt = content.get('russian', '')
        elif lesson_type == 'sentence_correction':
            prompt = content.get('incorrect_sentence', '')
        else:
            prompt = ''
        items.append({
            'attempt': attempt,
            'lesson_type': lesson_type,
            'prompt': prompt,
            'prompt_translation': snapshot['translation'] if snapshot else None,
            'lesson_title': snapshot['title'] if snapshot else lesson.title,
            'current_prompt': lesson_type == 'writing_prompt' and not snapshot,
            'review': review_by_attempt.get(attempt.id),
            'can_request_review': review_seats and reviews.eligible(attempt),
        })

    total_pages = max(1, (total + per_page - 1) // per_page)

    return render_template(
        'study/writing_history.html',
        items=items,
        page=page,
        total_pages=total_pages,
        total=total,
        type_filter=type_filter,
        writing_types=_WRITING_TYPES,
        review_states=STATUS_LABELS,
    )


@study.route('/calendar')
@login_required
@module_required('study')
def plan_calendar():
    """Plan completion heatmap: last 90 days from DailyPlanLog."""
    from datetime import timedelta

    from app.daily_plan.models import DailyPlanLog
    from app.utils.time_utils import get_user_local_date

    today = get_user_local_date(current_user.id, db)
    start_date = today - timedelta(days=89)

    rows = db.session.query(DailyPlanLog).filter(
        DailyPlanLog.user_id == current_user.id,
        DailyPlanLog.plan_date >= start_date,
        DailyPlanLog.plan_date <= today,
    ).all()

    by_date = {row.plan_date: row for row in rows}

    # Build list of 90 days: each cell has date, level (0/1/2), day_secured
    days = []
    current = start_date
    while current <= today:
        row = by_date.get(current)
        if row is None:
            level = 0
            day_secured = False
        elif row.secured_at is not None:
            level = 2
            day_secured = True
        else:
            level = 1
            day_secured = False
        days.append({
            'date': current,
            'date_str': current.strftime('%Y-%m-%d'),
            'label': current.strftime('%-d %b'),
            'level': level,
            'day_secured': day_secured,
        })
        current += timedelta(days=1)

    # Group into weeks (columns) for 13-week grid
    # Pad to start on Monday
    weeks = []
    week = []
    first_day = days[0]['date']
    # ISO weekday: Monday=1, Sunday=7. Pad start with None
    padding = (first_day.isoweekday() - 1) % 7
    week = [None] * padding
    for d in days:
        week.append(d)
        if len(week) == 7:
            weeks.append(week)
            week = []
    if week:
        while len(week) < 7:
            week.append(None)
        weeks.append(week)

    total_secured = sum(1 for d in days if d['day_secured'])
    total_active = sum(1 for d in days if d['level'] > 0)

    return render_template(
        'study/plan_calendar.html',
        weeks=weeks,
        days=days,
        total_secured=total_secured,
        total_active=total_active,
        start_date=start_date,
        today=today,
    )


def _weekly_today(user_id: int, tz: str) -> dict:
    from app.achievements.streak_service import compute_plan_steps
    from app.daily_plan.service import compute_day_secured_from_activity, get_daily_plan_unified
    from app.telegram.queries import get_daily_summary

    plan = get_daily_plan_unified(user_id, tz=tz)
    if (plan.get('_plan_meta') or {}).get('fallback_reason'):
        return {'plan_state': 'unavailable', 'day_secured': False}
    if plan.get('mode') == 'paused':
        return {'plan_state': 'paused', 'paused_until': plan.get('paused_until'),
                'day_secured': bool(plan.get('day_secured'))}

    required = plan['required']
    summary = get_daily_summary(user_id, tz=tz) if required else {}
    completion, _, done, total = compute_plan_steps(plan, summary)
    items = []
    remaining_minutes = 0
    current_found = False
    for item in required:
        completed = completion.get(item['id'], False) or item.get('completed')
        if completed:
            state = 'completed'
        elif item.get('skipped'):
            state = 'skipped'
        elif item.get('blocked'):
            state = 'blocked'
        elif not current_found:
            state = 'current'
            current_found = True
        else:
            state = 'locked'
        items.append({'id': item['id'], 'kind': item['kind'], 'title': item['title'], 'state': state})
        if not completed:
            remaining_minutes += int(item.get('eta_minutes') or 0)
    return {
        'plan_state': 'active' if required else 'empty',
        'day_secured': compute_day_secured_from_activity(plan, completion),
        'items': items, 'estimated_minutes': remaining_minutes, 'completed_count': done, 'total_slots': total,
    }


@study.route('/weekly')
@login_required
@module_required('study')
def weekly_plan():
    """Show the study day between three past days and three forecast days."""
    from datetime import timedelta

    from app.daily_plan.linear.plan import SLOT_ESTIMATED_MINUTES
    from app.daily_plan.models import DailyPlanLog
    from app.utils.time_utils import get_user_local_date, get_user_timezone_name

    today = get_user_local_date(current_user.id, db)
    # Always show 3 past days + today + 3 future days (7 days total)
    start_day = today - timedelta(days=3)
    week_days = [start_day + timedelta(days=i) for i in range(7)]

    logs = db.session.query(DailyPlanLog).filter(
        DailyPlanLog.user_id == current_user.id,
        DailyPlanLog.plan_date >= week_days[0],
        DailyPlanLog.plan_date <= week_days[-1],
    ).all()
    by_date = {row.plan_date: row for row in logs}

    try:
        current = _weekly_today(current_user.id, get_user_timezone_name(current_user.id, db))
        if current['plan_state'] == 'unavailable':
            db.session.rollback()
        elif current['plan_state'] != 'paused':
            # Keep the same frozen composition on the next dashboard visit.
            db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception('Weekly overview could not load today for user %s', current_user.id)
        current = {'plan_state': 'unavailable', 'day_secured': False}

    default_slot_kinds = ['curriculum', 'srs', 'reading']
    default_estimated = sum(SLOT_ESTIMATED_MINUTES.get(k, 10) for k in default_slot_kinds)

    days = []
    for d in week_days:
        date_fields = {
            'date': d, 'date_str': d.isoformat(), 'label': d.strftime('%-d %b'), 'weekday_name': d.strftime('%a'),
        }
        if d == today:
            days.append({**date_fields, 'status': 'current', **current})
            continue

        log = by_date.get(d)
        day_secured = log.secured_at is not None if log else False
        if d < today:
            slot_kinds = list(default_slot_kinds) if log is not None else []
            estimated_minutes = 0
            status = 'past'
        else:
            slot_kinds = list(default_slot_kinds)
            estimated_minutes = default_estimated
            status = 'future'

        days.append({
            **date_fields,
            'status': status,
            'slot_kinds': slot_kinds,
            'estimated_minutes': estimated_minutes,
            'day_secured': day_secured,
        })

    return render_template('study/weekly_plan.html', days=days, today=today)


@study.route('/plan-stats')
@login_required
@module_required('study')
def plan_stats():
    """Plan performance analytics: last 30 days from DailyPlanLog + StreakEvent."""
    from datetime import timedelta

    from app.achievements.models import StreakEvent
    from app.daily_plan.models import DailyPlanLog
    from app.utils.time_utils import get_user_local_date

    today = get_user_local_date(current_user.id, db)
    start_date = today - timedelta(days=29)

    logs = db.session.query(DailyPlanLog).filter(
        DailyPlanLog.user_id == current_user.id,
        DailyPlanLog.plan_date >= start_date,
        DailyPlanLog.plan_date <= today,
    ).all()
    by_date = {row.plan_date: row for row in logs}

    # Count linear XP events per day to approximate slots completed
    xp_events = db.session.query(StreakEvent).filter(
        StreakEvent.user_id == current_user.id,
        StreakEvent.event_type.like('xp_linear%'),
        StreakEvent.event_date >= start_date,
        StreakEvent.event_date <= today,
    ).all()
    slots_by_date: dict[date, set] = {}
    for ev in xp_events:
        slots_by_date.setdefault(ev.event_date, set()).add(ev.event_type)

    # Build per-day data for last 30 days
    chart_days = []
    current_d = start_date
    while current_d <= today:
        log = by_date.get(current_d)
        active = log is not None
        secured = active and log.secured_at is not None
        slots_done = len(slots_by_date.get(current_d, set()))
        chart_days.append({
            'date': current_d,
            'date_str': current_d.strftime('%Y-%m-%d'),
            'label': current_d.strftime('%-d %b'),
            'active': active,
            'secured': secured,
            'slots_completed': slots_done,
        })
        current_d += timedelta(days=1)

    total_active = sum(1 for d in chart_days if d['active'])
    total_secured = sum(1 for d in chart_days if d['secured'])
    total_days = 30

    completion_rate = round(total_active / total_days * 100) if total_days else 0
    day_secured_rate = round(total_secured / total_active * 100) if total_active else 0

    active_slot_counts = [d['slots_completed'] for d in chart_days if d['active'] and d['slots_completed'] > 0]
    avg_slots_completed = round(sum(active_slot_counts) / len(active_slot_counts), 1) if active_slot_counts else 0.0

    # Trend: compare first 15 vs last 15 days
    first_half = sum(1 for d in chart_days[:15] if d['active'])
    second_half = sum(1 for d in chart_days[15:] if d['active'])
    if first_half == 0:
        trend = 'up' if second_half > 0 else 'flat'
    elif second_half > first_half:
        trend = 'up'
    elif second_half < first_half:
        trend = 'down'
    else:
        trend = 'flat'

    return render_template(
        'study/plan_stats.html',
        chart_days=chart_days,
        total_active=total_active,
        total_secured=total_secured,
        completion_rate=completion_rate,
        day_secured_rate=day_secured_rate,
        avg_slots_completed=avg_slots_completed,
        trend=trend,
        start_date=start_date,
        today=today,
    )


def _parse_bulk_import(text: str) -> list[tuple[str, str]]:
    """Parse bulk import text into (word, translation) pairs.

    Accepts lines in 'word - translation' or 'word|translation' format.
    Returns only well-formed pairs; skips blank or malformed lines.
    """
    pairs: list[tuple[str, str]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if ' - ' in line:
            parts = line.split(' - ', 1)
        elif '|' in line:
            parts = line.split('|', 1)
        else:
            continue
        word = parts[0].strip()
        translation = parts[1].strip()
        if word and translation:
            pairs.append((word, translation))
    return pairs


@study.route('/lists', methods=['GET', 'POST'])
@login_required
@module_required('study')
def custom_lists():
    """View and create personal vocabulary lists."""
    from app.study.models import CustomWordList

    if request.method == 'POST':
        name = request.form.get('name', '').strip()[:200]
        if not name:
            flash(_('Введите название списка'), 'danger')
            return redirect(url_for('study.custom_lists'))
        word_list = CustomWordList(user_id=current_user.id, name=name)
        db.session.add(word_list)
        db.session.commit()
        flash(_('Список создан'), 'success')
        return redirect(url_for('study.custom_list_detail', list_id=word_list.id))

    lists = CustomWordList.query.filter_by(user_id=current_user.id).order_by(
        CustomWordList.created_at.desc()
    ).all()
    return render_template('study/custom_list.html', lists=lists, detail=None)


@study.route('/lists/<int:list_id>', methods=['GET', 'POST'])
@login_required
@module_required('study')
def custom_list_detail(list_id):
    """View a single custom word list; add or remove words."""
    from app.study.models import CustomWordList, CustomWordListEntry

    word_list = CustomWordList.query.get_or_404(list_id)
    if word_list.user_id != current_user.id:
        from flask import abort
        abort(403)

    if request.method == 'POST':
        action = request.form.get('action', 'add')
        if action == 'add':
            word = request.form.get('word', '').strip()[:200]
            translation = request.form.get('translation', '').strip()[:500]
            if not word or not translation:
                flash(_('Укажите слово и перевод'), 'danger')
                return redirect(url_for('study.custom_list_detail', list_id=list_id))
            existing = CustomWordListEntry.query.filter_by(list_id=list_id, word=word).first()
            if existing is None:
                entry = CustomWordListEntry(list_id=list_id, word=word, translation=translation)
                db.session.add(entry)
                db.session.commit()
                flash(_('Слово добавлено'), 'success')
            else:
                flash(_('Слово уже есть в списке'), 'info')
        elif action == 'remove':
            entry_id = request.form.get('entry_id', type=int)
            if entry_id:
                entry = CustomWordListEntry.query.get(entry_id)
                if entry and entry.word_list.user_id == current_user.id:
                    db.session.delete(entry)
                    db.session.commit()
                    flash(_('Слово удалено'), 'success')
        elif action == 'import':
            raw_text = request.form.get('import_text', '')[:50000]
            pairs = _parse_bulk_import(raw_text)[:500]
            existing_words = {e.word for e in word_list.entries.all()}
            added = 0
            skipped = 0
            for word, translation in pairs:
                if word in existing_words:
                    skipped += 1
                else:
                    db.session.add(CustomWordListEntry(list_id=list_id, word=word, translation=translation))
                    existing_words.add(word)
                    added += 1
            if added:
                db.session.commit()
            if pairs:
                flash(_('Добавлено %(added)s слов, пропущено %(skipped)s дублей', added=added, skipped=skipped),
                      'success' if added else 'info')
            else:
                flash(_('Ничего не добавлено — проверьте формат'), 'danger')
        return redirect(url_for('study.custom_list_detail', list_id=list_id))

    entries = word_list.entries.order_by(CustomWordListEntry.added_at.desc()).all()
    all_lists = CustomWordList.query.filter_by(user_id=current_user.id).order_by(
        CustomWordList.created_at.desc()
    ).all()
    return render_template('study/custom_list.html', lists=all_lists, detail=word_list, entries=entries)


@study.post('/lists/<int:list_id>/study')
@login_required
@module_required('study')
def custom_list_study(list_id):
    """Activate SRS study session for a custom word list.

    Creates UserWord and UserCardDirection rows for list entries that match
    CollectionWords, then redirects to the standard cards session filtered
    to those word IDs.
    """
    from flask import abort

    from app.study.models import CustomWordList
    from app.words.models import CollectionWords

    word_list = CustomWordList.query.get_or_404(list_id)
    if word_list.user_id != current_user.id:
        abort(403)

    entries = word_list.entries.all()
    if not entries:
        flash(_('Список пуст — добавьте слова'), 'warning')
        return redirect(url_for('study.custom_list_detail', list_id=list_id), code=303)

    entry_words = [e.word.lower() for e in entries]
    matched_words = CollectionWords.query.filter(
        func.lower(CollectionWords.english_word).in_(entry_words)
    ).all()

    if not matched_words:
        flash(_('Слова из списка не найдены в базе'), 'info')
        return redirect(url_for('study.custom_list_detail', list_id=list_id), code=303)

    for word in matched_words:
        user_word = UserWord.get_or_create(current_user.id, word.id)
        ensure_card_directions(user_word, source='custom_list')

    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()

    return redirect(url_for('study.cards', source='custom_list', list_id=list_id), code=303)


# Import sub-modules to register their routes on the blueprint
from app.study import api_routes  # noqa: E402, F401
from app.study import deck_routes  # noqa: E402, F401
from app.study import game_routes  # noqa: E402, F401
from app.study import word_set_routes  # noqa: E402, F401
