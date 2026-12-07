"""Private Writing reviews for signed-in learners."""

from flask import Blueprint, Response, abort, current_app, flash, redirect, render_template, request, url_for
from flask.typing import ResponseReturnValue
from flask_login import current_user, login_required
from itsdangerous import BadSignature, URLSafeTimedSerializer

from app.curriculum import writing_reviews as service
from app.curriculum.writing_review_models import WritingReview

writing_reviews_web = Blueprint('writing_reviews_web', __name__)

STATUS_LABELS = {
    service.INPUT_REVIEW: 'На проверке у редактора',
    'queued': 'В очереди на разбор', 'processing': 'Готовим разбор', 'in_review': 'На проверке у редактора',
    'approved': 'Разбор готов', 'rejected': 'Разбор отклонён', 'failed': 'Разбор пока недоступен',
}


def _consent_signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.secret_key, salt='writing-review-web-consent')


@writing_reviews_web.after_request
def private_response(response: Response) -> Response:
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@writing_reviews_web.post('/review-request')
@login_required
def create() -> ResponseReturnValue:
    attempt_id = request.form.get('attempt_id', type=int)
    if not attempt_id or not 0 < attempt_id < 2**31:
        abort(404)
    try:
        signed = request.form.get('consent_token', '')
        consent = request.form.get('consent_version', type=int)
        if (len(signed) > 512 or consent != service.CONSENT_VERSION or
                _consent_signer().loads(signed, max_age=1800) != [current_user.id, attempt_id, consent]):
            abort(400)
        _, job, _ = service.request_review(current_user.id, attempt_id, consent)
    except BadSignature:
        abort(400)
    except service.WritingReviewError as exc:
        if exc.status == 404:
            abort(404)
        flash('Дневной лимит разборов исчерпан.' if exc.status == 429 else 'Разбор этой работы недоступен.', 'warning')
        return redirect(url_for('study.writing_history'), code=303)
    return redirect(url_for('.detail', review_id=job.id), code=303)


@writing_reviews_web.get('/review-request')
@login_required
def confirm() -> ResponseReturnValue:
    attempt_id = request.args.get('attempt_id', type=int)
    if not attempt_id or not 0 < attempt_id < 2**31:
        abort(404)
    try:
        attempt = service.owned_attempt(current_user.id, attempt_id)
    except service.WritingReviewError:
        abort(404)
    if existing := WritingReview.query.filter_by(attempt_id=attempt.id).one_or_none():
        return redirect(url_for('.detail', review_id=existing.id), code=303)
    if not service.enabled() or not service.eligible(attempt):
        abort(404)
    token = _consent_signer().dumps([current_user.id, attempt.id, service.CONSENT_VERSION])
    return render_template('study/writing_review.html', confirmation=attempt, consent_token=token,
                           consent_version=service.CONSENT_VERSION)


@writing_reviews_web.get('/reviews/<int:review_id>')
@login_required
def detail(review_id: int) -> ResponseReturnValue:
    try:
        job, attempt = service.owned_review(current_user.id, review_id)
    except service.WritingReviewError:
        abort(404)
    return render_template('study/writing_review.html', result=service.learner_detail(job, attempt), states=STATUS_LABELS)


@writing_reviews_web.post('/reviews/<int:review_id>/read')
@login_required
def read(review_id: int) -> ResponseReturnValue:
    try:
        service.mark_read(current_user.id, review_id)
    except service.WritingReviewError as exc:
        abort(exc.status)
    return redirect(url_for('.detail', review_id=review_id), code=303)
