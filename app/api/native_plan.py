"""What a native client may see of the daily plan.

Native apps hard-code the plan item kinds they can open. A kind the server
added after a build shipped turns into a dead card there: iOS build 31 shows
``living_english`` as «Задание временно недоступно», and because the app
walks optional items in order, the challenge behind that card stays locked
for the rest of the day.

So a kind newer than the shipped clients is opt-in: the plan payload served
to a native client leaves it out unless the client lists it in the
``supports`` query parameter (``?supports=living_english``, comma separated).
Old builds never send it and never see the item. The web plan is untouched.

A native client is recognised by its Bearer token: the browser cabinet
authenticates with the session cookie only (no writer of a JWT exists on the
web side), while every native call carries ``Authorization: Bearer``.
"""
from __future__ import annotations

from typing import Any

from flask import has_request_context, request

# Plan item kinds a native client has to opt in to. Only ever add a kind here
# when it is new to the plan — removing an item an old client already knows
# would hide work it can do.
OPT_IN_KINDS = frozenset({'living_english'})

_SECTIONS = ('required', 'optional', 'setup', 'slots', 'baseline_slots')
_MAX_SUPPORTS = 256


def native_client_request() -> bool:
    """True for a request authenticated with a Bearer token (a native app)."""
    if not has_request_context():
        return False
    return request.headers.get('Authorization', '').startswith('Bearer ')


def client_supported_kinds() -> frozenset[str]:
    """Opt-in kinds the client declared in ``?supports=``."""
    if not has_request_context():
        return frozenset()
    raw = request.args.get('supports') or ''
    if not isinstance(raw, str) or len(raw) > _MAX_SUPPORTS:
        return frozenset()
    return frozenset(part.strip() for part in raw.split(',') if part.strip()) & OPT_IN_KINDS


def hidden_native_kinds(also_supported: frozenset[str] = frozenset()) -> frozenset[str]:
    """Kinds to leave out of the plan for this request (empty for the web).

    ``also_supported`` adds kinds the request proves it can handle without
    listing them in ``?supports=``: opening a ``living_english`` activity is
    itself that proof.
    """
    if not native_client_request():
        return frozenset()
    return OPT_IN_KINDS - client_supported_kinds() - also_supported


def project_native_plan(
    plan: dict[str, Any], also_supported: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """The plan without the kinds this native client did not opt in to.

    Only optional-section kinds are listed in ``OPT_IN_KINDS``, so dropping
    them never changes ``day_secured`` or the required minimum. Returns the
    plan itself when nothing is hidden.
    """
    hidden = hidden_native_kinds(also_supported)
    if not hidden or not isinstance(plan, dict):
        return plan
    projected = dict(plan)
    for section in _SECTIONS:
        items = plan.get(section)
        if isinstance(items, list):
            projected[section] = [
                item for item in items
                if not (isinstance(item, dict) and item.get('kind') in hidden)
            ]
    return projected
