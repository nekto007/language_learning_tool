"""Country shares of learners and visitors for the admin acquisition page.

Country codes come from the offline GeoIP lookup (see app/geoip); VPN users skew them,
so the timezone share is shown next to them as a VPN-independent proxy.
"""
from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.auth.models import User
from app.geoip.models import CountryVisitDaily

HOME_COUNTRY = 'RU'
UNKNOWN_COUNTRY = 'ZZ'
WINDOW_DAYS = 30
SIGNUP_MONTHS = 12

RUSSIAN_TIMEZONES = frozenset({
    'Europe/Moscow', 'Europe/Kaliningrad', 'Europe/Samara', 'Europe/Volgograd', 'Europe/Kirov',
    'Europe/Astrakhan', 'Europe/Saratov', 'Europe/Ulyanovsk', 'Asia/Yekaterinburg', 'Asia/Omsk',
    'Asia/Novosibirsk', 'Asia/Barnaul', 'Asia/Tomsk', 'Asia/Novokuznetsk', 'Asia/Krasnoyarsk',
    'Asia/Irkutsk', 'Asia/Chita', 'Asia/Yakutsk', 'Asia/Khandyga', 'Asia/Vladivostok',
    'Asia/Ust-Nera', 'Asia/Magadan', 'Asia/Sakhalin', 'Asia/Srednekolymsk', 'Asia/Kamchatka',
    'Asia/Anadyr',
})


def _share(part: int, total: int) -> float:
    return round(part * 100 / total, 1) if total else 0.0


def _breakdown(counts: dict[str, int]) -> dict:
    """RU vs non-RU summary plus per-country rows. Unknown ('ZZ') stays out of the RU/non-RU split."""
    known = {c: n for c, n in counts.items() if c != UNKNOWN_COUNTRY}
    known_total = sum(known.values())
    ru = known.get(HOME_COUNTRY, 0)
    total = known_total + counts.get(UNKNOWN_COUNTRY, 0)
    rows = [
        {'country': c, 'count': n, 'share': _share(n, total)}
        for c, n in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ]
    return {
        'total': total,
        'known_total': known_total,
        'unknown': counts.get(UNKNOWN_COUNTRY, 0),
        'ru': ru,
        'non_ru': known_total - ru,
        'ru_share': _share(ru, known_total),
        'non_ru_share': _share(known_total - ru, known_total),
        'rows': rows,
    }


def get_country_stats(db_session: Session, today: date | None = None) -> dict:
    today = today or date.today()
    since = today - timedelta(days=WINDOW_DAYS - 1)

    active_rows = (
        db_session.query(User.last_seen_country, func.count(User.id))
        .filter(User.last_seen_country_at >= since, User.last_seen_country.isnot(None))
        .group_by(User.last_seen_country)
        .all()
    )
    active = _breakdown({country: int(n) for country, n in active_rows})

    month_start = today.replace(day=1)
    first_month = month_start
    for _ in range(SIGNUP_MONTHS - 1):
        first_month = (first_month - timedelta(days=1)).replace(day=1)
    month = func.date_trunc('month', User.created_at)
    signup_rows = (
        db_session.query(month, User.signup_country, func.count(User.id))
        .filter(User.signup_country.isnot(None), User.created_at >= first_month)
        .group_by(month, User.signup_country)
        .all()
    )
    by_month: dict[str, dict[str, int]] = {}
    for stamp, country, n in signup_rows:
        by_month.setdefault(stamp.strftime('%Y-%m'), {})[country] = int(n)
    signups = [{'month': key, **_breakdown(by_month[key])} for key in sorted(by_month, reverse=True)]

    visit_rows = (
        db_session.query(CountryVisitDaily.country, func.sum(CountryVisitDaily.visits))
        .filter(CountryVisitDaily.day >= since)
        .group_by(CountryVisitDaily.country)
        .all()
    )
    visits = _breakdown({country: int(n) for country, n in visit_rows})

    tz_rows = (
        db_session.query(User.timezone, func.count(User.id))
        .filter(User.last_seen_country_at >= since, User.timezone.isnot(None))
        .group_by(User.timezone)
        .all()
    )
    tz_total = sum(int(n) for _, n in tz_rows)
    tz_outside = sum(int(n) for tz, n in tz_rows if tz not in RUSSIAN_TIMEZONES)

    return {
        'window_days': WINDOW_DAYS,
        'active': active,
        'signups': signups,
        'visits': visits,
        'timezone': {
            'total': tz_total,
            'outside_ru': tz_outside,
            'outside_ru_share': _share(tz_outside, tz_total),
        },
    }
