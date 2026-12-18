# app/curriculum/routes/main.py

import logging
from datetime import UTC, datetime
from urllib.parse import urlencode, urlsplit

from flask_babel import gettext
from flask import Blueprint, Response, abort, flash, g, jsonify, make_response, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required
from sqlalchemy import case
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from app.curriculum.localizations import learner_lesson
from app.curriculum.lesson_observation import record_course_lesson_open
from app.curriculum.lesson_preview import is_admin_lesson_preview
from app.curriculum.lesson_urls import canonical_plan_url
from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.curriculum.security import lesson_or_404, require_lesson_access, visible_modules
from app.utils.db import db

logger = logging.getLogger(__name__)

# Create blueprint for main routes - use curriculum name for compatibility
main_bp = Blueprint('curriculum', __name__)

@main_bp.route('/')
@login_required
def index():
    """Главная страница учебной программы - редирект на /learn/"""
    return redirect('/learn/', code=302)


@main_bp.route('/search')
@login_required
def search():
    """Full-text search over lesson titles and vocabulary words.

    GET /curriculum/search?q=<query>
    Empty query redirects to /learn/.
    """
    from app.grammar_lab.models import GrammarTopic
    from app.words.models import CollectionWords

    q = request.args.get('q', '').strip()[:200]
    if not q:
        return redirect(url_for('learn.learn_index'))

    pattern = f'%{q}%'

    # Search lessons by title (joined with module and level for context)
    lessons = Lessons.query.join(Module).join(CEFRLevel)
    lesson_results = (
        visible_modules(lessons, current_user)
        .filter(Lessons.title.ilike(pattern))
        .options(
            joinedload(Lessons.module).joinedload(Module.level)
        )
        .order_by(CEFRLevel.order, Module.number, Lessons.number, Lessons.id)
        .limit(50)
        .all()
    )

    # Group lessons by module
    modules_map: dict = {}
    for lesson in lesson_results:
        mod = lesson.module
        key = mod.id
        if key not in modules_map:
            modules_map[key] = {
                'module': mod,
                'level_code': mod.level.code,
                'lessons': [],
            }
        modules_map[key]['lessons'].append(lesson)
    lesson_groups = list(modules_map.values())

    # Search vocabulary words by English term
    word_results = (
        CollectionWords.query
        .filter(CollectionWords.english_word.ilike(pattern))
        .order_by(CollectionWords.frequency_rank)
        .limit(30)
        .all()
    )

    # Search grammar topics by title or Russian title
    topic_results = (
        GrammarTopic.query
        .filter(
            GrammarTopic.title.ilike(pattern) | GrammarTopic.title_ru.ilike(pattern)
        )
        .order_by(GrammarTopic.level, GrammarTopic.order)
        .limit(20)
        .all()
    )

    total = len(lesson_results) + len(word_results) + len(topic_results)

    return render_template(
        'curriculum/search.html',
        query=q,
        lesson_groups=lesson_groups,
        word_results=word_results,
        topic_results=topic_results,
        total=total,
    )


# =============================================================================
# НОВЫЕ КРАСИВЫЕ URL МАРШРУТЫ
# =============================================================================

# Создаем новый blueprint для красивых URL
learn_bp = Blueprint('learn', __name__)


@learn_bp.route('/')
@login_required
def learn_index():
    """Главная страница обучения - оптимизированная версия с eager loading"""
    try:
        from app.curriculum.services.curriculum_cache_service import CurriculumCacheService

        # Используем оптимизированный сервис - 3 запроса вместо 1000+
        levels_data = CurriculumCacheService.get_levels_with_progress(current_user.id)
        from app.curriculum.explanation_settings import learner_locale, level_available

        locale = learner_locale(current_user)
        if locale != 'ru' and not current_user.is_admin:
            levels_data = [item for item in levels_data if level_available(item['level'], locale)]
            if not levels_data:
                from app.curriculum.security import unavailable_lesson_response

                return unavailable_lesson_response()

        from app.curriculum.learner_messages import coming_soon_label
        from app.curriculum.progression import unpublished_route_levels

        coming_soon_levels = [] if current_user.is_admin else unpublished_route_levels(current_user, db)
        if not levels_data and not coming_soon_levels:
            flash(gettext('Учебные материалы еще не загружены. Обратитесь к администратору.'), 'info')
            return render_template('curriculum/index.html',
                                 levels_data=[],
                                 recent_activity=[],
                                 total_stats={},
                                 gamification={})

        # Рассчитываем общую статистику
        total_stats = {
            'total_lessons': sum(ld['total_lessons'] for ld in levels_data),
            'completed_lessons': sum(ld['completed_lessons'] for ld in levels_data)
        }
        total_stats['progress_percent'] = round(
            (total_stats['completed_lessons'] / total_stats['total_lessons'] * 100)
            if total_stats['total_lessons'] > 0 else 0
        )

        # Получаем последние активности (1 оптимизированный запрос)
        recent_activity = CurriculumCacheService.get_recent_activity(current_user.id, limit=5)

        # Получаем геймификацию (2 оптимизированных запроса)
        gamification = CurriculumCacheService.get_gamification_stats(current_user.id)

        return render_template('curriculum/index.html',
                             levels_data=levels_data,
                             coming_soon_levels=coming_soon_levels,
                             coming_soon_label=coming_soon_label(locale),
                             recent_activity=recent_activity,
                             total_stats=total_stats,
                             gamification=gamification)

    except Exception as e:
        logger.error(f"Ошибка загрузки curriculum: {str(e)}")
        flash(gettext('Произошла ошибка при загрузке учебной программы.'), 'error')
        return render_template('curriculum/index.html',
                             levels_data=[],
                             recent_activity=[],
                             total_stats={},
                             gamification={})






