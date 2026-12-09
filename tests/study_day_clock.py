"""Repeat study-day assertions on both sides of the UTC rollover."""
from collections.abc import Iterator
from datetime import datetime, timedelta

import pytest
from freezegun import freeze_time

from app.utils.time_utils import study_day_bounds_utc


@pytest.fixture(
    params=['2026-08-29T00:30:00+00:00', '2026-08-29T12:00:00+00:00'],
    ids=['0030-utc', '1200-utc'],
)
def study_day_clock(request: pytest.FixtureRequest) -> Iterator[None]:
    with freeze_time(request.param):
        yield


def past_study_day_utc(days_ago: int) -> datetime:
    """Return a naive UTC timestamp inside the chosen past study day."""
    start, _ = study_day_bounds_utc('UTC', offset_days=-days_ago)
    return start.replace(tzinfo=None) + timedelta(hours=10)
