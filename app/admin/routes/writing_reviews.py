"""Owner-only moderation of Writing review drafts."""

from flask import Blueprint, Response, abort, current_app, flash, redirect, render_template, request, url_for
from flask.typing import ResponseReturnValue
from flask_login import current_user, login_required
from itsdangerous import BadSignature, URLSafeTimedSerializer

from app.admin.audit import log_admin_action
from app.curriculum import writing_reviews as service
from app.curriculum.models import UserWritingAttempt
from app.curriculum.writing_review_ai import CORRECTION_KEYS
from app.curriculum.writing_review_models import WritingReview
from app.utils.db import db

writing_reviews_admin = Blueprint('writing_reviews_admin', __name__)


@writing_reviews_admin.before_request
def owner_only() -> None:
    if not service.owner_can_review(current_user):
        abort(404)


@writing_reviews_admin.after_request
def private_response(response: Response) -> Response:
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@writing_reviews_admin.get('/writing-reviews')
@login_required
def index() -> ResponseReturnValue:
    page = request.args.get('page', 1, type=int)
    query = WritingReview.query.order_by(WritingReview.id.desc())
    return render_template('admin/writing_reviews/index.html', jobs=query.paginate(page=page, per_page=30))


def _detail(job: WritingReview, *, submitted: dict | None = None, reason: str = '', error: str = '',
            prepared: str = '', preview: dict | None = None, input_token: str | None = None) -> str:
    attempt = UserWritingAttempt.query.get_or_404(job.attempt_id)
    return render_template('admin/writing_reviews/detail.html', job=job, attempt=attempt, draft=submitted or job.draft or {},
                           editable=job.status in service.EDITABLE, input_review=job.status == service.INPUT_REVIEW,
                           reason=reason, error=error, prepared=prepared, preview=preview, input_token=input_token)


def _input_signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.secret_key, salt='writing-review-provider-input')


@writing_reviews_admin.get('/writing-reviews/<int:review_id>')
@login_required
def detail(review_id: int) -> ResponseReturnValue:
    return _detail(WritingReview.query.get_or_404(review_id))


def _preview_input(review_id: int, revision: int, prepared: str) -> ResponseReturnValue:
    job = WritingReview.query.get_or_404(review_id)
    if job.status != service.INPUT_REVIEW or revision != job.revision:
        return _detail(job, error='Разбор изменился. Откройте свежую версию.'), 409
    try:
        payload = service.input_payload(UserWritingAttempt.query.get_or_404(job.attempt_id), prepared)
    except service.WritingReviewError:
        return _detail(job, prepared=prepared, error='Проверьте объём текста и удалите контактные данные.'), 422
    digest = service.input_digest(payload)
    token = _input_signer().dumps([current_user.id, job.id, job.revision, digest])
    return _detail(job, prepared=prepared, preview=payload, input_token=token)


def _authorize_input(review_id: int, revision: int, prepared: str) -> bool:
    token = request.form.get('input_token', '')
    if len(token) > 512 or request.form.get('anonymization_confirmed') != '1':
        abort(400)
    try:
        owner, signed_review, signed_revision, digest = _input_signer().loads(token, max_age=1800)
        if (owner, signed_review, signed_revision) != (current_user.id, review_id, revision):
            raise ValueError()
    except (BadSignature, ValueError, TypeError):
        abort(400)
    return service.authorize_model_input(review_id, current_user, revision, prepared, digest)


def _draft_form() -> dict:
    columns = [request.form.getlist(key) for key in CORRECTION_KEYS]
    if len({len(column) for column in columns}) != 1 or len(columns[0]) > 6:
        abort(400)
    return {'summary_ru': request.form.get('summary_ru', ''),
            'strengths_ru': [text for text in request.form.getlist('strengths_ru') if text.strip()],
            'corrections': [dict(zip(CORRECTION_KEYS, values)) for values in zip(*columns) if any(values)],
            'next_step_ru': request.form.get('next_step_ru', '')}


@writing_reviews_admin.post('/writing-reviews/<int:review_id>')
@login_required
def decide(review_id: int) -> ResponseReturnValue:
    revision = request.form.get('revision', type=int)
    action = request.form.get('action')
    if not revision or action not in ('save', 'approve', 'reject', 'preview_input', 'authorize_model_input'):
        abort(400)
    prepared = request.form.get('anonymized_answer', '')
    if action == 'preview_input':
        return _preview_input(review_id, revision, prepared)
    draft, reason = None, ''
    try:
        if action == 'authorize_model_input':
            changed = _authorize_input(review_id, revision, prepared)
        else:
            draft, reason = _draft_form(), request.form.get('reason', '')
            changed = service.decide(review_id, current_user, revision, action, draft, reason)
        if changed:
            log_admin_action(current_user.id, f'writing_review.{action}', 'writing_review', review_id, required=True)
            db.session.commit()
    except service.WritingReviewError as exc:
        db.session.rollback()
        if exc.status == 404:
            abort(404)
        if action == 'authorize_model_input':
            error = 'Не удалось подтвердить текст. Откройте новый предпросмотр.'
        elif exc.status == 409:
            error = 'Разбор изменился. Откройте свежую версию.'
        else:
            error = 'Проверьте поля и точность цитат. Для отклонения укажите причину.'
        job = WritingReview.query.get_or_404(review_id)
        return _detail(job, submitted=draft if exc.status == 422 else None, reason=reason,
                       prepared=prepared, error=error), exc.status
    message = {'save': 'Черновик сохранён.', 'authorize_model_input': 'Текст поставлен в очередь на разбор OpenAI.'}
    flash(message.get(action, 'Решение сохранено.'), 'success')
    return redirect(url_for('.detail', review_id=review_id), 303)