@learn_bp.post('/error-review/<any(start,check,submit):action>')
@login_required
def error_review_action(action: str) -> Response:
    from app.api.native_activities import (
        check_activity_document, start_activity_document, submit_activity_document,
    )
    from app.api.native_lessons import NativeLessonError, native_error, private_response

    handlers = {'start': start_activity_document, 'check': check_activity_document,
                'submit': submit_activity_document}
    try:
        response = make_response(handlers[action]('error_review', request.get_json(silent=True)))
    except NativeLessonError as error:
        return native_error(error)
    # guided-practice.js binds every opened document to the page's account
    # and treats a document without the same account_id as a switched
    # session. The shared native document carries no account, so stamp the
    # web copy with the authenticated owner, as placement review does.
    payload = response.get_json(silent=True)
    if response.status_code == 200 and isinstance(payload, dict) and payload.get('success') is True:
        response = jsonify(**payload, account_id=str(current_user.id))
    return private_response(response)


@learn_bp.route('/error-review/', methods=['GET'])
@login_required
def error_review_session():
    """Linear-plan error-review session.

    Renders the unresolved quiz-error pool so the user can review and
    resolve them; the page POSTs to ``/api/daily-plan/error-review/complete``
    to mark them resolved and credit the linear slot XP. Reachable via
    the linear plan 4th baseline slot.
    """
    import re as _re

    def _fill_word(question_text: str, correct_answer: str):
        """Extract the word/phrase that fills ___ from the correct sentence."""
        try:
            # Replace any run of underscores with a capture group after escaping
            blank_re = _re.sub(r'_+', r'(.+?)', _re.escape(question_text.strip()))
            m = _re.match(r'^' + blank_re + r'\s*$', correct_answer.strip(), _re.IGNORECASE)
            if m:
                return m.group(1).strip()
        except Exception:
            pass
        return None

    from app.curriculum.routes.public import PUBLIC_CEFR_CODES
    from app.curriculum.security import check_lesson_access
    from app.daily_plan.linear.errors import get_review_pool_grouped, get_unresolved_breakdown
    from app.grammar_lab.models import GrammarTopic

    from uuid import uuid4
    from app.api.native_lessons import private_response
    from app.daily_plan.linear.errors import get_review_pool
    from app.daily_plan.review_replay import requires_review_passage

    if any((error.question_payload or {}).get('review_row') or requires_review_passage(error)
           for error in get_review_pool(current_user.id, db)):
        return private_response(make_response(render_template('curriculum/error_review_practice.html', request_id=str(uuid4()))))

    raw_groups = get_review_pool_grouped(current_user.id, db)
    breakdown = get_unresolved_breakdown(current_user.id, db)
    top_lessons = [
        item for item in breakdown.get('by_lesson', []) if item.get('title')
    ][:3]
    tagged_topics = breakdown.get('by_topic', [])
    public_ids = {
        topic_id for (topic_id,) in db.session.query(GrammarTopic.id).filter(
            GrammarTopic.id.in_([item['id'] for item in tagged_topics if item.get('title')]),
            GrammarTopic.level.in_(PUBLIC_CEFR_CODES),
        )
    } if tagged_topics else set()
    top_topics = [item for item in tagged_topics if item['id'] in public_ids][:3]

    # The unlinked bucket can span modules. Keep each inferred rule beside
    # only its own module's errors and require a single linked topic there.
    unlinked = {}
    groups = []
    for group in raw_groups:
        if group['topic_id'] is not None:
            groups.append((group['topic'], group['errors']))
            continue
        for error in group['errors']:
            module_id = error.lesson.module_id if error.lesson else None
            unlinked.setdefault(module_id, []).append(error)
    fallback = {}
    if module_ids := [module_id for module_id in unlinked if module_id is not None]:
        for module_id, topic_id in db.session.query(Lessons.module_id, Lessons.grammar_topic_id).filter(
            Lessons.module_id.in_(module_ids),
            Lessons.type.in_(['grammar', 'language_focus']),
            Lessons.grammar_topic_id.isnot(None),
        ).distinct():
            fallback.setdefault(module_id, []).append(topic_id)
    for module_id, errors in unlinked.items():
        ids = fallback.get(module_id, [])
        groups.append((db.session.get(GrammarTopic, ids[0]) if len(ids) == 1 else None, errors))

    topic_groups = []
    source_links = {}
    for topic, errors in groups:
        if topic is not None and topic.level not in PUBLIC_CEFR_CODES:
            topic = None
        content = (topic.content or {}) if topic is not None else {}
        grammar_url = url_for('grammar_lab.topic_detail', slug=topic.slug) if topic is not None else None
        theory_text = (topic.telegram_summary or content.get('introduction')) if topic is not None else None
        topic_title = (topic.title_ru or topic.title) if topic is not None else None
        common_mistakes = (content.get('common_mistakes') or [])[:2]
        sources = {}
        errors_display = []
        for e in errors:
            p = e.question_payload or {}
            user_ans = p.get('user_answer', '')
            correct_ans = p.get('correct_answer') or ''
            # Skip matching errors with no meaningful data (empty arrows)
            if user_ans == 'completed' and isinstance(correct_ans, str) and '→' in correct_ans:
                pairs = [seg.strip() for seg in correct_ans.split(',')]
                if all(seg in ('→', '') for seg in pairs):
                    continue
            # Format arrow-pair strings (translation/matching) as a list
            formatted_correct = correct_ans
            if isinstance(correct_ans, str) and ' → ' in correct_ans and ',' in correct_ans:
                formatted_correct = [seg.strip() for seg in correct_ans.split(',') if seg.strip()]
            # Extract just the missing word whenever the question has a blank
            fw = None
            q_text = p.get('question_text', '') or ''
            c_str = correct_ans if isinstance(correct_ans, str) else ''
            if '_' in q_text and c_str:
                fw = _fill_word(q_text, c_str)
            source = e.lesson
            if source is not None and source.id not in sources and source.title:
                if source.id not in source_links:
                    source_links[source.id] = url_for('learn.lesson_by_id', lesson_id=source.id) if check_lesson_access(source.id) else None
                sources[source.id] = {'title': source.title, 'url': source_links[source.id]}
            errors_display.append({
                'id': e.id,
                'payload': {**p, 'correct_answer': formatted_correct, 'fill_word': fw},
            })

        if not errors_display:
            continue
        topic_groups.append({
            'topic_title': topic_title,
            'grammar_url': grammar_url,
            'theory_text': theory_text,
            'common_mistakes': common_mistakes,
            'topic_content': content,
            'sources': list(sources.values()),
            'errors': errors_display,
        })

    return render_template(
        'curriculum/error_review.html',
        topic_groups=topic_groups,
        total_errors=sum(len(group['errors']) for group in topic_groups),
        top_lessons=top_lessons,
        top_topics=top_topics,
    )


