"""Shared selection of the next existing unified-plan item.

Selection does not assemble a plan, change its frozen contents, or decide
whether a separate presentation surface should unlock optional activities.
Callers provide the authoritative plan and computed completion map.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any



def is_waiting_srs_item(item: Mapping[str, Any], *, now: datetime | None = None) -> bool:
    """A scheduled SRS pause defers navigation without completing or skipping the item."""
    if item.get('id') != 'srs:global':
        return False
    value = (item.get('data') or {}).get('waiting_until')
    if not isinstance(value, str):
        return False
    try:
        until = datetime.fromisoformat(value)
    except ValueError:
        return False
    return until.tzinfo is not None and until > (now if now is not None else datetime.now(UTC))


def next_unified_item(
    plan: Mapping[str, Any],
    completion: Mapping[str, bool] | None,
    *,
    required_only: bool = False,
) -> dict[str, Any] | None:
    """Return the first actionable required/optional item without mutation.

    The original item is returned, preserving identity, its resume URL, and
    all query parameters. Completed, skipped, blocked, and URL-less items
    are ignored. A pause wins over any stale items left in the payload.
    """
    metadata = plan.get('_plan_meta') or {}
    if plan.get('mode') == 'paused' or metadata.get('effective_mode') == 'paused':
        return None

    completion = completion or {}
    items = plan.get('required') or []
    if not required_only:
        items = items + (plan.get('optional') or [])
    now = datetime.now(UTC)
    for item in items:
        if (
            not completion.get(item.get('id', ''), False)
            and not item.get('completed', False)
            and not item.get('skipped', False)
            and not item.get('blocked', False)
            and not is_waiting_srs_item(item, now=now)
            and item.get('url')
        ):
            return item
    return None
