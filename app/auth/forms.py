from flask_babel import gettext
from flask_babel import lazy_gettext as _l
from flask_wtf import FlaskForm
from wtforms import BooleanField, PasswordField, StringField, SubmitField
from wtforms.validators import DataRequired, Email, EqualTo, Length, ValidationError

from app.auth.models import User
from app.utils.password_validator import PasswordStrengthValidator, validate_password_strength


class LoginForm(FlaskForm):
    username_or_email = StringField(_l('Username or Email'), validators=[DataRequired(), Length(max=254)])
    password = PasswordField(_l('Password'), validators=[DataRequired(), Length(max=128)])
    remember_me = BooleanField(_l('Remember Me'))
    submit = SubmitField(_l('Sign In'))


class RegistrationForm(FlaskForm):
    username = StringField(_l('Username'), validators=[DataRequired(), Length(min=3, max=64)])
    email = StringField(_l('Email'), validators=[DataRequired(), Email(), Length(max=120)])
    password = PasswordField(_l('Password'))
    password2 = PasswordField(
        _l('Confirm Password'),
        validators=[DataRequired(), EqualTo('password', message=_l('Passwords do not match'))],
    )
    submit = SubmitField(_l('Register'))

    def validate(self, extra_validators: dict | None = None) -> bool:
        self.password_failure_codes: set[str] = set()
        self.username_taken = self.email_taken = False
        return super().validate(extra_validators)

    def signup_failure_codes(self) -> set[str]:
        codes = set(self.password_failure_codes)
        if self.username.errors:
            codes.add('username_taken' if self.username_taken else 'username_invalid')
        if self.email.errors:
            codes.add('email_taken' if self.email_taken else 'email_invalid')
        if self.password2.errors:
            codes.add('passwords_mismatch')
        if self.errors.get('csrf_token'):
            codes.add('csrf')
        return codes

    def validate_username(self, username: StringField) -> None:
        user = User.query.filter_by(username=username.data).first()
        if user:
            self.username_taken = not username.errors
            raise ValidationError(_l('Username already in use.'))

    def validate_email(self, email: StringField) -> None:
        user = User.query.filter_by(email=email.data).first()
        if user:
            self.email_taken = not email.errors
            raise ValidationError(_l('Email already registered.'))

    def validate_password(self, password: PasswordField) -> None:
        issues = PasswordStrengthValidator.validation_issues(
            password.data or '', self.username.data, self.email.data,
        )
        if issues:
            self.password_failure_codes = {code for code, _ in issues}
            raise ValidationError(' '.join(gettext(message) for _, message in issues))


class RequestResetForm(FlaskForm):
    """Form for requesting a password reset."""
    email = StringField(_l('Email'), validators=[
        DataRequired(),
        Email(),
        Length(max=254)
    ])
    submit = SubmitField(_l('Request Password Reset'))
    # NOTE: Do NOT add validate_email here — querying whether an email
    # exists would allow user enumeration.  The route always shows the
    # same "check your inbox" message regardless of whether the address
    # is registered.


class ResetPasswordForm(FlaskForm):
    """Form for resetting a password after receiving a reset token."""
    password = PasswordField(_l('New Password'), validators=[
        DataRequired(),
        Length(min=8, max=128)
    ])
    password2 = PasswordField(_l('Confirm New Password'), validators=[
        DataRequired(),
        EqualTo('password')
    ])
    submit = SubmitField(_l('Reset Password'))

    account: User | None = None

    def validate_password(self, password: PasswordField) -> None:
        account = self.account
        is_valid, errors = validate_password_strength(
            password.data, account.username if account else None, account.email if account else None,
        )
        if not is_valid:
            raise ValidationError(' '.join(gettext(message) for message in errors))