@learn_bp.route('/phrase-review/', methods=['GET'])
@login_required
def phrase_review_session():
    """Render the optional phrase-retrieval activity from the daily plan."""
    from app.daily_plan.items.phrase_review import (
        get_phrase_review_items,
        phrase_review_title,
    )

    items = get_phrase_review_items(current_user.id, db)
    # Keep the server-side answer key for the completion endpoint.  The
    # template receives only prompts, never the expected English phrases.
    session['daily_phrase_review_items'] = items
    # Same wording helper as the plan card (DP-047): the pool can hold fewer
    # than three phrases, and a page hardcoding «3 фразы» above «Фраза 1 из 1»
    # contradicts the card the user just clicked.
    return render_template(
        'curriculum/phrase_review.html',
        items=items,
        page_title=phrase_review_title(len(items)),
    )


def _learn_slash_redirect():
    parts = urlsplit(request.full_path)
    canonical = parts._replace(path=request.script_root + parts.path + '/')
    return redirect(canonical.geturl(), code=308)


@learn_bp.route('/<string:level_code>/', strict_slashes=False)
@login_required
def learn_by_level(level_code):
    """Страница уровня: /learn/a1/, /learn/a2/ и т.д."""
    from app.curriculum.routes.public import PUBLIC_COURSE_CODES
    from app.curriculum.services.curriculum_cache_service import CurriculumCacheService

    # Валидация и нормализация кода уровня
    level_code_upper = level_code.upper()
    if level_code_upper not in PUBLIC_COURSE_CODES:
        flash(gettext('Уровень не найден'), 'error')
        return redirect(url_for('learn.learn_index'))
    levels = visible_modules(CEFRLevel.query.join(Module), current_user)
    level = levels.filter(CEFRLevel.code == level_code_upper).first()
    if level is None:
        # D40: a level the learner's edition has not published yet is «скоро», not 404.
        from app.curriculum.progression import unpublished_route_levels

        waiting = None if current_user.is_admin else next(
            (row for row in unpublished_route_levels(current_user, db) if row.code == level_code_upper), None,
        )
        if waiting is None:
            abort(404)
        if not request.path.endswith('/'):
            return _learn_slash_redirect()
        from app.curriculum.explanation_settings import learner_locale
        from app.curriculum.learner_messages import coming_soon_messages

        heading, body = coming_soon_messages(learner_locale(current_user), waiting.code)
        return render_template('curriculum/level_coming_soon.html', level=waiting, heading=heading, body=body)
    from app.curriculum.explanation_settings import learner_locale, level_available
    from app.curriculum.security import unavailable_lesson_response

    if not current_user.is_admin and not level_available(level, learner_locale(current_user)):
        return unavailable_lesson_response()
    if not request.path.endswith('/'):
        return _learn_slash_redirect()

    try:
        # Получаем все данные через существующий сервис и фильтруем
        levels_data = CurriculumCacheService.get_levels_with_progress(current_user.id)
        level_data = next((ld for ld in levels_data if ld['level'].code == level_code_upper), None)

        if not level_data:
            flash(gettext('Данные уровня не найдены'), 'error')
            return redirect(url_for('learn.learn_index'))

        # Преобразуем данные в формат для шаблона level_modules.html
        modules = [m['module'] for m in level_data['modules']]
        user_module_progress = {
            m['module'].id: {
                'total_lessons': m['total_lessons'],
                'completed_lessons': m['completed_lessons'],
                'progress_percent': m['progress_percent'],
                'percentage': m['progress_percent'],  # alias для шаблона
                'is_accessible': m['is_available'],
                'is_completed': m['progress_percent'] == 100,
                'is_locked': not m['is_available'],
                'is_current': m['is_available'] and m['progress_percent'] > 0 and m['progress_percent'] < 100
            }
            for m in level_data['modules']
        }

        level_stats = {
            'total_lessons': level_data['total_lessons'],
            'completed_lessons': level_data['completed_lessons'],
            'progress_percent': level_data['progress_percent'],
            'total_modules': len(modules),
            'completed_modules': sum(1 for m in level_data['modules'] if m['progress_percent'] == 100),
            'estimated_hours': level_data.get('estimated_time', 0) // 60
        }

        # Находим следующий урок
        next_lesson_info = None
        if level_data.get('next_lesson'):
            next_lesson_info = {'lesson': level_data['next_lesson']}

        return render_template('curriculum/level_modules.html',
                             level=level,
                             modules=modules,
                             user_module_progress=user_module_progress,
                             level_stats=level_stats,
                             next_lesson_info=next_lesson_info)

    except Exception as e:
        logger.error(f"Ошибка загрузки уровня {level_code}: {str(e)}")
        flash(gettext('Произошла ошибка при загрузке уровня.'), 'error')
        return redirect(url_for('learn.learn_index'))


