"""Format notification messages for Telegram bot."""
from __future__ import annotations

import re
from typing import Any

from app.utils.url_helpers import site_url_for, site_url_from_path

# Estimated minutes per lesson type
LESSON_TIME: dict[str, int] = {
    'vocabulary': 10, 'grammar': 12, 'quiz': 8, 'matching': 5,
    'text': 15, 'card': 5, 'anki_cards': 5, 'checkpoint': 15,
}


def book_course_lesson_url(lesson: dict[str, Any], site_url: str) -> str | None:
    course_id, module_id = lesson.get('course_id'), lesson.get('module_id')
    if not course_id or not module_id:
        return None
    if day_number := lesson.get('day_number'):
        return site_url_for('book_courses.view_lesson', _base_url=site_url, course_id=course_id,
                            module_id=module_id, lesson_number=day_number)
    if lesson_id := lesson.get('lesson_id'):
        return site_url_for('book_courses.view_lesson_by_id', _base_url=site_url, course_id=course_id,
                            module_id=module_id, lesson_id=lesson_id)
    return None


def _lesson_minutes(lesson_type: str | None) -> int:
    """Estimate minutes for a lesson type."""
    return LESSON_TIME.get(lesson_type or '', 10)


def _words_minutes(count: int) -> int:
    """Estimate minutes for word reviews (~8 cards/min)."""
    return max(count // 8, 1) if count else 0


def format_linear_plan_text(plan: dict[str, Any]) -> str:
    """Format linear daily plan for Telegram display."""
    slots = plan.get('slots') or plan.get('baseline_slots') or []
    progress = plan.get('progress') or {}
    continuation = plan.get('continuation') or {}
    continuation.get('next_lessons') or []

    done_count = sum(1 for slot in slots if slot.get('completed'))
    total_count = len(slots)
    level = progress.get('level')
    percent = progress.get('percent')

    lines = []
    title = '\U0001f6e4\ufe0f Линейный план на сегодня'
    if level:
        title += f' ({level}'
        if percent is not None:
            title += f' · {percent}%'
        title += ')'
    elif percent is not None:
        title += f' ({percent}%)'
    lines.append(f'{title} ({done_count}/{total_count})')
    lines.append('')

    slot_icons = {
        'curriculum': '\U0001f3af',
        'srs': '\U0001f4d6',
        'reading': '\U0001f4d5',
        'listening': '\U0001f3a7',
        'speaking': '\U0001f399',
        'writing': '\u270d',
        'error_review': '\U0001f50d',
    }
    for index, slot in enumerate(slots, 1):
        kind = slot.get('kind', '')
        completed = bool(slot.get('completed'))
        if completed:
            status = '\u2705'
        elif done_count == index - 1:
            status = '\u25b6\ufe0f'
        else:
            status = '\u2b1c'
        lines.append(
            f"{status} {index}. {slot_icons.get(kind, '\U0001f539')} {slot.get('title', 'Слот')}"
        )

    # Suppress the "После минимума" hint once the baseline is secured: the
    # chain extension already exposes upcoming curriculum lessons as actionable
    # slots, so announcing it would duplicate the CTA target. Use ``position``
    # (the spine's next lesson) rather than ``next_lessons[0]`` — the latter
    # is a *preview* that intentionally skips ``next_lesson`` to avoid
    # duplicating the inline chain on the dashboard.
    position = plan.get('position') or {}
    if position and not plan.get('day_secured'):
        module_number = position.get('module_number')
        lesson_number = position.get('lesson_number')
        if module_number and lesson_number:
            lines.append('')
            lines.append(
                f"\U0001f449 После минимума: модуль {module_number}, урок {lesson_number}"
            )

    return '\n'.join(lines)


def format_morning_reminder(user_name: str, streak: int,
                            plan: dict[str, Any], site_url: str,
                            cards_url: str | None = None) -> tuple[str, dict | None]:
    """Format morning reminder with numbered steps and focus item.

    Returns (text, reply_markup) tuple with inline URL buttons.
    """
    lines = [f'Доброе утро, {user_name} \U0001f642', '']

    if streak > 0:
        lines.append(f'\U0001f525 {streak} дней подряд \u2014 отличный темп!')
        lines.append('')

    if plan.get('mode') == 'linear':
        lines.append(format_linear_plan_text(plan))
        buttons: list[list[dict]] = []
        next_url = None
        chain_slots = plan.get('slots') or plan.get('baseline_slots') or []
        next_slot = next(
            (
                slot for slot in chain_slots
                if not slot.get('completed')
                and not slot.get('skipped')
                and not slot.get('blocked')
            ),
            None,
        )
        if next_slot is None:
            next_slot = next(
                (
                    slot for slot in chain_slots
                    if not slot.get('completed')
                    and slot.get('skipped')
                    and not slot.get('blocked')
                ),
                None,
            )
        has_pending_gate = any(
            not slot.get('completed') and (slot.get('skipped') or slot.get('blocked'))
            for slot in chain_slots
        )
        if next_slot and next_slot.get('url') and site_url:
            next_url = site_url_from_path(next_slot['url'], _base_url=site_url)
        elif site_url and not has_pending_gate:
            continuation = plan.get('continuation') or {}
            next_lessons = continuation.get('next_lessons') or []
            if next_lessons and next_lessons[0].get('lesson_id'):
                next_url = site_url_for('learn.lesson_by_id', _base_url=site_url,
                                        lesson_id=next_lessons[0]['lesson_id'], **{'from': 'linear_plan_continuation'})
        if next_url:
            buttons.append([{
                'text': '\U0001f3af Открыть план',
                'url': next_url,
            }])
        reply_markup = {'inline_keyboard': buttons} if buttons else None
        return '\n'.join(lines), reply_markup

    # Onboarding block for new users
    onboarding = plan.get('onboarding')
    if onboarding:
        lines.append('Предлагаю начать с одного короткого шага (10\u201315 минут).')
        lines.append('')

        first = onboarding.get('first_lesson')
        if first:
            level_code = first.get('level_code', 'A1')
            module_num = first.get('module_number', 1)
            module_title = first.get('module_title', '')
            grammar = first.get('grammar_topic_title')
            minutes = first.get('estimated_minutes', 12)

            grammar_part = f' \u2014 грамматика: {grammar}' if grammar else ''
            lines.append(
                f'1. \U0001f4da {level_code} / Модуль {module_num}: '
                f'"{module_title}"{grammar_part} (~{minutes} мин)'
            )
            if url := site_url_for('learn.learn_by_module', _base_url=site_url,
                                   level_code=level_code.lower(), module_number=module_num):
                lines.append(f'   \U0001f517 {url}')
            lines.append('')

        books = onboarding.get('available_books')
        if books:
            total = onboarding.get('total_books', len(books))
            lines.append('Если останутся силы (5\u201310 минут):')
            lines.append('')
            lines.append(f'2. \U0001f4d5 Чтение (пара страниц) \u2014 '
                         f'выберите любую книгу ({total} на выбор):')
            for b in books:
                book_url = site_url_for('books.book_details', _base_url=site_url, book_id=b['id'])
                suffix = f' \u2014 \U0001f517 {book_url}' if book_url else ''
                lines.append(f'   \u2022 {b["title"]}{suffix}')
            if total > len(books):
                lines.append(f'   ...и ещё {total - len(books)}')
            lines.append('   \U0001f4a1 Во время чтения: любое слово можно '
                         'перевести "на лету", послушать озвучку, '
                         'и добавить в изучение через SRS + QUIZ.')
            lines.append('')

        if onboarding.get('no_words'):
            lines.append('3. \U0001f0cf Карточки (2\u20133 мин)')
            if deck_url := site_url_for('study.create_deck', _base_url=site_url):
                words_url = site_url_for('words.word_list', _base_url=site_url)
                lines.append(f'   \u2022 Создайте свою колоду: \U0001f517 {deck_url}')
                lines.append(f'   \u2022 Затем выберите слова и добавьте в колоду: \U0001f517 {words_url}')
            lines.append('   Мини-цель: добавьте 3\u20135 слов из урока/книги.')
            lines.append('')

        return '\n'.join(lines), None

    # Regular plan — structured blocks with direct links
    step = 1

    # Block 1: Next lesson (always shown if available)
    if plan.get('next_lesson'):
        nl = plan['next_lesson']
        module_num = nl.get('module_number', '')
        lesson_type = nl.get('lesson_type')
        minutes = _lesson_minutes(lesson_type)
        lesson_id = nl.get('lesson_id')

        lines.append(f'План-минимум на сегодня (10\u201315 минут):')
        lines.append(
            f'{step}) \U0001f3af Модуль {module_num} \u2014 '
            f'следующий урок: {nl["title"]} (~{minutes} мин)'
        )
        if lesson_id and (url := site_url_for('learn.lesson_by_id', _base_url=site_url, lesson_id=lesson_id)):
            lines.append(f'\U0001f517 {url}')
        lines.append('')
        step += 1

        # "If you have extra time" separator
        extra_blocks = []
        if plan.get('grammar_topic'):
            extra_blocks.append('grammar')
        if True:  # words block is always shown
            extra_blocks.append('words')
        if plan.get('book_to_read') or plan.get('suggested_books'):
            extra_blocks.append('books')

        if extra_blocks:
            lines.append('Если есть ещё 5\u201310 минут:')
            lines.append('')

    # Block 2: Grammar quick review
    if plan.get('grammar_topic'):
        gt = plan['grammar_topic']
        topic_id = gt.get('topic_id')
        summary = gt.get('telegram_summary')

        lines.append(f'{step}) \U0001f9e0 Быстрый повтор грамматики (3\u20135 мин)')
        if summary:
            # Replace HTML <br> tags with newlines — Telegram doesn't support <br>
            summary = re.sub(r'<br\s*/?>', '\n', summary)
            lines.append(summary)
        lines.append(f'Если хотите потренироваться: Grammar Lab \u2014 {gt["title"]} + quiz')
        if topic_id and (url := site_url_for('grammar_lab.practice', _base_url=site_url, topic_id=topic_id)):
            lines.append(f'\U0001f517 {url}')
        lines.append('')
        step += 1

    # Block 3: Words — review / all done / add new
    words_due = plan.get('words_due', 0)
    has_any_words = plan.get('has_any_words', False)
    lines.append(f'{step}) \U0001f4d6 Слова (3\u20135 мин)')
    if words_due > 0:
        lines.append(f'Есть {words_due} слов на повторение \u2014 повторите их.')
        word_url = cards_url or site_url_for('study.cards', _base_url=site_url)
        if word_url:
            lines.append(f'\U0001f517 {word_url}')
    elif has_any_words:
        lines.append('\u2705 Все слова на сегодня повторены! Завтра будут новые.')
    else:
        lines.append('Добавьте 5\u201310 новых слов:')
        if url := site_url_for('words.word_list', _base_url=site_url):
            lines.append(f'\U0001f517 {url}')
    lines.append('')
    step += 1

    # Block 4: Book course reading OR regular reading
    bc = plan.get('book_course_lesson')
    bc_is_reading = bc and bc.get('lesson_type') == 'reading'

    if bc_is_reading:
        # Book course reading lesson replaces regular reading
        course_title = bc.get('course_title', 'Book Course')
        day_num = bc.get('day_number', '')
        minutes = bc.get('estimated_minutes', 10)
        lines.append(f'{step}) \U0001f4d6 {course_title} \u2014 '
                     f'День {day_num}, чтение (~{minutes} мин)')
        if url := book_course_lesson_url(bc, site_url):
            lines.append(f'\U0001f517 {url}')
        lines.append('')
        step += 1
    else:
        book = plan.get('book_to_read')
        suggested = plan.get('suggested_books')
        if book or suggested:
            lines.append(f'{step}) \U0001f4d5 Чтение (по желанию) 5\u201310 мин')
            if book:
                lines.append(book['title'])
                if book.get('id') and (url := site_url_for('books.book_details', _base_url=site_url, book_id=book['id'])):
                    lines.append(f'\U0001f517 {url}')
            elif suggested:
                lines.append('Выберите книгу:')
                for sb in suggested:
                    if url := site_url_for('books.book_details', _base_url=site_url, book_id=sb['id']):
                        lines.append(f'\u2022 {sb["title"]} \u2014 \U0001f517 {url}')
                    else:
                        lines.append(f'\u2022 {sb["title"]}')
            lines.append('\U0001f4a1 Чтение помогает закреплять лексику в контексте '
                         'и привыкать к структуре фраз.')
            lines.append('(слово \u2192 перевод/озвучка \u2192 добавить в SRS + QUIZ)')
            lines.append('')
            step += 1

    # Block 5: Book course practice (when not reading)
    if bc and not bc_is_reading:
        course_title = bc.get('course_title', 'Book Course')
        lesson_type = bc.get('lesson_type', 'practice')
        minutes = bc.get('estimated_minutes', 15)
        type_label = lesson_type.replace('_', ' ').title()
        lines.append(f'{step}) \U0001f9e9 {course_title} \u2014 {type_label} (~{minutes} мин)')
        if url := book_course_lesson_url(bc, site_url):
            lines.append(f'\U0001f517 {url}')
        lines.append('')

    # Build inline URL buttons for quick access
    buttons: list[list[dict]] = []
    lesson_id = (plan.get('next_lesson') or {}).get('lesson_id')
    if lesson_id and (url := site_url_for('learn.lesson_by_id', _base_url=site_url, lesson_id=lesson_id,
                                         **{'from': 'telegram'})):
        buttons.append([{
            'text': '\U0001f3af Начать урок',
            'url': url,
        }])
    if plan.get('words_due', 0) > 0:
        word_url = cards_url or site_url_for('study.cards', _base_url=site_url)
        if word_url and (url := site_url_from_path(word_url, _base_url=site_url, **{'from': 'telegram'})):
            buttons.append([{
                'text': f"\U0001f4d6 Повторить {plan['words_due']} слов",
                'url': url,
            }])
    topic_id = (plan.get('grammar_topic') or {}).get('topic_id')
    if topic_id and (url := site_url_for('grammar_lab.practice', _base_url=site_url, topic_id=topic_id,
                                        **{'from': 'telegram'})):
        buttons.append([{
            'text': '\U0001f9e0 Грамматика',
            'url': url,
        }])

    reply_markup = {'inline_keyboard': buttons} if buttons else None
    return '\n'.join(lines), reply_markup


def _format_lesson_types(types: list[str]) -> str:
    """Deduplicate and capitalize lesson types for display."""
    label_map: dict[str, str] = {
        'vocabulary': 'Vocabulary',
        'grammar': 'Grammar',
        'quiz': 'Quiz',
        'matching': 'Matching',
        'text': 'Text',
        'card': 'Cards',
        'anki_cards': 'Cards',
        'checkpoint': 'Checkpoint',
    }
    seen: list[str] = []
    for t in types:
        label = label_map.get(t, t.capitalize())
        if label not in seen:
            seen.append(label)
    return ', '.join(seen)


def format_evening_summary(user_name: str, summary: dict[str, Any],
                           streak: int, site_url: str,
                           tomorrow: dict[str, Any] | None = None,
                           user_id: int | None = None) -> tuple[str, dict | None]:
    """Format evening summary with metrics and reflection buttons.

    Returns (text, reply_markup) tuple.
    """
    lines = [f'Классный день, {user_name}! \U0001f525', '']
    lines.append('Итоги занятий за сегодня:')

    # Lessons count + types
    lessons_count = summary.get('lessons_count', 0)
    if lessons_count > 0:
        lesson_types = summary.get('lesson_types', [])
        types_str = f' ({_format_lesson_types(lesson_types)})' if lesson_types else ''
        lines.append(f'\u2705 Уроки: {lessons_count}{types_str}')

    # Grammar accuracy
    grammar_total = summary.get('grammar_exercises', 0)
    if grammar_total > 0:
        correct = summary.get('grammar_correct', 0)
        pct = round(correct / grammar_total * 100) if grammar_total else 0
        lines.append(f'\u270f\ufe0f Практика: {correct}/{grammar_total} верно ({pct}%)')

    # Words reviewed
    words = summary.get('words_reviewed', 0)
    if words > 0:
        lines.append(f'\U0001f4d6 Слова: {words} повторено')

    # Books read
    if summary.get('books_read'):
        for title in summary['books_read']:
            lines.append(f'\U0001f4d5 Чтение: {title}')

    # Book course lessons
    bc_count = summary.get('book_course_lessons_today', 0)
    if bc_count > 0:
        lines.append(f'\U0001f4d6 Книжный курс: {bc_count} '
                     f'{"урок" if bc_count == 1 else "урока" if bc_count < 5 else "уроков"} пройдено')

    # Streak
    if streak > 0:
        lines.append('')
        lines.append(f'\U0001f525 Стрик: {streak} дней')

    # Streak coin earned today
    if user_id:
        try:
            from datetime import date

            from app.achievements.models import StreakEvent
            coin_earned = StreakEvent.query.filter_by(
                user_id=user_id, event_type='earned_daily', event_date=date.today()
            ).first()
            if coin_earned:
                from app.achievements.streak_service import get_or_create_coins
                coins = get_or_create_coins(user_id)
                lines.append(f'\U0001f4b0 +1 streak coin (баланс: {coins.balance})')
        except Exception:
            pass  # Don't break evening summary if achievements unavailable

    # Tomorrow preview
    if tomorrow:
        module_num = tomorrow.get('module_number', '')
        lesson_type = tomorrow.get('lesson_type')
        minutes = _lesson_minutes(lesson_type)
        lesson_id = tomorrow.get('lesson_id')
        lines.append('')
        lines.append(
            f'Завтра начнём с: Модуль {module_num} \u2192 '
            f'{tomorrow["title"]} (~{minutes} мин)'
        )
        if lesson_id and (url := site_url_for('learn.lesson_by_id', _base_url=site_url, lesson_id=lesson_id)):
            lines.append(f'\U0001f517 {url}')

    text = '\n'.join(lines)

    # Reflection inline keyboard
    reply_markup = {
        'inline_keyboard': [[
            {'text': '\U0001f60c Легко', 'callback_data': 'reflect:easy'},
            {'text': '\U0001f605 Нормально', 'callback_data': 'reflect:ok'},
            {'text': '\U0001f635 Сложно', 'callback_data': 'reflect:hard'},
        ]]
    }

    return text, reply_markup


def _quick_action_url(kind: str, site_url: str, cards_url: str | None) -> str | None:
    if kind == 'words' and cards_url:
        return cards_url
    endpoint = {'words': 'study.cards', 'grammar': 'grammar_lab.index', 'lesson': 'learn.learn_index'}.get(kind)
    return site_url_for(endpoint, _base_url=site_url) if endpoint else None


def format_nudge(user_name: str, site_url: str,
                 quick_action: dict[str, Any] | None = None,
                 cards_url: str | None = None,
                 book_course_lesson: dict[str, Any] | None = None) -> str:
    """Format midday nudge — only sent when a quick action is available."""
    lines = [f'Здравствуйте, {user_name}! \U0001f642', '']

    if not quick_action and not book_course_lesson:
        return '\n'.join(lines)

    if quick_action:
        label = quick_action['label']
        minutes = quick_action['minutes']
        lines.append(f'Предлагаю короткое занятие \u2014 {label} (~{minutes} мин).')
        if url := _quick_action_url(quick_action['type'], site_url, cards_url):
            lines.append(f'\U0001f517 {url}')

    if book_course_lesson and site_url:
        bc = book_course_lesson
        course_title = bc.get('course_title', 'Book Course')
        day_num = bc.get('day_number', '')
        lines.append('')
        lines.append(f'\U0001f4d6 Или продолжите {course_title} \u2014 день {day_num}')
        if url := book_course_lesson_url(bc, site_url):
            lines.append(f'\U0001f517 {url}')

    return '\n'.join(lines)


def format_streak_alert(user_name: str, streak: int, site_url: str,
                        quick_action: dict[str, Any] | None = None,
                        cards_url: str | None = None) -> str:
    """Format friendly streak protection — no pressure."""
    lines = [f'{user_name}, ещё можно сохранить серию \U0001f642', '']
    lines.append(f'{streak} дней — жалко терять.')

    if quick_action:
        label = quick_action['label']
        minutes = quick_action['minutes']
        lines.append(f'Уделите {minutes} мин.: {label}.')
        if url := _quick_action_url(quick_action['type'], site_url, cards_url):
            lines.append(f'\U0001f517 {url}')
    else:
        lines.append('Уделите 2–3 минуты: пару карточек или 1 упражнение.')
        url = _quick_action_url('words', site_url, cards_url) if site_url else None
        if url:
            lines.append(f'\U0001f517 {url}')

    lines.append('')
    lines.append('Выберите одно занятие, и на сегодня достаточно.')

    return '\n'.join(lines)


def format_streak_repair_alert(user_name: str, streak: int,
                                cost: int, balance: int,
                                site_url: str) -> tuple[str, dict | None]:
    """Format streak repair alert when streak has a repairable missed date.

    Returns (text, reply_markup) tuple.
    """
    lines = [
        f'\u26a0\ufe0f Серия прервалась! Было: {streak} дней',
        '',
        '\U0001f3af Выполните план на 100% \u2014 серия восстановится бесплатно',
        f'\U0001f4b0 Или восстановите за {cost} coins (баланс: {balance})',
    ]

    buttons: list[list[dict]] = []
    if balance >= cost:
        buttons.append([{
            'text': f'\U0001f4b0 Восстановить за {cost} coins',
            'callback_data': 'streak_repair',
        }])
    if url := site_url_for('study.index', _base_url=site_url, **{'from': 'telegram'}):
        buttons.append([{
            'text': '\U0001f3af Начать заниматься',
            'url': url,
        }])

    reply_markup = {'inline_keyboard': buttons} if buttons else None
    return '\n'.join(lines), reply_markup


def format_weekly_report(report: dict[str, Any], site_url: str) -> str:
    """Format weekly report message."""
    week_start = report['week_start']
    week_end = report['week_end']

    lines = [
        '\U0001f4ca Неделя '
        f'{week_start.day}.{week_start.month:02d}–{week_end.day}.{week_end.month:02d}',
        '',
    ]

    lines.append(f"Активных дней: {report['active_days']} из 7")

    if report.get('lessons_completed', 0) > 0:
        lines.append(f"Уроков пройдено: {report['lessons_completed']}")
    if report.get('exercises_done', 0) > 0:
        lines.append(f"Упражнений решено: {report['exercises_done']}")
    if report.get('words_in_srs', 0) > 0:
        lines.append(f"Слов на повторении: {report['words_in_srs']}")

    streak = report.get('streak', 0)
    if streak > 0:
        lines.append(f'Стрик: {streak} дн. \U0001f525')

    lines.append('')

    # Comparison with previous week
    prev_lessons = report.get('prev_lessons', 0)
    curr_lessons = report.get('lessons_completed', 0)
    diff = curr_lessons - prev_lessons

    if report['active_days'] <= 1:
        prev_days = report.get('prev_active_days', 0)
        if prev_days > report['active_days']:
            lines.append(f'На прошлой неделе было {prev_days} дн.')
        lines.append('Попробуйте на этой неделе заниматься хотя бы через день —')
        lines.append('даже 10 минут лучше, чем ничего.')
    elif diff > 0:
        lines.append(f'\U0001f4c8 На {diff} уроков больше, чем на прошлой неделе!')
        lines.append('')
        lines.append('Так держать! Новая неделя — новые возможности.')
    elif diff == 0 and curr_lessons > 0:
        lines.append('Стабильный результат! Продолжайте в том же духе.')
    else:
        lines.append('Новая неделя — новые возможности!')

    if url := site_url_for('study.index', _base_url=site_url):
        lines.append(f'\U0001f517 {url}')

    # Invite prompt
    lines.append('')
    lines.append('👥 Учитесь с друзьями! Отправьте /invite, чтобы получить ссылку для приглашения.')

    return '\n'.join(lines)


_PHASE_EMOJI: dict[str, str] = {
    'recall': '\U0001f9e0',
    'learn': '\U0001f4da',
    'use': '\u270d\ufe0f',
    'read': '\U0001f4d6',
    'check': '\u2705',
    'close': '\U0001f3c1',
}

_MISSION_EMOJI: dict[str, str] = {
    'progress': '\U0001f680',
    'repair': '\U0001f527',
    'reading': '\U0001f4d6',
}


def format_mission_plan_text(plan: dict[str, Any]) -> str:
    """Format mission-based plan for Telegram display.

    Returns formatted text with mission title, reason, numbered phases,
    and completion status.
    """
    mission = plan.get('mission', {})
    phases = plan.get('phases', [])

    mission_type = mission.get('type', 'progress')
    mission_emoji = _MISSION_EMOJI.get(mission_type, '\U0001f4cb')
    title = mission.get('title', 'План на сегодня')
    reason = mission.get('reason_text', '')

    done_count = sum(1 for p in phases if p.get('completed'))
    total_count = len(phases)

    lines = [f'{mission_emoji} {title} ({done_count}/{total_count})', '']

    if reason:
        lines.append(reason)
        lines.append('')

    for i, phase in enumerate(phases, 1):
        phase_kind = phase.get('phase', '')
        completed = phase.get('completed', False)
        phase_title = phase.get('title', '')

        if completed:
            status = '\u2705'
        elif i == 1 or (i > 1 and phases[i - 2].get('completed')):
            status = '\u25b6\ufe0f'
        else:
            status = '\u2b1c'

        phase_emoji = _PHASE_EMOJI.get(phase_kind, '\U0001f539')
        lines.append(f'{status} {i}. {phase_emoji} {phase_title}')

    if done_count == total_count and total_count > 0:
        lines.append('')
        completion = plan.get('completion', {}) or {}
        message = completion.get('message', 'Миссия выполнена! Отличная работа \U0001f389')
        lines.append(message)

    return '\n'.join(lines)


def format_mission_morning_reminder(user_name: str, streak: int,
                                     plan: dict[str, Any],
                                     site_url: str) -> tuple[str, dict | None]:
    """Format morning reminder for mission-based plan.

    Returns (text, reply_markup) tuple.
    """
    lines = [f'Доброе утро, {user_name} \U0001f642', '']

    if streak > 0:
        lines.append(f'\U0001f525 {streak} дней подряд \u2014 отличный темп!')
        lines.append('')

    lines.append(format_mission_plan_text(plan))

    buttons: list[list[dict]] = []
    if url := site_url_for('study.index', _base_url=site_url, **{'from': 'telegram'}):
        buttons.append([{
            'text': '\U0001f3af Начать занятие',
            'url': url,
        }])

    reply_markup = {'inline_keyboard': buttons} if buttons else None
    return '\n'.join(lines), reply_markup


def format_word_of_day(word_data: dict, site_url: str) -> tuple[str, dict | None]:
    """Format Word of the Day message for Telegram.

    Returns (text, reply_markup) tuple. Returns (None, None) if no word data.
    """
    if not word_data:
        return None, None

    text = '\U0001f4da \u0421\u043b\u043e\u0432\u043e \u0434\u043d\u044f\n\n'
    text += f'\U0001f1ec\U0001f1e7 <b>{word_data["word"]}</b>\n'
    text += f'\U0001f1f7\U0001f1fa {word_data["translation"]}\n'
    if word_data.get('context_sentence'):
        # Truncate long context
        ctx = word_data['context_sentence']
        if len(ctx) > 200:
            ctx = ctx[:197] + '...'
        text += f'\n\U0001f4ac <i>{ctx}</i>\n'
    text += '\n\u2753 \u0422\u044b \u0437\u043d\u0430\u0435\u0448\u044c \u044d\u0442\u043e \u0441\u043b\u043e\u0432\u043e?'

    reply_markup = {
        'inline_keyboard': [[
            {'text': '\u2705 \u0417\u043d\u0430\u044e', 'callback_data': 'wotd_know'},
            {'text': '\u274c \u041d\u0435 \u0437\u043d\u0430\u044e', 'callback_data': 'wotd_dont_know'},
        ]]
    }

    return text, reply_markup
