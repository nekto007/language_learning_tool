"""Authenticated web fallback for the same verified deletion flow as iOS."""

from flask import abort, flash, make_response, redirect, render_template, request, session, url_for
from flask_babel import gettext, lazy_gettext
from flask_login import current_user, login_required

from app import limiter
from app.utils.db import db


_DELETION_ERRORS = {
    'Подождите немного перед новой попыткой.': lazy_gettext('Подождите немного перед новой попыткой.'),
    'Подтвердите отправку заявки на удаление.': lazy_gettext('Подтвердите отправку заявки на удаление.'),
    'Проверьте заполненные поля.': lazy_gettext('Проверьте заполненные поля.'),
    'Код больше не действует. Запросите новый.': lazy_gettext('Код больше не действует. Запросите новый.'),
    'Запросите подтверждение удаления заново.': lazy_gettext('Запросите подтверждение удаления заново.'),
    'Для проверки администратора запросите новый код подтверждения.': lazy_gettext(
        'Для проверки администратора запросите новый код подтверждения.'
    ),
    'Введите шесть цифр из письма.': lazy_gettext('Введите шесть цифр из письма.'),
    'Код не подошёл. Проверьте письмо и попробуйте ещё раз.': lazy_gettext(
        'Код не подошёл. Проверьте письмо и попробуйте ещё раз.'
    ),
    'Попытки закончились. Запросите новый код.': lazy_gettext('Попытки закончились. Запросите новый код.'),
    'Пароль не подошёл. Попробуйте ещё раз.': lazy_gettext('Пароль не подошёл. Попробуйте ещё раз.'),
    'Заявка не найдена.': lazy_gettext('Заявка не найдена.'),
}


def register_account_deletion_web(blueprint):
    @blueprint.route("/account-deletion", methods=["GET", "POST"])
    @login_required
    @limiter.limit("30 per minute")
    def account_deletion():
        from app.api.mobile_account import _user, start_verification, confirm_request, cancel_request
        from app.api.mobile_auth import AuthProblem
        from app.auth.account_deletion import AccountDeletionRequest

        if not current_user.active:
            abort(403)
        key = "account_deletion_challenge"
        challenge = session.get(key)
        if challenge and challenge.get("user_id") != current_user.id:
            session.pop(key, None)
            challenge = None
        error = None
        status = 200
        if request.method == "POST":
            try:
                user = _user()
                action = request.form.get("action")
                if action == "start":
                    challenge = {**start_verification(user), "user_id": user.id}
                    session[key] = challenge
                elif action == "confirm":
                    confirm_request(
                        user,
                        {
                            "challenge_id": request.form.get("challenge_id"),
                            "code": request.form.get("code"),
                            "password": request.form.get("password"),
                            "confirm": True,
                        },
                    )
                    session.pop(key, None)
                    flash(
                        gettext("Заявка подтверждена. Администратор продолжит обработку; исходные сроки сохраняются."), "success"
                    )
                    return redirect(url_for("auth.account_deletion"))
                elif action == "cancel":
                    cancel_request(user, request.form.get("request_id"))
                    session.pop(key, None)
                    flash(gettext("Заявка отменена. Аккаунт сохранён."), "success")
                    return redirect(url_for("auth.account_deletion"))
                else:
                    raise AuthProblem("invalid_input", gettext("Выбери действие для заявки."))
            except AuthProblem as problem:
                db.session.rollback()
                error = str(_DELETION_ERRORS.get(problem.message, problem.message))
                status = problem.status
                if problem.code == "challenge_expired":
                    session.pop(key, None)
                    challenge = None
        row = AccountDeletionRequest.query.filter_by(user_id=current_user.id).first()
        response = make_response(
            render_template("auth/account_deletion.html", deletion=row, challenge=challenge, error=error), status
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response