@learn_bp.route('/<string:level_code>/module-<int:module_number>/', strict_slashes=False)
@login_required
def learn_by_module(level_code, module_number):
    """Страница модуля: /learn/a1/module-1/ - показывает список уроков модуля"""
    level_code_upper = level_code.upper()
    from app.curriculum.progression import learner_route

    modules = visible_modules(Module.query, current_user)
    candidates = (modules.options(joinedload(Module.lessons)).join(CEFRLevel)
                  .filter(CEFRLevel.code == level_code_upper, Module.number == module_number))
    requested = request.args.get('module_id', type=int)
    if requested is not None:
        # A history card names its module: another edition or a retired v1 module
        # the learner studied (visible_modules applies those rules), 404 otherwise.
        module = candidates.filter(Module.id == requested).first_or_404()
    else:
        # v1 and v2 can both be published at one position (D40): the learner's own
        # edition wins; the other one is reachable only through their own history.
        own_edition = case((learner_route(current_user, db), 0), else_=1)
        module = candidates.order_by(Module.is_published.desc(), own_edition, Module.id).first_or_404()

    if not request.path.endswith('/'):
        return _learn_slash_redirect()

    from app.curriculum.explanation_settings import learner_locale, level_available
    from app.curriculum.security import unavailable_lesson_response

    locale = learner_locale(current_user)
    if not current_user.is_admin and not level_available(module.level, locale):
        return unavailable_lesson_response()

    # Сортируем уроки по номеру
    sorted_lessons = sorted(module.lessons, key=lambda row: (row.number, row.id))
    if locale != 'ru' and not current_user.is_admin:
        sorted_lessons = [presentation for lesson in sorted_lessons
                          if (presentation := learner_lesson(lesson, locale)) is not None]


    if not sorted_lessons:
        flash(gettext('В модуле нет уроков'), 'info')
        return redirect(url_for('learn.learn_by_level', level_code=level_code))

    # Получаем прогресс пользователя по урокам этого модуля
    lesson_ids = [l.id for l in sorted_lessons]
    user_progress = LessonProgress.query.filter(
        LessonProgress.user_id == current_user.id,
        LessonProgress.lesson_id.in_(lesson_ids)
    ).all()

    # Создаём словарь прогресса
    user_lesson_progress = {p.lesson_id: p for p in user_progress}

    # Resolve module locks once for the page, including a final at a level boundary.
    module_lock_reason = None
    placed_past_module = False
    history_access = None
    if not current_user.is_admin:
        from app.curriculum.progression import CourseProgression

        route = CourseProgression(current_user.id, db)
        # History of a retired v1 module: only finished lessons; of the other
        # edition: lessons with the learner's own progress (D40, 3.6).
        if not module.is_published:
            history_access = 'completed'
        elif not route.floor.on_route(module):
            history_access = 'own'
    if not current_user.is_admin and history_access is None:
        placed_past_module = (route.floor.entry is not None and route.floor.on_route(module)
                              and route.floor.below_floor(module))
        reasons = route.blockers(module)
        if reasons:
            module_lock_reason = ' '.join(reasons)
        elif module.number > 1 and not route.allows(module):
            prev_module = Module.query.filter(
                Module.is_published, route.floor.route(),
                Module.level_id == module.level_id, Module.number < module.number,
            ).order_by(Module.number.desc()).first()
            if prev_module is not None:
                progress = prev_module._get_module_completion(current_user.id, prev_module.id)
                module_lock_reason = (
                    f'Завершите модуль {prev_module.number}: {prev_module.title} '
                    f'({progress["progress_percent"]}% из 80% нужных)'
                )

    # Экстерн доступен на открытом, не завершённом модуле с достаточным
    # пулом вопросов. Дешёвый путь: completion из уже загруженного
    # прогресса, вопросы из eager-loaded уроков, +1 query на попытки —
    # страница модуля держит бюджет запросов (test_n1_performance).
    test_out_available = False
    if (locale == 'ru' and module_lock_reason is None and module.curriculum_version == 1
            and history_access is None):
        try:
            from app.curriculum.services.test_out import (
                TEST_OUT_MIN_QUESTIONS,
                collect_module_questions,
                test_out_attempts_block,
            )
            completed_count = sum(
                1 for p in user_lesson_progress.values() if p.status == 'completed'
            )
            if (
                completed_count < len(sorted_lessons)
                and len(collect_module_questions(module)) >= TEST_OUT_MIN_QUESTIONS
                and not test_out_attempts_block(current_user.id, module.id, db)
            ):
                test_out_available = True
        except Exception:
            logger.exception("test-out state failed for module %s", module.id)

    rehearsal_available = False
    if locale == 'ru' and level_code_upper == 'A1' and module.number == 3 and module_lock_reason is None:
        from sqlalchemy.exc import SQLAlchemyError

        from app.landing.rehearsal_content import published_rehearsal
        try:
            rehearsal_available = bool(published_rehearsal()[0])
        except SQLAlchemyError:
            db.session.rollback()
            logger.warning('Cannot load the clothing rehearsal on the module page')

    from app.curriculum.explanation_settings import english_offer

    return render_template(
        'curriculum/module_lessons.html',
        module=module,
        lessons=sorted_lessons,
        user_lesson_progress=user_lesson_progress,
        module_lock_reason=module_lock_reason,
        placed_past_module=placed_past_module,
        history_access=history_access,
        admin_preview=getattr(current_user, 'is_admin', False),
        test_out_available=test_out_available,
        rehearsal_available=rehearsal_available,
        **(english_offer(current_user, module) if module_lock_reason is None or current_user.is_admin else {}),
    )


