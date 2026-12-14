from typing import Any, Callable
from flask import Response, current_app, make_response, redirect, render_template, request, url_for
from flask_login import AnonymousUserMixin, current_user
from flask_babel import get_locale

from app.landing import landing_bp
from app.landing.analytics import get_or_create_visit, is_probable_bot
from app.landing.demo_publication import demo_for_landing
from app.landing.previews import localized_preview, pick_preview
from app.public_copy import copy_for_public_view
from app.utils.db import db


@landing_bp.route('/')
def index():
    """
    Public landing page.
    Redirects authenticated users to dashboard.
    """
    if current_user.is_authenticated:
        from app.modules.service import ModuleService
        if ModuleService.is_module_enabled_for_user(current_user.id, 'words'):
            return redirect(url_for('words.dashboard'))

    return copy_for_public_view('home', render_landing())


def render_landing(*, editorial_preview: bool = False, guest_view: bool = True) -> str:
    # Get platform statistics for social proof
    from sqlalchemy import func

    from app.auth.models import User
    from app.curriculum.learner_messages import starter_action, starter_message
    from app.curriculum.models import LessonProgress
    from app.grammar_lab.models import GrammarTopic
    from app.onboarding.placement_routes import placement_language_supported
    from app.words.models import CollectionWords

    stats = {
        'users': User.query.filter_by(active=True).count(),
        'words': CollectionWords.query.count(),
        'levels': 5,  # A1, A2, B1, B2, C1
        'lessons_completed': db.session.query(func.count(LessonProgress.id)).filter(
            LessonProgress.status == 'completed'
        ).scalar() or 0,
        'grammar_topics': GrammarTopic.query.count(),
    }

    # Word of the Day (deterministic based on date)
    import hashlib
    from datetime import date
    today_seed = int(hashlib.md5(str(date.today()).encode()).hexdigest(), 16)
    _wotd_filter = [
        CollectionWords.frequency_rank > 0,
        CollectionWords.sentences.isnot(None),
        CollectionWords.russian_word.isnot(None),
    ]
    total_words = CollectionWords.query.filter(*_wotd_filter).count()
    word_of_day = None
    if total_words > 0:
        offset = today_seed % total_words
        word_of_day = (
            CollectionWords.query
            .filter(*_wotd_filter)
            .order_by(CollectionWords.frequency_rank.asc(), CollectionWords.id.asc())
            .offset(offset)
            .limit(1)
            .first()
        )

    preview = pick_preview()
    visit = None
    if not editorial_preview and not current_user.is_authenticated and not is_probable_bot(request):
        visit = get_or_create_visit(preview['id'])
    preview_id = visit.preview_id if visit else preview['id']
    localized = not editorial_preview and str(get_locale()) != 'ru'
    if not localized:
        preview = demo_for_landing(preview_id)
    else:
        preview = localized_preview(preview_id)
    show_placement = editorial_preview or placement_language_supported()
    starter = {}
    if not show_placement:
        code = current_user.explanation_locale
        starter = {
            'message': starter_message(code), 'label': starter_action(code),
            'url': (url_for('learn.learn_by_level', level_code='a0') if current_user.onboarding_completed
                    else url_for('onboarding.wizard')),
        }
    recorded_events = ','.join(name for name, timestamp in (
        ('preview_started', visit.started_at if visit else None),
        ('preview_answered', visit.answered_at if visit else None),
        ('registration_clicked', visit.registration_clicked_at if visit else None),
    ) if timestamp is not None)
    return render_template(
        'landing/index.html', stats=stats, word_of_day=word_of_day,
        public_translation_endpoint='landing.index',
        localized=localized, show_placement=show_placement, starter=starter,
        preview=preview, preview_event_url=url_for('landing.preview_event') if visit else '',
        preview_recorded_events=recorded_events,
        **({'current_user': AnonymousUserMixin()} if editorial_preview and guest_view else {}),
    )

@landing_bp.get('/practice/school-a1/')
def school_a1_pilot() -> Response:
    from app.landing.school_a1_pilot import load_package

    return _self_check_page('SCHOOL_A1_PILOT_ENABLED', load_package)


@landing_bp.get('/practice/starter/')
def starter_phonics_pilot() -> Response:
    from app.landing.school_a1_pilot import load_starter

    return _self_check_page('STARTER_PHONICS_PILOT_ENABLED', load_starter)


def _self_check_page(flag: str, load: Callable[[], dict[str, Any]]) -> Response:
    from app.landing.school_a1_pilot import load_assets

    if current_app.config.get(flag):
        stylesheet, script = load_assets()
        response = make_response(render_template(
            'landing/school_a1_pilot.html', package=load(), stylesheet=stylesheet, script=script,
        ))
    else:
        response = make_response('', 404)
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Robots-Tag'] = 'noindex'
    return response
