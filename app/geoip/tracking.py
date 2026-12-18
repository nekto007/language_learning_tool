"""Request hooks that record a country code (never an address) for learners and anonymous visitors."""
from __future__ import annotations

import logging
from datetime import UTC, date, datetime

from flask import Flask, current_app, request, session
from flask_login import current_user
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.geoip.lookup import geoip_available, lookup_country
from app.geoip.models import CountryVisitDaily
from app.utils.db import db
from app.utils.time_utils import study_day_date_for_tz

logger = logging.getLogger(__name__)

SESSION_FLAG = 'cv_day'

_SKIP_PATH_PREFIXES = ('/static/', '/api/', '/admin', '/health', '/telegram', '/_')
_SKIP_ENDPOINTS = {None, 'static', 'health'}
_BOT_MARKERS = (
    'bot', 'crawler', 'spider', 'slurp', 'curl/', 'wget/', 'python-requests', 'httpclient',
    'headless', 'facebookexternalhit', 'preview', 'monitor', 'uptime', 'scrapy',
    'python', 'java/', 'go-http', 'okhttp', 'libwww', 'libcurl', 'axios', 'node-fetch', 'aiohttp',
    'apache-http', 'postman', 'insomnia', 'selenium', 'puppeteer', 'playwright', 'phantomjs',
    'lighthouse', 'pingdom', 'scanner', 'validator', 'yandex', 'facebook', 'whatsapp', 'discord',
    'slack', 'twitter', 'embedly', 'http-client', 'fetch/', 'scraper', 'archiver', 'semrush', 'ahrefs',
)
SEEN_FLAG = 'cv_seen'


def is_bot_user_agent(user_agent: str | None) -> bool:
    ua = (user_agent or '').strip().lower()
    return not ua or any(marker in ua for marker in _BOT_MARKERS)


def client_country() -> str | None:
    """Country of the request's client address, as resolved by the trusted proxy setup.

    ``request.remote_addr`` already carries the single trusted X-Forwarded-For hop
    (see app/middleware/proxy.py); raw forwarding headers are never read here.
    """
    return lookup_country(request.remote_addr)


def record_learner_country(user, today: date) -> bool:
    """Set last_seen_country once per study day. Returns True when a write happened."""
    if user.last_seen_country_at == today:
        return False
    country = client_country()
    if country is None:
        return False
    user.last_seen_country = country
    user.last_seen_country_at = today
    db.session.commit()
    return True


def record_anonymous_visit(today: date) -> bool:
    """Count one visit per browser session and UTC day. Returns True when counted."""
    if session.get(SESSION_FLAG) == today.isoformat():
        return False
    country = client_country()
    if country is None:
        return False
    stmt = pg_insert(CountryVisitDaily).values(day=today, country=country, visits=1)
    stmt = stmt.on_conflict_do_update(
        index_elements=['day', 'country'],
        set_={'visits': CountryVisitDaily.visits + 1},
    )
    db.session.execute(stmt)
    db.session.commit()
    session[SESSION_FLAG] = today.isoformat()
    return True


def _is_countable_guest_request() -> bool:
    if 'text/html' not in (request.headers.get('Accept') or '').lower():
        return False
    return not is_bot_user_agent(request.headers.get('User-Agent'))


def track_country() -> None:
    if request.method != 'GET' or request.endpoint in _SKIP_ENDPOINTS:
        return None
    path = request.path or ''
    if path.startswith(_SKIP_PATH_PREFIXES):
        return None
    try:
        if not geoip_available():
            return None
        if current_user.is_authenticated:
            today = study_day_date_for_tz(current_user.timezone or 'UTC')
            record_learner_country(current_user._get_current_object(), today)
        elif _is_countable_guest_request():
            if current_app.config.get('SESSION_COOKIE_NAME', 'session') not in request.cookies:
                # First contact: issue our cookie but do not count. Most crawlers never send it back.
                session[SEEN_FLAG] = 1
            else:
                record_anonymous_visit(datetime.now(UTC).date())
    except Exception:
        db.session.rollback()
        logger.warning('Country tracking failed', exc_info=True)
    return None


def init_country_tracking(app: Flask) -> None:
    app.before_request(track_country)


def stamp_signup_country(user) -> None:
    """Record the signup country (and the first 'last seen') on a user being created."""
    try:
        if not geoip_available():
            return
        country = client_country()
        if country is None:
            return
        user.signup_country = country
        user.last_seen_country = country
        user.last_seen_country_at = study_day_date_for_tz(user.timezone or 'Europe/Moscow')
    except Exception:
        logger.warning('Signup country lookup failed', exc_info=True)


def track_api_learner_country(user) -> None:
    """Once-per-study-day country stamp for a bearer-authenticated learner. Never raises."""
    try:
        if not geoip_available():
            return
        record_learner_country(user, study_day_date_for_tz(user.timezone or 'UTC'))
    except Exception:
        db.session.rollback()
        logger.warning('Country tracking failed on the API path', exc_info=True)