@learn_bp.post('/module/<int:module_id>/english-offer')
@login_required
def respond_to_english_offer(module_id):
    from app.curriculum.explanation_settings import answer_offer

    answer = request.form.get('accepted')
    if answer not in {'yes', 'no'}:
        abort(400, 'Укажите ответ на предложение.')
    try:
        answer_offer(current_user.id, module_id, answer == 'yes')
        db.session.commit()
    except ValueError as error:
        db.session.rollback()
        abort(400, str(error))
    module = db.session.get(Module, module_id)
    if module is None:
        return redirect(url_for('learn.learn_index'), code=303)
    return redirect(url_for('learn.learn_by_module', level_code=module.level.code.lower(),
                            module_number=module.number), code=303)


_PLAN_LESSON_SOURCES = frozenset({'linear_plan', 'linear_plan_card'})


def _plan_entry_redirect(lesson: Lessons, *, completed: bool) -> Response | None:
    """Resolve a marked lesson URL against the same action used on the dashboard."""
    from app.achievements.streak_service import compute_plan_steps
    from app.daily_plan.action_selection import next_unified_item
    from app.daily_plan.linear.lesson_context import PLAN_FROM_VALUE, plan_lesson_slot
    from app.daily_plan.service import get_daily_plan_unified
    from app.telegram.queries import get_daily_summary
    from app.utils.time_utils import get_user_timezone_name

    receipt_id = request.args.get('attempt') or request.args.get('retry_from')
    if lesson.type == 'final_test' and receipt_id:
        from app.curriculum.final_exam import has_owned_receipt

        if has_owned_receipt(lesson.id, receipt_id):
            return None

    tz = get_user_timezone_name(current_user.id, db.session)
    plan = get_daily_plan_unified(current_user.id, tz=tz)
    member = plan_lesson_slot(plan, lesson.id)
    summary = get_daily_summary(current_user.id, tz=tz)
    completion, *_ = compute_plan_steps(plan, summary)
    current = next_unified_item(plan, completion)
    path = url_for('learn.lesson_by_id', lesson_id=lesson.id)
    href = canonical_plan_url((current or {}).get('url') or '')
    destination = urlsplit(href)
    same_lesson = destination.path.rstrip('/') == path.rstrip('/') and not (destination.scheme or destination.netloc)

    # A confirmed result from today's plan remains viewable after completion.
    if same_lesson or (completed and member is not None):
        args = request.args.copy()
        slot = (current if same_lesson else member) or {}
        if args.get('from') == PLAN_FROM_VALUE and (args.get('slot') or not slot.get('kind')):
            return None
        args.setlist('from', [PLAN_FROM_VALUE])
        if slot.get('kind') and not args.get('slot'):
            args.setlist('slot', [slot['kind']])
        return redirect(f'{path}?{urlencode(list(args.items(multi=True)))}')

    if href.startswith('/') and not (destination.scheme or destination.netloc or href.startswith('//')):
        return redirect(href)
    return redirect(url_for('words.dashboard'))


