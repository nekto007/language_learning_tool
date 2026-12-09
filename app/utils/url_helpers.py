"""Build links for messages from the configured site origin."""
import logging
from urllib.parse import parse_qsl, unquote, urlsplit

from flask import current_app, url_for
from werkzeug.datastructures import MultiDict
from werkzeug.exceptions import HTTPException
from werkzeug.routing import RequestRedirect

logger = logging.getLogger(__name__)
_DEFAULT_ORIGIN = 'https://llt-english.com'


def _site_origin(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parts = urlsplit(value.strip())
        if (parts.scheme in {'http', 'https'} and parts.hostname and not parts.username
                and not parts.password and not parts.query and not parts.fragment):
            return f'{parts.scheme}://{parts.netloc}'
    except ValueError:
        pass
    return None


def site_url_for(endpoint: str, *, _base_url: str | None = None, **values: object) -> str | None:
    """Build an external Flask URL in a webhook, view, or scheduler app context."""
    base = current_app.config.get('SITE_URL') if _base_url is None else _base_url
    origin = _site_origin(base)
    if origin is None:
        return None
    return _build_site_url(endpoint, origin, **values)


def _build_site_url(endpoint: str, origin: str, **values: object) -> str:
    parts = urlsplit(origin)
    app = current_app._get_current_object()
    with app.test_request_context(base_url=origin) as context:
        # Keep the outbound host independent of the inbound request and SERVER_NAME.
        context.url_adapter = app.url_map.bind(parts.netloc, url_scheme=parts.scheme)
        return url_for(endpoint, _external=True, **values)


def site_url_from_path(target: str, *, _base_url: str | None = None, **query: object) -> str | None:
    """Resolve an already stored plan path through the URL map before linking to it."""
    base = current_app.config.get('SITE_URL') if _base_url is None else _base_url
    origin = _site_origin(base)
    if origin is None:
        return None
    try:
        parts = urlsplit(target)
    except ValueError:
        return None
    configured = urlsplit(origin)
    if (parts.scheme or parts.netloc) and (parts.scheme, parts.netloc) != (configured.scheme, configured.netloc):
        return None
    if not parts.path.startswith('/') or parts.path.startswith('//'):
        return None
    adapter = current_app.url_map.bind(configured.netloc, url_scheme=configured.scheme)
    try:
        try:
            endpoint, values = adapter.match(unquote(parts.path), method='GET')
        except RequestRedirect as redirect:
            endpoint, values = adapter.match(unquote(urlsplit(redirect.new_url).path), method='GET')
    except HTTPException:
        return None
    params = {
        key: items if len(items) > 1 else items[0]
        for key, items in MultiDict(parse_qsl(parts.query, keep_blank_values=True)).lists()
        if not key.startswith('_')
    }
    return site_url_for(endpoint, _base_url=origin, _anchor=unquote(parts.fragment) or None,
                        **(params | query | values))


def canonical_external_url(endpoint: str, *, _base_url: str | None = None, **values: object) -> str:
    """Build a link with the canonical fallback for email and invitations."""
    configured = current_app.config.get('SITE_URL') if _base_url is None else _base_url
    origin = _site_origin(configured)
    if configured and not origin:
        logger.error('Invalid SITE_URL; using the canonical default origin')
    return _build_site_url(endpoint, origin or _DEFAULT_ORIGIN, **values)
