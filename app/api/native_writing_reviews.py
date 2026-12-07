"""Bearer-only transport for Writing review pilot."""

from flask import Blueprint, Response, current_app, jsonify, request
from flask_login import current_user
from itsdangerous import BadSignature, URLSafeSerializer

from app import csrf, limiter
from app.api.decorators import api_bearer_required
from app.curriculum import writing_reviews as service
from app.curriculum.writing_review_models import WritingReview
from app.utils.rate_limit_helpers import get_authenticated_user_key

api_native_writing_reviews = Blueprint('api_native_writing_reviews', __name__)


@api_native_writing_reviews.after_request
def private_response(response: Response) -> Response:
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@api_native_writing_reviews.errorhandler(service.WritingReviewError)
def review_error(error: service.WritingReviewError) -> tuple[Response, int]:
    body = {'success': False, 'error': error.code}
    if error.retry_after is not None:
        body['retry_after'] = error.retry_after.isoformat()
    return jsonify(body), error.status


def _empty_body() -> None:
    if request.get_data() and request.get_json(silent=True) != {}:
        raise service.WritingReviewError('invalid_input', 400)


@api_native_writing_reviews.get('', strict_slashes=False)
@api_bearer_required
def index() -> Response:
    user_id = current_user.id
    serializer = URLSafeSerializer(current_app.secret_key, salt='writing-review-list-v1')
    cursor = None
    if raw := request.args.get('cursor'):
        try:
            if len(raw) > 256:
                raise ValueError()
            owner, cursor = serializer.loads(raw)
            if owner != user_id or type(cursor) is not int or not 1 <= cursor <= 2**31 - 1:
                raise ValueError()
        except (BadSignature, ValueError, TypeError):
            raise service.WritingReviewError('invalid_input', 400) from None
    limit = request.args.get('limit', type=int) if 'limit' in request.args else 20
    if limit is None or not 1 <= limit <= 50:
        raise service.WritingReviewError('invalid_input', 400)
    result = service.learner_list(user_id, cursor, limit)
    if result['next_cursor'] is not None:
        result['next_cursor'] = serializer.dumps([user_id, result['next_cursor']])
    return jsonify(result)


@api_native_writing_reviews.get('/attempts/<int:attempt_id>/status')
@api_bearer_required
def status(attempt_id: int) -> Response:
    attempt = service.owned_attempt(current_user.id, attempt_id)
    job = WritingReview.query.filter_by(attempt_id=attempt.id).one_or_none()
    active = service.enabled()
    return jsonify(service.status_payload(attempt, job, active=active, seats=active and service.requests_available(current_user.id)))


@api_native_writing_reviews.post('/attempts/<int:attempt_id>/request')
@csrf.exempt
@api_bearer_required
@limiter.limit('20 per minute', key_func=get_authenticated_user_key)
def create(attempt_id: int) -> tuple[Response, int]:
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or set(payload) - {'consent_version'}:
        service.owned_attempt(current_user.id, attempt_id)
        raise service.WritingReviewError('consent_required', 400)
    attempt, job, created = service.request_review(current_user.id, attempt_id, payload.get('consent_version'))
    return jsonify(service.status_payload(attempt, job, active=service.enabled(), seats=False)), 202 if created else 200


@api_native_writing_reviews.get('/<int:review_id>')
@api_bearer_required
def detail(review_id: int) -> Response:
    return jsonify(service.learner_detail(*service.owned_review(current_user.id, review_id)))


@api_native_writing_reviews.post('/<int:review_id>/read')
@csrf.exempt
@api_bearer_required
def read(review_id: int) -> Response:
    _empty_body()
    service.mark_read(current_user.id, review_id)
    return jsonify(success=True, unread=False)