def _course_entry_redirect(lesson: Lessons) -> Response | None:
    """Find the module's first unfinished lesson with ordinary course access."""
    from app.curriculum.progression import user_course_floor
    from app.curriculum.service import current_course_lesson

    if user_course_floor(current_user.id, db).skips(lesson.module):
        return None
    current = current_course_lesson(lesson.module_id, current_user.id)
    if current is not None and current.id != lesson.id:
        return redirect(url_for('learn.lesson_by_id', lesson_id=current.id))
    return None


@learn_bp.route('/<int:lesson_id>/', methods=['GET', 'POST'], strict_slashes=False)
@login_required
def lesson_by_id(lesson_id: int) -> Response | str:
    if not request.path.endswith('/'):
        lesson_or_404(lesson_id)
        return _learn_slash_redirect()

    if request.method in ('GET', 'HEAD'):
        return _lesson_page(lesson_id)
    if is_admin_lesson_preview():
        abort(405)
    return _render_lesson_by_id(lesson_id=lesson_id)


def _lesson_page(lesson_id: int) -> Response:
    from app.curriculum.explanation_settings import learner_locale, lesson_available
    from app.curriculum.security import unavailable_lesson_response
    from app.daily_plan.quiz_corrections import correction_state, issued_correction_lesson

    preview = is_admin_lesson_preview()
    lesson = None if preview else lesson_or_404(lesson_id)
    learner_page = lesson is not None and (not current_user.is_admin or lesson.module.is_published)
    render_kwargs: dict = {}
    if learner_page:
        progress = LessonProgress.query.filter_by(user_id=current_user.id, lesson_id=lesson.id).first()
        correction = issued_correction_lesson(lesson, progress)
        if correction is None and not current_user.is_admin and not lesson_available(
                lesson, learner_locale(current_user)):
            return unavailable_lesson_response()
        entry = _lesson_page_redirect(lesson, progress, correction)
        if entry is not None:
            return entry
        if correction is not None:
            render_kwargs = {
                'correction': correction,
                'correction_attempt': correction_state(progress)['attempt_id'],
            }

    response = make_response(_render_lesson_by_id(lesson_id=lesson_id, **render_kwargs))
    opening_deferred = g.pop('course_lesson_open_deferred', False)
    if preview:
        response.cache_control.private = True
        response.cache_control.no_store = True
    if (learner_page and not opening_deferred and request.method == 'GET' and response.status_code == 200
            and record_course_lesson_open(lesson)):
        db.session.commit()
    return response


