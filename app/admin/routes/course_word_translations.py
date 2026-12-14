"""Word CSV administration inside the v2 course workspace."""
from collections.abc import Mapping
from hashlib import sha256

from flask import Response, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user
from itsdangerous import BadData, URLSafeTimedSerializer

from app.admin.audit import log_admin_action
from app.admin.routes.course_v2 import course_v2_bp
from app.admin.services.curriculum_v2_import import lock_curriculum_level
from app.admin.services.word_translation_csv import MAX_CSV_BYTES, apply_csv, export_csv, preview_csv, preview_signature
from app.admin.utils.decorators import admin_required
from app.curriculum.localizations import BASE_LOCALE
from app.curriculum.models import ExplanationLocale, Module
from app.utils.db import db
from app.words.course_vocabulary import course_modules, course_words, word_translation_coverage


def word_translation_context() -> dict:
    locales = ExplanationLocale.query.filter(ExplanationLocale.code != BASE_LOCALE).order_by(
        ExplanationLocale.code,
    ).all()
    return {
        'word_locales': locales,
        'word_coverage': [(language, *word_translation_coverage('A0', language.code)) for language in locales],
        'word_levels': [
            (code, course_modules(code))
            for code in ('A0', 'A1', 'A2', 'B1', 'B2', 'C1')
        ],
    }


def _scope(source: Mapping[str, str]) -> tuple[str, str, int | None, list[Module]]:
    locale = source.get('locale', '')
    language = db.session.get(ExplanationLocale, locale) if len(locale) <= 24 else None
    if language is None or locale == BASE_LOCALE:
        abort(400, 'Неизвестный язык перевода.')
    scope = source.get('scope', '')
    level, separator, raw_module = scope.partition(':')
    if level not in ('A0', 'A1', 'A2', 'B1', 'B2', 'C1'):
        abort(400, 'Выберите уровень или модуль.')
    if separator and not (raw_module.isascii() and raw_module.isdecimal() and len(raw_module) <= 10):
        abort(400, 'Неизвестный модуль.')
    module = int(raw_module) if separator else None
    modules = course_modules(level, module)
    if not modules:
        abort(404, 'Сначала загрузите модули курса v2.')
    return locale, level, module, modules


@course_v2_bp.get('/translations/words.csv')
@admin_required
def download_word_translations() -> Response:
    locale, level, module, modules = _scope(request.args)
    filename = f'words-{level}-{locale}' if module is None else f'words-{level}-{module}-{locale}'
    return Response(
        '\ufeff' + export_csv(course_words(modules), locale), content_type='text/csv; charset=utf-8',
        headers={'Content-Disposition': f'attachment; filename="{filename}.csv"'},
    )


@course_v2_bp.post('/translations/words')
@admin_required
def upload_word_translations() -> Response | tuple[str, int] | str:
    action = request.form.get('action')
    if action not in ('preview', 'apply'):
        abort(400)
    locale, level, module, modules = _scope(request.form)
    scope = request.form['scope']
    signer = URLSafeTimedSerializer(current_app.secret_key, salt='course-word-translation-preview')
    if action == 'preview':
        file = request.files.get('file')
        data = file.stream.read(MAX_CSV_BYTES + 1) if file else b''
        if not data:
            abort(400, 'Выберите CSV с переводами.')
        if len(data) > MAX_CSV_BYTES:
            abort(413, 'Файл слишком большой. Загрузите переводы по одному модулю.')
        changes, errors = preview_csv(data, course_words(modules), locale)
        token = None
        if not errors and changes:
            text = data.decode('utf-8-sig')
            fingerprint = sha256(repr(preview_signature(changes)).encode()).hexdigest()
            token = signer.dumps([current_user.id, locale, scope, text, fingerprint])
        from app.admin.routes import curriculum_routes

        return curriculum_routes._render_course_localizations(workspace=True, extra=dict(
            preview=changes, preview_errors=errors, preview_token=token, word_locale=locale, word_scope=scope,
            **word_translation_context(),
        )), 422 if errors else 200

    try:
        user_id, preview_locale, preview_scope, text, fingerprint = signer.loads(
            request.form.get('preview_token', ''), max_age=1800,
        )
    except (BadData, ValueError, TypeError):
        abort(409, 'Предпросмотр устарел. Загрузите CSV ещё раз.')
    if (user_id, preview_locale, preview_scope) != (current_user.id, locale, scope):
        abort(409, 'Предпросмотр относится к другому языку, модулю или администратору.')
    # The locale rows serialize imports of overlapping levels and protect base
    # translations while an override is being checked against them.
    from app.words.translations import word_locale_chain

    lock_curriculum_level(modules[0].level_id)
    ExplanationLocale.query.filter(ExplanationLocale.code.in_(word_locale_chain(locale))).order_by(
        ExplanationLocale.code,
    ).populate_existing().with_for_update().all()
    db.session.expire_all()
    changes, errors = preview_csv(text.encode(), course_words(course_modules(level, module)), locale)
    if errors or sha256(repr(preview_signature(changes)).encode()).hexdigest() != fingerprint:
        abort(409, 'Слова или переводы изменились после предпросмотра. Загрузите CSV ещё раз.')
    count = apply_csv(changes, locale, current_user.id, level)
    if count:
        log_admin_action(current_user.id, f'curriculum.v2.word_translations.{locale}',
                         'module' if module is not None else 'cefr_level',
                         module if module is not None else modules[0].level_id, required=True)
    db.session.commit()
    flash(f'Изменений в словаре: {count}.', 'success')
    return redirect(url_for('.translations', _anchor='word-translations'))
