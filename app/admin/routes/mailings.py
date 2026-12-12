"""Administrator composer, durable launch confirmations and mailing reports."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from flask import Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask.typing import ResponseReturnValue
from flask_login import current_user
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.datastructures import MultiDict

from app.admin.audit import log_admin_action
from app.admin.utils.decorators import admin_required
from app.auth.models import User
from app.curriculum.models import Lessons
from app.reminders.mailing_content import (
    CTA_PATHS, DEFAULT_UNFINISHED_RULE, LESSON_UNFINISHED, MAILING_IMAGE_LABELS, MAX_UNFINISHED_STUDY_DAYS,
    SITE_URL_BLOCKED, SITE_URL_ERROR, TELEGRAM_CAPTION_LIMIT, MailingConfigurationError, TelegramCaptionTooLong,
    mailing_site_url, personalize, require_mailing_site_url, rule_content, validate_content, validate_telegram_caption,
)
from app.reminders.mailing_models import MailingDelivery, MailingRule, MailingRun, MailingSegment, MailingTemplate
from app.reminders.mailing_service import MAX_RECIPIENTS, add_run, lock_user, naive, summarize
from app.reminders.routes import REMINDER_CAMPAIGNS
from app.reminders.segments import CHANNELS, FIELDS, PRESETS, learner_query, select_mailing_audience, validate_filters
from app.utils.db import db

mailings_bp = Blueprint('mailings_admin', __name__, url_prefix='/mailings')
PRESET_LABELS = {
    **{f'inactive_{days}': f'Без занятий {days}+ дней' for days in (3, 7, 14, 30)},
    'never_started': 'Ещё не начали заниматься',
    'has_progress': 'Занимались, но не возвращались 7+ дней',
    'all_eligible': 'Все доступные',
}
RULES = {'day2': 'Второй день', LESSON_UNFINISHED: 'Первый урок не закончен', 'return': 'Возвращение'}
RULE_LABELS = RULES | {
    'day3': 'Email · 3 дня', 'day7': 'Email · 7 дней', 'day30': 'Email · 30 дней',
    'tgn_nudge': 'Telegram · Напоминание', 'tgn_streak': 'Telegram · Серия', 'tgn_repair': 'Telegram · Восстановление',
}
LEGACY_RULES = [
    ('Email 3/7/30', 'Без входа около 3, 7 или 30 дней. Проверка каждый час, окно 08:00–20:00.'),
    ('Telegram · Напоминание', 'Нет активности за день, есть доступный шаг. Час из настроек ученика.'),
    ('Telegram · Серия и восстановление', 'В час уведомлений о серии. Учитывается состояние серии ученика.'),
    ('Telegram · Утро, слово дня, неделя и вечер', 'Часы и настройки ученика, отдельные информационные сообщения.'),
]


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.secret_key, salt='mailing-confirm-v1')


def _filters(values: MultiDict) -> dict:
    entries = {key: values.get('filter_' + key) for key in FIELDS if values.get('filter_' + key)}
    if not entries:
        preset = values.get('preset')
        saved = values.get('segment_id')
        if preset in PRESETS:
            entries = PRESETS[preset].copy()
        elif saved:
            entries = db.get_or_404(MailingSegment, int(saved)).filters
    return validate_filters(entries)


def _channel(values: MultiDict) -> str:
    channel = values.get('channel', 'email')
    if channel not in CHANNELS:
        raise ValueError('Выберите канал.')
    return channel


def _schedule(value: str, now: datetime) -> datetime:
    if not value:
        return now
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    if not now - timedelta(minutes=15) <= moment <= now + timedelta(days=90):
        raise ValueError('Выберите дату в ближайшие 90 дней.')
    return moment


def _digest(filters: dict, content: dict, channel: str, schedule: str, recipients: list) -> str:
    payload = (filters, content, channel, schedule, [(user.id, channels) for user, channels in recipients])
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


@mailings_bp.after_request
def no_store(response: Response) -> Response:
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@mailings_bp.context_processor
def mailing_configuration() -> dict:
    blocked = not mailing_site_url() or MailingDelivery.query.filter_by(
        state='queued', reason=SITE_URL_BLOCKED,
    ).with_entities(MailingDelivery.id).first() is not None
    return {'mailing_configuration_error': SITE_URL_ERROR if blocked else None}


@mailings_bp.get('/')
@admin_required
def index() -> ResponseReturnValue:
    page = MailingRun.query.order_by(MailingRun.id.desc()).paginate(per_page=20, error_out=False)
    return render_template('admin/mailings/index.html', page=page, presets=PRESET_LABELS, preset_filters=PRESETS,
                           campaigns=REMINDER_CAMPAIGNS, segments=MailingSegment.query.order_by(MailingSegment.name).all(),
                           templates=MailingTemplate.query.order_by(MailingTemplate.name).all(),
                           rules=RULES, stored_rules={row.key: row for row in MailingRule.query.all()},
                           rule_defaults={LESSON_UNFINISHED: DEFAULT_UNFINISHED_RULE},
                           unfinished_max_days=MAX_UNFINISHED_STUDY_DAYS,
                           legacy_rules=LEGACY_RULES, paths=CTA_PATHS, images=MAILING_IMAGE_LABELS,
                           legacy_history={key: label for key, label in RULE_LABELS.items() if key not in RULES},
                           recipient_limit=MAX_RECIPIENTS)


def _audience_response(values: MultiDict, now: datetime) -> ResponseReturnValue:
    try:
        filters = _filters(values)
        scheduled = _schedule(values.get('schedule', ''), now) if 'user_ids' in filters else now
        matched, recipients, report = select_mailing_audience(filters, _channel(values), now, max(scheduled, now))
    except (ValueError, TypeError, OverflowError) as error:
        return jsonify(error=str(error)), 400
    return jsonify(matched=matched, eligible=len(recipients), limit=MAX_RECIPIENTS,
                   counts={channel: sum(channel in channels for _, channels in recipients)
                           for channel in ('email', 'telegram')},
                   preview=[{'id': user.id, 'name': user.username, 'channels': channels}
                            for user, channels in recipients[:50]],
                   list_found=report['found'] if report is not None else None)


@mailings_bp.get('/audience')
@admin_required
def audience() -> ResponseReturnValue:
    if 'filter_user_ids' in request.args:
        return jsonify(error='Отправьте список из конструктора рассылок.'), 400
    return _audience_response(request.args, datetime.now(UTC))


def _message_preview(content: dict, user: User | None, channel: str, now: datetime,
                     report: dict | None = None) -> str:
    rendered = personalize(content, user, now) if user is not None else None
    if rendered and 'email' in CHANNELS[channel]:
        rendered['email_html'] = render_template('emails/reminders/mailing.html', **rendered)
    return render_template('admin/mailings/preview.html', preview=rendered, channel=channel,
                           caption_limit=TELEGRAM_CAPTION_LIMIT, list_report=report)


@mailings_bp.post('/compose')
@admin_required
def compose() -> ResponseReturnValue:
    now = datetime.now(UTC)
    values = request.form
    action = values.get('action')
    if action == 'audience':
        return _audience_response(values, now)
    try:
        if action in {'preview', 'test', 'confirm', 'launch'}:
            require_mailing_site_url()
        channel = _channel(values)
        filters = _filters(values)
        content = validate_content(values, CHANNELS[channel]) if action != 'save_segment' else None
        if action in {'save_segment', 'save_template'}:
            name = (values.get('name') or '').strip()
            if not name or len(name) > 100:
                raise ValueError('Укажите название до 100 символов.')
            model = MailingSegment if action == 'save_segment' else MailingTemplate
            if model.query.filter_by(name=name).first():
                raise ValueError('Такое название уже есть.')
            row = MailingSegment(name=name, filters=filters) if action == 'save_segment' else MailingTemplate(
                name=name, content=content,
            )
            db.session.add(row)
            db.session.flush()
            log_admin_action(current_user.id, 'mailing.' + action, model.__tablename__, row.id, required=True)
            db.session.commit()
            flash('Сохранено.', 'success')
            return redirect(url_for('.index'))
        if action == 'preview':
            if 'user_ids' not in filters:
                user = learner_query().filter_by(id=int(values.get('learner_id', ''))).first_or_404()
                return _message_preview(content, user, channel, now)
            when = max(_schedule(values.get('schedule', ''), now), now)
            _, recipients, report = select_mailing_audience(filters, channel, now, when)
            learner_id = values.get('learner_id', type=int)
            user = next((user for user, _ in recipients if user.id == learner_id), None)
            if user is None and recipients:
                user = recipients[0][0]
            return _message_preview(content, user, channel, now, report)
        if action == 'test':
            lock_user(current_user.id)
            recent = MailingRun.query.filter_by(actor_id=current_user.id, is_test=True).filter(
                MailingRun.created_at > naive(now - timedelta(minutes=5))
            ).first()
            if recent:
                return redirect(url_for('.detail', run_id=recent.id))
            if 'telegram' in CHANNELS[channel]:
                validate_telegram_caption(content, [current_user])
            run, created = add_run(uuid4().hex, current_user.id, [(current_user, CHANNELS[channel])], content, {},
                          now, now, test=True)
            if created:
                log_admin_action(current_user.id, 'mailing.test_self', 'mailing_run', run.id, required=True)
            db.session.commit()
            return redirect(url_for('.detail', run_id=run.id))
        if action not in {'confirm', 'launch'}:
            abort(400)
        schedule = values.get('schedule', '')
        scheduled = _schedule(schedule, now)
        if action == 'launch':
            try:
                payload = _serializer().loads(values.get('confirmation', ''), max_age=900)
            except BadData as error:
                raise ValueError('Подтверждение истекло. Откройте предпросмотр заново.') from error
            if payload['actor'] != current_user.id:
                abort(403)
            existing = MailingRun.query.filter_by(request_key=payload['key'], actor_id=current_user.id).first()
            if existing is not None:
                return redirect(url_for('.detail', run_id=existing.id))
        _, recipients, report = select_mailing_audience(filters, channel, now, max(scheduled, now))
        digest = _digest(filters, content, channel, schedule, recipients)
        if action == 'launch' and payload['digest'] != digest:
            raise ValueError('Состав или текст изменился. Подтвердите новый запуск.')
        if not 1 <= len(recipients) <= MAX_RECIPIENTS and not (action == 'confirm' and report and not recipients):
            raise ValueError(f'Выберите от 1 до {MAX_RECIPIENTS} доступных учеников.')
        validate_telegram_caption(content, [user for user, channels in recipients if 'telegram' in channels])
        if action == 'confirm':
            token = _serializer().dumps({'actor': current_user.id, 'key': uuid4().hex, 'digest': digest}) if recipients else None
            if report:
                values = {key: value for key, value in values.items()
                          if not key.startswith('filter_') and key not in {'preset', 'segment_id'}}
                values.update({f'filter_{key}': value for key, value in filters.items()})
            return render_template('admin/mailings/confirm.html', token=token, values=values,
                                   count=len(recipients), channel=channel, list_report=report,
                                   counts={value: sum(value in allowed for _, allowed in recipients)
                                           for value in CHANNELS[channel]})
        run, created = add_run(payload['key'], current_user.id, recipients, content, {'version': 1, **filters},
                      max(scheduled, now), now)
        if created:
            log_admin_action(current_user.id, 'mailing.launch', 'mailing_run', run.id, required=True)
        db.session.commit()
        return redirect(url_for('.detail', run_id=run.id))
    except (ValueError, TypeError, OverflowError) as error:
        db.session.rollback()
        return render_template('admin/mailings/preview.html', error=str(error)), 400


@mailings_bp.post('/rules/<key>')
@admin_required
def update_rule(key: str) -> ResponseReturnValue:
    if key not in RULES:
        abort(404)
    enabled = request.form.get('enabled') == 'yes'
    preview = key == LESSON_UNFINISHED and request.form.get('action') == 'preview'
    try:
        if enabled or preview:
            require_mailing_site_url()
        channel = _channel(request.form)
        if channel == 'both':
            raise ValueError('Выберите один канал для правила.')
        hour = int(request.form.get('hour', ''))
        unfinished = key == LESSON_UNFINISHED
        silent = int(request.form.get('silent', DEFAULT_UNFINISHED_RULE['silent'] if unfinished else 7))
        repeat = int(request.form.get('repeat', '14'))
        max_silent = MAX_UNFINISHED_STUDY_DAYS if unfinished else 365
        if not 8 <= hour < 20 or not 1 <= silent <= max_silent or not 1 <= repeat <= 365:
            raise ValueError('Проверьте час доставки и число дней.')
        settings = {'hour': hour, 'silent': silent, 'repeat': repeat, 'channel': channel,
                    'content': validate_content(request.form, CHANNELS[channel])}
        if preview:
            lesson_id = db.session.scalar(db.select(Lessons.id).order_by(Lessons.id).limit(1))
            return _message_preview(rule_content(key, settings['content'], lesson_id), current_user, channel, datetime.now(UTC))
        if channel == 'telegram':
            validate_telegram_caption(rule_content(key, settings['content']), [current_user])
    except TelegramCaptionTooLong:
        flash('Сократите подпись Telegram до 1024 символов после подстановок.', 'danger')
        return redirect(url_for('.index', _anchor='rules'))
    except MailingConfigurationError as error:
        flash(str(error), 'danger')
        return redirect(url_for('.index', _anchor='rules'))
    except (TypeError, ValueError):
        flash('Проверьте время, пороги и текст правила.', 'danger')
        return redirect(url_for('.index', _anchor='rules'))
    rule = MailingRule.query.filter_by(key=key).with_for_update().first() or MailingRule(key=key)
    rule.enabled = enabled
    rule.settings = settings
    db.session.add(rule)
    log_admin_action(current_user.id, 'mailing.update_rule', f'mailing_rule.{key}', None, required=True)
    db.session.commit()
    return redirect(url_for('.index', _anchor='rules'))


@mailings_bp.get('/runs/<int:run_id>')
@admin_required
def detail(run_id: int) -> ResponseReturnValue:
    from app.admin.services.message_history import run_messages

    run = db.get_or_404(MailingRun, run_id)
    page_number = max(1, request.args.get('recipients_page', 1, type=int))
    recipients, recipient_page = run_messages(run, page_number)
    return render_template('admin/mailings/run.html', run=run, label=f'Рассылка №{run.id}',
                           totals=summarize([run.id], datetime.now(UTC)),
                           recipients=recipients, recipient_page=recipient_page)


@mailings_bp.get('/rules/<key>')
@admin_required
def history(key: str) -> ResponseReturnValue:
    if key not in RULE_LABELS:
        abort(404)
    ids = [row.id for row in MailingRun.query.filter_by(rule=key).with_entities(MailingRun.id)]
    page = MailingRun.query.filter_by(rule=key).order_by(MailingRun.id.desc()).paginate(per_page=20, error_out=False)
    return render_template('admin/mailings/run.html', label=RULE_LABELS[key], page=page,
                           totals=summarize(ids, datetime.now(UTC)))
