"""
Утилиты для валидации стойкости паролей
"""
import re

from flask_babel import gettext

from app.web_i18n import N_

# Список наиболее распространенных слабых паролей
COMMON_PASSWORDS = {
    'password', 'password123', '12345678', 'qwerty', 'abc123',
    'monkey', '1234567', 'letmein', 'trustno1', 'dragon',
    'baseball', 'iloveyou', 'master', 'sunshine', 'ashley',
    'bailey', 'passw0rd', 'shadow', '123123', '654321',
    'superman', 'qazwsx', 'michael', 'football', 'admin',
    'admin123', 'root', 'toor', 'pass', 'test'
}


class PasswordStrengthValidator:
    """Валидатор стойкости паролей"""

    @staticmethod
    def validate_password(
        password: str, username: str | None = None, email: str | None = None, *, localized: bool = False,
    ) -> tuple[bool, list[str]]:
        issues = PasswordStrengthValidator.validation_issues(password, username, email, localized=localized)
        return not issues, [message for _, message in issues]

    @staticmethod
    def validation_issues(
        password: str, username: str | None = None, email: str | None = None, *, localized: bool = False,
    ) -> list[tuple[str, str]]:
        """Return stable failure codes with their display messages."""
        _ = gettext if localized else N_
        issues = []
        if len(password) < 8:
            issues.append(('password_too_short', _('Пароль должен содержать минимум 8 символов')))
        if len(password) > 128:
            issues.append(('password_too_long', _('Пароль не должен превышать 128 символов')))

        letters = [char for char in password if char.isalpha()]
        if not re.search(r'\d', password):
            issues.append(('password_no_digit', _('Пароль должен содержать хотя бы одну цифру')))
        if not letters:
            issues.append(('password_no_letter', _('Пароль должен содержать хотя бы одну букву')))
        if not any(char.isupper() for char in letters):
            issues.append(('password_no_upper', _('Пароль должен содержать хотя бы одну заглавную букву')))
        if not any(char.islower() for char in letters):
            issues.append(('password_no_lower', _('Пароль должен содержать хотя бы одну строчную букву')))

        if password.lower() in COMMON_PASSWORDS:
            issues.append(('password_common', _('Этот пароль слишком распространен и небезопасен')))

        folded = password.lower()
        if username and folded == username.lower():
            issues.append(('password_matches_identity', _('Пароль должен отличаться от имени пользователя')))
        if email and folded in (email.lower(), email.partition('@')[0].lower()):
            issues.append(('password_matches_identity', _('Адрес email и пароль должны различаться')))

        if PasswordStrengthValidator._has_sequential_chars(password):
            issues.append(('password_trivial', _('Пароль не должен содержать последовательности символов (abc, 123)')))
        if PasswordStrengthValidator._has_repeated_chars(password):
            issues.append(('password_trivial', _('Пароль не должен содержать более 3 повторяющихся символов подряд')))
        return issues

    @staticmethod
    def _has_sequential_chars(password: str, min_length: int = 3) -> bool:
        """Проверяет наличие последовательных символов"""
        # Проверка числовых последовательностей
        for i in range(len(password) - min_length + 1):
            substring = password[i:i + min_length]
            if substring.isdigit():
                # Проверяем возрастающую последовательность
                if all(ord(substring[j]) == ord(substring[j - 1]) + 1 for j in range(1, len(substring))):
                    return True
                # Проверяем убывающую последовательность
                if all(ord(substring[j]) == ord(substring[j - 1]) - 1 for j in range(1, len(substring))):
                    return True

        # Проверка буквенных последовательностей
        for i in range(len(password) - min_length + 1):
            substring = password[i:i + min_length].lower()
            if substring.isalpha():
                # Проверяем возрастающую последовательность
                if all(ord(substring[j]) == ord(substring[j - 1]) + 1 for j in range(1, len(substring))):
                    return True
                # Проверяем убывающую последовательность
                if all(ord(substring[j]) == ord(substring[j - 1]) - 1 for j in range(1, len(substring))):
                    return True

        return False

    @staticmethod
    def _has_repeated_chars(password: str, max_repeats: int = 3) -> bool:
        """Проверяет наличие повторяющихся символов"""
        for i in range(len(password) - max_repeats):
            if all(password[i] == password[i + j] for j in range(max_repeats + 1)):
                return True
        return False

    @staticmethod
    def get_password_strength(password: str) -> str:
        """
        Оценивает силу пароля

        Returns:
            str: 'weak', 'medium', 'strong', 'very_strong'
        """
        score = 0

        # Длина
        if len(password) >= 8:
            score += 1
        if len(password) >= 12:
            score += 1
        if len(password) >= 16:
            score += 1

        # Разнообразие символов
        if re.search(r'[a-z]', password):
            score += 1
        if re.search(r'[A-Z]', password):
            score += 1
        if re.search(r'\d', password):
            score += 1
        if re.search(r'[!@#$%^&*()_+\-=\[\]{};:\'",.<>?/\\|`~]', password):
            score += 2

        # Отсутствие слабых паттернов
        if not PasswordStrengthValidator._has_sequential_chars(password):
            score += 1
        if not PasswordStrengthValidator._has_repeated_chars(password):
            score += 1

        # Классификация
        if score <= 3:
            return 'weak'
        elif score <= 5:
            return 'medium'
        elif score <= 7:
            return 'strong'
        else:
            return 'very_strong'


def validate_password_strength(
    password: str, username: str | None = None, email: str | None = None, *, localized: bool = False,
) -> tuple[bool, list[str]]:
    """
    Удобная функция-обертка для валидации пароля

    Args:
        password: Пароль для проверки
        username: Имя пользователя (опционально)
        email: Email пользователя (опционально)

    Returns:
        Tuple[bool, List[str]]: (is_valid, list_of_errors)
    """
    return PasswordStrengthValidator.validate_password(password, username, email, localized=localized)
