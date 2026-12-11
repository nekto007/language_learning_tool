"""
JWT Authentication utilities for API endpoints

SECURITY: Implements proper token-based authentication for mobile/API clients
instead of relying on CSRF-exempt endpoints.

Features:
- Access tokens (short-lived, 15 min)
- Refresh tokens (long-lived, 30 days)
- Token revocation support
- User identity management
"""
from flask_jwt_extended import (
    create_access_token,
    create_refresh_token,
    get_jwt,
    get_jwt_identity,
)
from flask_jwt_extended.exceptions import JWTDecodeError


def create_tokens_for_user(user, *, family_link=None):
    """
    Create access and refresh tokens for a user

    Args:
        user: User model instance

    Returns:
        dict: {
            'access_token': str,
            'refresh_token': str,
            'expires_in': int (seconds)
        }
    """
    # Additional claims for the token
    additional_claims = {
        'user_id': user.id,
        'username': user.username,
        'is_admin': user.is_admin if hasattr(user, 'is_admin') else False,
        'auth_version': user.auth_version(),
    }
    family_claims = {}
    if family_link is not None:
        from app.family.service import valid_link
        from app.auth.models import User
        if family_link.child_id != user.id or not valid_link(family_link):
            raise JWTDecodeError('Invalid family relationship')
        parent = User.query.filter_by(id=family_link.parent_id).one()
        family_claims = {'family_link': family_link.id, 'family_parent_id': parent.id,
                         'family_parent_name': parent.username}
        additional_claims.update(family_claims)
        additional_claims['is_admin'] = False

    # Create tokens
    access_token = create_access_token(
        identity=str(user.id),
        additional_claims=additional_claims,
        fresh=family_link is None
    )

    refresh_token = create_refresh_token(
        identity=str(user.id),
        additional_claims={'username': user.username, 'auth_version': user.auth_version(), **family_claims}
    )

    return {
        'access_token': access_token,
        'refresh_token': refresh_token,
        'token_type': 'Bearer',
        'expires_in': 900  # 15 minutes in seconds
    }


def get_current_user_id():
    """
    Get the current user ID from the JWT token

    Returns:
        int: User ID from token
    """
    return get_jwt_identity()


def get_current_user_claims():
    """
    Get additional claims from the JWT token

    Returns:
        dict: Additional claims from token
    """
    return get_jwt()


def is_token_fresh():
    """
    Check if the current token is fresh (recently issued)

    Fresh tokens are required for sensitive operations like password changes.

    Returns:
        bool: True if token is fresh
    """
    jwt_data = get_jwt()
    return jwt_data.get('fresh', False)


def refresh_access_token():
    """
    Create a new access token from a refresh token

    Must be called from an endpoint decorated with @jwt_required(refresh=True)

    Returns:
        dict: New access token
    """
    current_user_id = get_jwt_identity()
    current_claims = get_jwt()

    from app.auth.models import User

    try:
        user_id = int(current_user_id)
    except (TypeError, ValueError):
        raise JWTDecodeError('Invalid or revoked refresh token') from None
    if user_id < 1 or user_id > 2147483647:
        raise JWTDecodeError('Invalid or revoked refresh token')
    user = User.query.filter_by(id=user_id).first()
    if user is None or not user.is_active or not user.has_auth_version(current_claims.get('auth_version')):
        raise JWTDecodeError('Invalid or revoked refresh token')

    # Ensure user_id is a string for JWT identity
    if not isinstance(current_user_id, str):
        current_user_id = str(current_user_id)

    family_claims = {}
    if 'family_link' in current_claims:
        from app.family.security import delegated_link
        if not delegated_link(current_claims):
            raise JWTDecodeError('Revoked family relationship')
        family_claims = {key: current_claims[key] for key in ('family_link', 'family_parent_id', 'family_parent_name')}
    # Family scope survives refresh and can never become an ordinary account.
    access_token = create_access_token(
        identity=current_user_id,
        additional_claims={
            'user_id': current_user_id,
            'username': user.username,
            'is_admin': bool(user.is_admin) if not family_claims else False,
            'auth_version': user.auth_version(),
            **family_claims,
        },
        fresh=False
    )

    if not family_claims:
        from app.api.app_usage import note_native_usage

        note_native_usage(user.id, getattr(user, 'timezone', None), success_only=True)

    return {
        'access_token': access_token,
        'token_type': 'Bearer',
        'expires_in': 900
    }