def _lesson_page_redirect(lesson: Lessons, progress, correction) -> Response | None:
    source = request.args.get('from')
    plan_entry = source == 'linear_plan' or request.args.get('source') in _PLAN_LESSON_SOURCES
    completed = progress is not None and progress.status == 'completed'
    if plan_entry:
        return _plan_entry_redirect(lesson, completed=completed)
    # Resume the learner's own draft from the reminder; a pending correction
    # reopens in the presentation it was issued in.
    resume_draft = source == 'lesson_unfinished' and progress is not None
    return None if completed or resume_draft or correction is not None else _course_entry_redirect(lesson)


@require_lesson_access
def _render_lesson_by_id(
    lesson_id: int, *, correction: Lessons | None = None, correction_attempt: str | None = None,
) -> Response | str:
    """Прямой рендер урока: /learn/{lesson_id}/"""
    if correction is not None:
        from app.curriculum.routes.guided_practice import render_practice

        return render_practice(correction, resume_correction=True)

    from app.curriculum.routes.card_lessons import render_card_lesson
    from app.curriculum.routes.grammar_quiz_lessons import (
        render_final_test_results,
        render_final_test_lesson,
        render_grammar_lesson,
        render_quiz_lesson,
    )
    from app.curriculum.routes.lessons import (
        READING_LESSON_TYPES,
        audio_fill_blank_lesson,
        collocation_matching_lesson,
        dictation_lesson,
        idiom_lesson,
        pronunciation_lesson,
        sentence_completion_lesson,
        sentence_correction_lesson,
        shadow_reading_lesson,
        translation_lesson,
        writing_prompt_lesson,
    )
    from app.curriculum.routes.vocabulary_lessons import (
        listening_immersion_lesson,
        render_matching_lesson,
        render_text_lesson,
        render_vocabulary_lesson,
    )

    lesson = learner_lesson(Lessons.query.get_or_404(lesson_id))
    page_request = request.method in ('GET', 'HEAD')
    preview = is_admin_lesson_preview()
    content_required_types = {'vocabulary', 'flashcards', 'grammar', 'matching', 'text', 'reading',
                              'listening_immersion', 'quiz', 'ordering_quiz', 'translation_quiz', 'listening_quiz',
                              'dialogue_completion_quiz', 'listening_immersion_quiz', 'final_test'}
    if page_request and not lesson.content:
        from app.curriculum.constants import is_objective_practice
        v2 = lesson.module.curriculum_version == 2
        if lesson.type == 'final_test' or is_objective_practice(lesson) or (v2 and lesson.type in content_required_types):
            status = 422 if v2 else 200
            return make_response(render_template('curriculum/lessons/empty_content.html', lesson=lesson), status)
    if page_request and lesson.type == 'final_test':
        if not preview and request.args.get('lesson_result') == '1':
            return render_final_test_results(lesson)
        # Final keys must never return through the old browser renderer, even
        # for a bookmarked ?ui=legacy URL or a pre-rollout draft.
        from app.curriculum.routes.guided_practice import render_practice
        return render_practice(lesson)
    from app.curriculum.constants import QUIZ_FAMILY

    if lesson.type in QUIZ_FAMILY:
        if not page_request:
            return jsonify(success=False, error='lesson_changed'), 409
        from app.curriculum.routes.guided_practice import render_practice

        return render_practice(lesson)
    if page_request and (preview or request.args.get('ui') != 'legacy'):
        from app.curriculum.constants import is_objective_practice
        if is_objective_practice(lesson):
            from app.curriculum.routes.guided_practice import render_practice, uses_legacy_practice
            if preview or not uses_legacy_practice(lesson):
                return render_practice(lesson)
    if request.method == 'POST' and lesson.type == 'grammar':
        from app.curriculum.routes.lessons import (
            _guided_grammar_revision_error, _locked_grammar_submission_lesson,
        )

        lesson = _locked_grammar_submission_lesson(lesson)
        revision_error = _guided_grammar_revision_error(lesson, request.form)
        if revision_error:
            return revision_error
    specialized_views = {
        'dictation': dictation_lesson,
        'audio_fill_blank': audio_fill_blank_lesson,
        'translation': translation_lesson,
        'sentence_correction': sentence_correction_lesson,
        'writing_prompt': writing_prompt_lesson,
        'sentence_completion': sentence_completion_lesson,
        'collocation_matching': collocation_matching_lesson,
        'shadow_reading': shadow_reading_lesson,
        'pronunciation': pronunciation_lesson,
        'idiom': idiom_lesson,
        'listening_immersion': listening_immersion_lesson,
    }
    specialized_view = specialized_views.get(lesson.type)
    if specialized_view and not page_request:
        abort(405)

    # Guided POST persists progress only after revision validation and grading;
    # keep the lesson lock until that transaction commits.
    guided_post = (request.method == 'POST' and lesson.type == 'grammar'
                   and isinstance(lesson.content, dict)
                   and bool(lesson.content.get('guided_catalog_digest')))
    # Reading submissions also create progress under the access check and learner lock.
    reading_post = request.method == 'POST' and lesson.type in READING_LESSON_TYPES
    if not (preview or guided_post or reading_post
            or (page_request and current_user.is_admin and not lesson.module.is_published)):
        # Get or create user progress
        progress = LessonProgress.query.filter_by(
            user_id=current_user.id,
            lesson_id=lesson.id
        ).first()

        # A retry starts a new presentation without resetting earned progress.
        from app.curriculum.routes.lessons import maybe_reset_lesson_progress
        maybe_reset_lesson_progress(progress)

        if not progress:
            try:
                progress = LessonProgress(
                    user_id=current_user.id,
                    lesson_id=lesson.id,
                    status='in_progress',
                    started_at=datetime.now(UTC),
                    last_activity=datetime.now(UTC)
                )
                db.session.add(progress)
                db.session.commit()
            except IntegrityError:
                # Concurrent request already created the row — fetch it
                db.session.rollback()
                progress = LessonProgress.query.filter_by(
                    user_id=current_user.id,
                    lesson_id=lesson.id,
                ).first()
            except Exception as e:
                logger.error(f"Error creating lesson progress: {str(e)}")
                db.session.rollback()
                flash(gettext('Ошибка при создании прогресса урока'), 'error')
                return redirect('/learn/')
        else:
            if progress.status != 'completed':
                progress.last_activity = datetime.now(UTC)
                db.session.commit()

    if specialized_view:
        return specialized_view(lesson_id=lesson_id)

    # Маппинг типов уроков на render-функции
    render_map = {
        'vocabulary': render_vocabulary_lesson,
        'flashcards': render_vocabulary_lesson,
        'grammar': render_grammar_lesson,
        'matching': render_matching_lesson,
        'text': render_text_lesson,
        'reading': render_text_lesson,
        'card': render_card_lesson,
        'final_test': render_final_test_lesson,
        # Quiz-based lessons
        'quiz': render_quiz_lesson,
        'ordering_quiz': render_quiz_lesson,
        'translation_quiz': render_quiz_lesson,
        'listening_quiz': render_quiz_lesson,
        'dialogue_completion_quiz': render_quiz_lesson,
        'listening_immersion_quiz': render_text_lesson,
    }

    render_func = render_map.get(lesson.type)
    if not render_func:
        flash(f'Неизвестный тип урока: {lesson.type}', 'error')
        return redirect('/learn/')

    # Validate that lesson has content before rendering (card lessons may use collection_id)
    if lesson.type in content_required_types and not lesson.content:
        logger.warning(f"Lesson {lesson.id} ({lesson.type}) has no content")
        return render_template('curriculum/lessons/empty_content.html', lesson=lesson)

    return render_func(lesson)
