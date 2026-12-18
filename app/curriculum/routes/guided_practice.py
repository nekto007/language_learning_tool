"""Cookie/CSRF transport for the same course engine used by native clients."""

from functools import wraps
import re
from typing import Any
from flask_babel import gettext
from flask import Response, g, jsonify, make_response, render_template, request, url_for
from flask_login import current_user, login_required

from app import limiter
from app.api.errors import api_error
from app.curriculum.lesson_preview import is_admin_lesson_preview
from app.curriculum.localizations import learner_lesson, lesson_locale, lesson_text
from app.curriculum.grammar_theory import grammar_audio_url, guided_grammar_theory
from app.curriculum.models import Lessons, LessonProgress
from app.curriculum.reading_passage import reading_feedback, reading_passage
from app.curriculum.constants import is_objective_practice
from app.curriculum.translation_feedback import TRANSLATION_TYPES, project_translation_feedback
from app.curriculum.routes.lessons import is_lesson_retry_requested, lessons_bp, maybe_reset_lesson_progress
from app.curriculum import web_practice_round
from app.utils.rate_limit_helpers import get_authenticated_user_key


def _saved_sentence_score(lesson: Lessons) -> float | None:
    """Read completions that predate a resumable practice receipt."""
    if lesson.type != 'sentence_completion':
        return None
    progress = LessonProgress.query.filter_by(
        user_id=current_user.id, lesson_id=lesson.id, status='completed',
    ).first()
    if progress is None or (isinstance(progress.data, dict) and progress.data.get('_native_submission')):
        return None
    if is_lesson_retry_requested(lesson.id):
        # Keep the editor available after reload while this older result has
        # no web receipt. The stored completion itself stays intact.
        maybe_reset_lesson_progress(progress)
        return None
    return progress.last_score if progress.last_score is not None else progress.score


def render_practice(lesson: Lessons, *, resume_correction: bool = False) -> Response:
    from app.api.native_lessons import NativeLessonError
    from app.curriculum.path_view import LESSON_TYPE_ICONS
    from app.curriculum.service import current_course_lesson, get_next_lesson

    preview = is_admin_lesson_preview()
    course = preview or request.args.get('from') != 'linear_plan'
    module = lesson.module
    back = url_for('learn.learn_index')
    if course and module and module.level:
        back = url_for('learn.learn_by_module', level_code=module.level.code.lower(), module_number=module.number)
    groups = []
    preview_document = None
    if preview:
        try:
            if lesson.type == 'collocation_matching' and not resume_correction:
                from app.curriculum.collocation_round import preview_groups

                groups = preview_groups(lesson)
            if not groups:
                preview_document = _preview_document(lesson)
        except NativeLessonError:
            if module.curriculum_version == 2:
                fix_url = url_for('course_v2_admin.module_detail', module_id=module.id,
                                  _anchor=f'lesson-{lesson.number}')
            else:
                fix_url = url_for('curriculum_admin.edit_lesson', lesson_id=lesson.id)
            return make_response(render_template(
                'curriculum/lessons/empty_content.html', lesson=lesson, preview_fix_url=fix_url,
            ), 422)
    if lesson.type == 'collocation_matching' and not resume_correction:
        from app.curriculum.collocation_round import supports_grouped_page

        if groups or (not preview and supports_grouped_page(lesson, course)):
            response = make_response(render_template(
                'curriculum/lessons/collocation_pairs.html', lesson=lesson, course_practice=course,
                course_back=back if course else url_for('words.dashboard'),
                preview_groups=groups,
            ))
            response.cache_control.private = True
            response.cache_control.no_store = True
            g.course_lesson_open_deferred = True
            return response
    saved_score = None if preview else _saved_sentence_score(lesson)
    following = None
    if course and not preview:
        if saved_score is None:
            following = get_next_lesson(lesson.id)
        else:
            candidate = current_course_lesson(lesson.module_id, current_user.id)
            if candidate and (candidate.number, candidate.id) > (lesson.number, lesson.id):
                following = candidate
    context = {} if course else {'from': 'linear_plan', 'slot': request.args.get('slot')}
    practice_retry_url = url_for('learn.lesson_by_id', lesson_id=lesson.id, retry='true', **context)
    response = make_response(render_template(
        "curriculum/lessons/guided_practice.html", lesson=lesson, course_practice=course,
        course_back=back, course_next=url_for('learn.lesson_by_id', lesson_id=following.id) if following else None,
        course_next_title=following.title if following else None,
        course_next_number=following.number if following else None,
        course_next_icon=LESSON_TYPE_ICONS.get(following.type) if following and lesson.type == 'audio_fill_blank' else None,
        lesson_icons=sorted(set(LESSON_TYPE_ICONS.values())) if lesson.type == 'audio_fill_blank' else (),
        saved_sentence_score=saved_score, practice_retry_url=practice_retry_url,
        reading_passage=reading_passage(lesson),
        grammar_explanation=guided_grammar_theory(lesson.content, authored=lesson.module.curriculum_version == 2)
        if lesson.type == 'grammar' else None,
        grammar_audio_url=grammar_audio_url,
        preview_document=preview_document,
    ))
    if saved_score is not None:
        response.cache_control.private = True
        response.cache_control.no_store = True
    else:
        g.course_lesson_open_deferred = True
    return response


def _preview_document(lesson: Lessons) -> dict:
    from app.api.native_lessons import _content, project_course_document, project_questions

    questions = project_questions(lesson)
    payload = project_course_document(lesson, questions, _content(lesson))
    if lesson.type == 'grammar' and questions:
        _project_web_grammar(lesson, questions)
    if lesson.type == 'sentence_completion':
        _project_web_sentence(lesson, payload)
    if lesson.type == 'final_test':
        from app.curriculum.final_exam import web_translation_instructions

        web_translation_instructions(lesson, payload['questions'])
    return payload


def uses_legacy_practice(lesson):
    """Do not strand a pre-rollout browser draft in a different editor."""
    if lesson.type == "final_test":
        return False
    if request.args.get("ui") == "legacy":
        return True
    progress = LessonProgress.query.filter_by(
        user_id=current_user.id, lesson_id=lesson.id, status="in_progress"
    ).first()
    data = progress.data if progress and isinstance(progress.data, dict) else {}
    if "_native_submission" in data or "quiz_correction" in data:
        return False
    return any(data.get(key) for key in ("answers", "user_answers", "word_attempts", "cm_misses"))


def course_errors(view):
    @wraps(view)
    def wrapped(lesson_id, *args, **kwargs):
        from app.api.native_lessons import NativeLessonError, visible_native_lesson

        try:
            visible_native_lesson(lesson_id)
            response = view(lesson_id, *args, **kwargs)
        except NativeLessonError as error:
            if error.code == 'rate_limit_exceeded':
                from app.utils.db import db

                db.session.rollback()
            messages = {
                'access_denied': gettext('Аккаунт изменился. Открой страницу снова.'),
                'invalid_input': gettext('Проверьте ответ и попробуйте ещё раз.'),
                'lesson_changed': gettext('Урок изменился. Откройте его заново.'),
                'lesson_locked': gettext('Сначала завершите предыдущее задание'),
                'not_found': gettext('Урок не найден.'),
                'plan_paused': gettext('План на паузе'),
                'rate_limit_exceeded': gettext('Слишком много попыток. Попробуйте позже.'),
                'unsupported_lesson': gettext('Содержимое урока недоступно'),
            }
            message = messages.get(error.code) or gettext('Не удалось сохранить ответ. Попробуйте ещё раз.')
            response = api_error(error.code, message, error.status)
        response = make_response(response)
        response.headers["Cache-Control"] = "private, no-store"
        return response

    return wrapped


def _grammar_be_sections(content: dict) -> list[dict]:
    legacy = content.get('legacy_content')
    if not isinstance(legacy, dict) or legacy.get('external_key') != 'curriculum:grammar:A1:01:to_be':
        return []
    return (guided_grammar_theory(content) or {}).get('sections', [])


def _grammar_be_forms(sections: list[dict]) -> list[dict[str, Any]]:
    """Group the authored To Be table for its related practice questions."""
    table = next((section.get('table') for section in sections if section.get('subtitle') == 'Формы глагола BE'), None)
    if not isinstance(table, list):
        return []
    groups = {'am': ['I'], 'is': ['He', 'She', 'It'], 'are': ['You', 'We', 'They']}
    found: dict[str, set[str]] = {}
    for row in table:
        form = row.get('form') if isinstance(row, dict) else None
        if not isinstance(form, str) or form not in groups:
            return []
        pronouns = str(row.get('pronoun') or '').partition(' (')[0].split('/')
        found.setdefault(form, set()).update(pronouns)
    if any(found.get(form) != set(pronouns) for form, pronouns in groups.items()):
        return []
    return [{'pronouns': pronouns, 'form': form} for form, pronouns in groups.items()]


def _grammar_be_negation_examples(sections: list[dict], row: dict) -> list[dict[str, str]] | None:
    from app.api.native_lessons import plain
    from app.curriculum.answer_review_edits import answer_aliases
    from app.utils.normalization import normalize_quiz_answer

    section = next((item for item in sections if item.get('subtitle') == 'Отрицательная форма (Negative)'), {})
    rules = section.get('rules')
    if not isinstance(rules, list):
        return None
    rule = next((item for item in rules if isinstance(item, dict)
                 and item.get('rule') == 'Полная форма: подлежащее + am/is/are + not'), None)
    if not rule or not isinstance(rule.get('examples'), list):
        return None
    answers = {
        normalize_quiz_answer(answer)
        for answer in [row.get('correct_answer'), row.get('answer'), *answer_aliases(row)]
        if isinstance(answer, str)
    }
    examples = []
    for example in rule['examples']:
        parts = re.split(r'\s+[-—–]\s+', plain(example), maxsplit=1)
        if len(parts) == 2 and not any(normalize_quiz_answer(variant) in answers for variant in parts[0].split(' / ')):
            examples.append({'english': parts[0], 'translation': parts[1]})
    return examples


def _project_web_grammar(lesson: Lessons, questions: list[dict]) -> None:
    from app.api.native_content import content_for, rows_for
    from app.api.native_lessons import plain
    from app.curriculum.blank_answers import (
        BLANK_TYPES, blank_instruction, canonical_blank_key, completed_blank_answers, has_blank_format_conflict,
        normalize_completed_blank,
    )

    content = content_for(lesson)
    rows = rows_for(lesson, content)
    be_sections = _grammar_be_sections(content)
    forms = _grammar_be_forms(be_sections)
    for question in questions:
        row = rows[int(question['id'])]
        if forms and row.get('guided_rule_id') == 'forms':
            question['web_grammar_forms'] = forms
        if question['input'] != 'text':
            continue
        if (row.get('type') == 'transformation' and row.get('guided_rule_id') == 'negative'
                and question['prompt'] == 'He is tired.'
                and (examples := _grammar_be_negation_examples(be_sections, row)) is not None):
            question.update(web_instruction=lesson_text(
                                lesson, 'Преобразуйте предложение в отрицательное.', 'Make the sentence negative.',
                            ),
                            web_answer_size='phrase', web_be_negation=examples)
            continue
        authored = plain(row.get('instruction'))
        instruction = authored.casefold()
        one_gap = row.get('type') in BLANK_TYPES and len(re.findall(r'_{2,}', question['prompt'])) == 1
        english = lesson_locale(lesson) != 'ru'
        if one_gap and re.search(r'one word|only the form' if english else r'одно слово|одним словом|только форму', instruction):
            question['web_answer_size'] = 'word'
        elif re.search(r'(?:кратк\w+|коротк\w+)\s+(?:фраз\w+|ответ\w+)', instruction) or (
            one_gap and re.search(r'кратк\w+|коротк\w+|фраз\w+', instruction)
        ):
            question['web_answer_size'] = 'phrase'
        elif one_gap and not re.search(r'full sentence|whole sentence' if english else r'предложени\w+|целиком', instruction):
            question['web_answer_size'] = 'word'
        if row.get('type') not in BLANK_TYPES:
            continue
        key = row.get('correct_answer') if row.get('guided_key') else canonical_blank_key(row)
        projected = plain(blank_instruction(row, locale=lesson_locale(lesson)))
        remainder = ''
        if projected != authored and question['instruction'].startswith(projected):
            remainder = question['instruction'][len(projected):]
            question['web_instruction'] = (authored or gettext("Заполните пропуск.")) + remainder
        if row.get('exact_answer') is True or not completed_blank_answers(row, key):
            continue
        if question.get('web_grammar_forms') and question['prompt'] == 'I ___ a student.':
            question['web_instruction'] = gettext("Заполните пропуск правильной формой be.") + remainder
        elif has_blank_format_conflict(row):
            short_instruction = question.get('web_instruction', question['instruction'])
            prefix = gettext("Для краткого ответа:")
            if not short_instruction.casefold().startswith(prefix.casefold()):
                question['web_instruction'] = prefix + ' ' + short_instruction
        word = question.get('web_answer_size') == 'word' and isinstance(key, str) and (
            len(normalize_completed_blank(key).split()) == 1
        )
        question['web_answer_format'] = (
            gettext("Введите одно слово или предложение целиком.")
            if word else
            gettext("Можно ввести пропущенную часть или предложение целиком.")
        )


_SENTENCE_MASK = re.compile(r"[A-Za-z0-9]•*(?:['’ʼ-][A-Za-z0-9•]+)*(?: +[A-Za-z0-9]•*(?:['’ʼ-][A-Za-z0-9•]+)*)*")


def _sentence_hint(row: dict) -> str:
    hint = row.get('hint')
    if not isinstance(hint, str):
        return ''
    hint = hint.strip()
    if '•' not in hint or not _SENTENCE_MASK.fullmatch(hint):
        return ''
    answer = row.get('answer')
    if not isinstance(answer, str):
        return ''
    words = re.findall(r"[A-Za-z0-9]+(?:['’ʼ-][A-Za-z0-9]+)*", answer)
    masks = hint.split()
    if len(words) != len(masks):
        return ''
    result = []
    for word, mask in zip(words, masks, strict=True):
        # Keep the author's revealed initials, but count letters from the
        # corresponding word so punctuation in old masks adds no bullets.
        if word[0].casefold() != mask[0].casefold():
            return ''
        parts = re.split(r"(['’ʼ-])", word)
        authored = re.findall(r"[A-Za-z0-9•]+", mask)
        for index in range(0, len(parts), 2):
            text = parts[index]
            piece = authored[index // 2] if index // 2 < len(authored) else ''
            initial = piece[:1] if text[0].casefold() == piece[:1].casefold() else ''
            parts[index] = initial + '•' * (len(text) - len(initial))
        result.append(''.join(parts))
    return ' '.join(result) if any('•' in mask for mask in result) else ''


def _project_web_sentence(lesson: Lessons, payload: dict) -> None:
    from app.api.native_content import rows_for
    from app.curriculum.grading import text_answer_variants
    from app.grammar_lab.guided_learning import question_help

    rows = rows_for(lesson)
    payload['theory'] = []
    for question in payload['questions']:
        index = int(question['id'])
        row = rows[index]
        keys = [row.get('answer'), *(row.get('acceptable_answers') or [])]
        phrase = any(isinstance(key, str) and
                     (len(key.split()) > 1 or any(' ' in value for value in text_answer_variants(key)))
                     for key in keys)
        question.update(
            web_answer_size='phrase' if phrase else 'word',
            web_has_hint=bool(_sentence_hint(row)),
            theory_help=question_help(lesson.content, row, index, len(rows)),
        )
    modes = {row['mode'] if row.get('mode') in ('collocation', 'transformation') else 'vocab' for row in rows}
    instruction = ('Дополните предложение подходящим словом или выражением.'
                   if len(modes) > 1 else 'Дополните предложение.')
    if payload.get('explanation_locale', 'ru') == 'ru':
        for question in payload['questions']:
            question['instruction'] = instruction


def _practice_sentence_hint(lesson_id: int, question_id: str) -> Response:
    from app.api.native_content import rows_for
    from app.api.native_lessons import NativeLessonError, _guard_plan, _lesson_and_progress, lesson_revision

    lesson, _ = _lesson_and_progress(lesson_id)
    lesson = learner_lesson(lesson)
    if lesson.type != 'sentence_completion':
        raise NativeLessonError('not_found', 404)
    if request.args.get('mode') != 'course':
        _guard_plan(lesson_id)
    if request.args.get('revision') != lesson_revision(lesson):
        raise NativeLessonError('lesson_changed', 409)
    if not re.fullmatch(r'0|[1-9][0-9]{0,3}', question_id):
        raise NativeLessonError('invalid_input')
    rows = rows_for(lesson)
    index = int(question_id)
    hint = _sentence_hint(rows[index]) if index < len(rows) else ''
    if not hint:
        raise NativeLessonError('not_found', 404)
    response = jsonify(success=True, hint=hint, account_id=str(current_user.id))
    response.cache_control.private = True
    response.cache_control.no_store = True
    return response


@lessons_bp.get("/api/lesson/<int:lesson_id>/practice")
@login_required
@limiter.limit("60 per minute", key_func=get_authenticated_user_key)
@course_errors
def practice_document(lesson_id):
    from app.api.native_lessons import _signer, course_document, session_lesson
    from app.utils.time_utils import get_user_local_date

    if request.args.get("result_identity") == "1":
        return _practice_result_identity(lesson_id)
    if "hint" in request.args:
        return _practice_sentence_hint(lesson_id, request.args["hint"])
    value = course_document(lesson_id, deferred=True, web_course=request.args.get('mode') == 'course').get_json()
    value["account_id"] = str(current_user.id)
    value["lesson"]["study_day"] = get_user_local_date(current_user.id).isoformat()
    translation_hints = {}
    claims = _signer().loads(value["lesson"]["session_token"])
    lesson = session_lesson(Lessons.query.get(lesson_id), claims)
    if value["lesson"]["type"] == "grammar" and value["lesson"]["questions"]:
        _project_web_grammar(lesson, value["lesson"]["questions"])
    if lesson.type == 'dictation':
        from app.api.native_content import content_for
        from app.api.native_lessons import plain
        from app.curriculum.routes.lessons import _dictation_items_from_content

        content = content_for(lesson)
        if content.get('gaps'):
            gaps = _dictation_items_from_content(content, hint_chars=0)
            for question, gap in zip(value['lesson']['questions'], gaps, strict=True):
                question['dictation_hint'] = plain(gap['hint']) or None
    if value["lesson"]["type"] == "sentence_completion":
        _project_web_sentence(lesson, value["lesson"])
    if value["lesson"]["type"] in TRANSLATION_TYPES:
        from app.curriculum.translation_help import help_rows, translation_help

        rows = help_rows(lesson)
        # The shared question projector uses the lesson's language for these
        # lines, independently of the website's language.
        help_prefixes = (
            lesson_text(lesson, "Слова для перевода: ", "Word bank: "),
            lesson_text(lesson, "Подсказка: ", "Hint: "),
        )
        for question in value["lesson"]["questions"]:
            row = rows[int(question["id"])]
            question['instruction'] = '\n'.join(
                line for line in question['instruction'].splitlines()
                if not line.startswith(help_prefixes)
            )
            hint = translation_help(lesson, row, int(question['id']))
            if hint:
                question['web_translation_help_label'] = hint['label']
                translation_hints[question['id']] = hint
    if value["lesson"]["type"] == "final_test" and not is_lesson_retry_requested():
        _attach_legacy_exam_answers(value, lesson_id)
    if value["lesson"].get("quiz_family") and not is_lesson_retry_requested():
        progress = LessonProgress.query.filter_by(user_id=current_user.id, lesson_id=lesson_id).first()
        if progress and progress.status == 'in_progress':
            answers = _legacy_quiz_answers(value["lesson"]["questions"], progress)
            if answers:
                value["lesson"]["resume_answers"] = answers
    if value["lesson"].get("quiz_family") or request.args.get("weighted") == "1":
        web_practice_round.attach_round(value, lesson_id)
    if translation_hints and not value["lesson"].get("web_round"):
        # A browser already in the pre-round editor can continue to use help.
        # These attempts cannot establish independence from the first check.
        for question in value["lesson"]["questions"]:
            if question['id'] in translation_hints:
                question['web_untracked_translation_help'] = translation_hints[question['id']]
    return _opened_practice_response(lesson_id, value)


def _opened_practice_response(lesson_id: int, value: dict) -> Response:
    from app.curriculum.lesson_observation import record_course_lesson_open
    from app.utils.db import db

    response = jsonify(value)
    if request.method != 'HEAD':
        lesson = db.session.get(Lessons, lesson_id)
        if lesson is not None and record_course_lesson_open(lesson):
            db.session.commit()
    return response


def _practice_result_identity(lesson_id: int) -> Any:
    """Revalidate a read-only browser result even when the plan is paused."""
    from app.api.native_lessons import _lesson_and_progress, lesson_revision

    lesson, progress = _lesson_and_progress(lesson_id)
    lesson = learner_lesson(lesson)
    identity = {"id": lesson.id, "type": lesson.type, "content_revision": lesson_revision(lesson)}
    if lesson.type == 'grammar':
        identity["completed"] = getattr(progress, 'status', None) == 'completed'
    return jsonify(
        success=True, account_id=str(current_user.id), lesson=identity,
    )


def _attach_legacy_exam_answers(value: dict, lesson_id: int) -> None:
    from app.api.native_lessons import project_questions
    from app.curriculum.final_exam import encode_saved_answers

    progress = LessonProgress.query.filter_by(user_id=current_user.id, lesson_id=lesson_id).first()
    lesson = learner_lesson(Lessons.query.get(lesson_id))
    questions = project_questions(lesson)
    answers = _legacy_final_answers(questions, progress, lesson=lesson)
    if answers:
        value['lesson']['resume_answers'] = encode_saved_answers(lesson_id, questions, answers)


def _legacy_final_answers(questions: list[dict[str, Any]], progress: LessonProgress | None,
                          *, lesson: Lessons) -> dict[str, str]:
    """Migrate only learner input; never expose old client verdicts or keys.

    Legacy option values were visible labels rather than stable source IDs.
    Matching stored pairs alongside a display string. Reconstruct only values
    that fit the new editor exactly; ambiguous/stale input is left unanswered.
    """
    import json
    from app.api.native_content import _converted
    from app.api.native_lessons import NativeLessonError
    from app.curriculum.progress_drafts import final_draft_origin_matches

    if not progress or progress.status != "in_progress" or not isinstance(progress.data, dict):
        return {}
    if not final_draft_origin_matches(lesson, progress):
        return {}
    saved = progress.data.get("answers") or progress.data.get("user_answers")
    if not isinstance(saved, (dict, list)):
        return {}
    result = {}
    for q in questions:
        index = int(q["id"])
        entry = saved[index] if isinstance(saved, list) and index < len(saved) else (
            saved.get(q["id"], saved.get(index)) if isinstance(saved, dict) else None)
        value = entry.get("value") if isinstance(entry, dict) else entry
        if not isinstance(value, str) or not value.strip() or len(value) > 20000:
            continue
        kind = q.get("input")
        if kind == "choice":
            options = q.get("options", [])
            value = next((o["value"] for o in options if o["label"] == value), value)
            if value not in {o["value"] for o in options}:
                continue
        elif kind == "order":
            options = q.get("options", [])
            remaining = value.split()
            indexes, unused = [], list(options)
            while remaining:
                option = next((o for o in unused if o["label"].split() == remaining[:len(o["label"].split())]), None)
                if not option:
                    break
                indexes.append(option["value"])
                remaining = remaining[len(option["label"].split()):]
                unused.remove(option)
            if remaining or unused:
                continue
            value = json.dumps(indexes)
        elif kind == "match":
            pairs = entry.get("pairs") if isinstance(entry, dict) else None
            if not isinstance(pairs, list):
                continue
            left, right = q.get("left_options", []), q.get("options", [])
            mapping = {}
            for pair in pairs:
                if not isinstance(pair, dict):
                    break
                ls = [o["value"] for o in left if o["label"] == pair.get("left")]
                rs = [o["value"] for o in right if o["label"] == pair.get("right")]
                if len(ls) != 1 or len(rs) != 1 or ls[0] in mapping:
                    break
                mapping[ls[0]] = rs[0]
            if len(mapping) != len(left) or len(set(mapping.values())) != len(right):
                continue
            value = json.dumps(mapping)
        elif len(value) > 2000:
            continue
        # Check structural transport constraints without grading any answer.
        # Source word/pair labels are sufficient for order/match validation.
        row = ({"words": [o["label"] for o in q["options"]]} if kind == "order"
               else {"pairs": [{} for _ in q.get("left_options", [])]})
        try:
            _converted(row, q, value, grammar=True)
        except NativeLessonError:
            continue
        result[q["id"]] = value
    return result


def _legacy_quiz_answers(questions: list[dict], progress: LessonProgress) -> dict[str, str]:
    """Restore prior input as editable draft, without trusting the legacy verdict."""
    import json
    from app.curriculum.grading import normalize_quiz_answer

    data = progress.data if isinstance(progress.data, dict) else {}
    saved = data.get('answers') or data.get('user_answers') or {}
    if not isinstance(saved, (dict, list)):
        return {}
    answers = {}
    for q in questions:
        qid = q['id']
        index = int(qid)
        entry = saved.get(qid) if isinstance(saved, dict) else saved[index] if index < len(saved) else None
        value = (entry.get('text') or entry.get('value')) if isinstance(entry, dict) else entry
        if not isinstance(value, str) or not value.strip() or len(value) > 2000:
            continue
        if q['input'] == 'choice':
            matching = [option['value'] for option in q['options'] if option['label'] == value]
            if len(matching) != 1:
                continue
            value = matching[0]
        if q['input'] == 'order':
            available = list(q['options'])
            order = []
            for token in value.split():
                match = next((option for option in available if normalize_quiz_answer(option['label'])
                              == normalize_quiz_answer(token)), None)
                if match is None:
                    break
                available.remove(match)
                order.append(match['value'])
            if len(order) != len(value.split()):
                continue
            value = json.dumps(order)
        answers[qid] = value
    return answers


@lessons_bp.post("/api/lesson/<int:lesson_id>/practice/round-draft")
@login_required
@limiter.limit("90 per minute", key_func=get_authenticated_user_key)
@course_errors
def practice_round_draft(lesson_id: int) -> Response:
    saved = web_practice_round.save_quiz_draft(lesson_id, request.get_json(silent=True))
    return jsonify(success=True) if saved else jsonify(success=True, ignored=True)


@lessons_bp.post("/api/lesson/<int:lesson_id>/practice/listen")
@login_required
@limiter.limit("90 per minute", key_func=get_authenticated_user_key)
@course_errors
def practice_listen(lesson_id: int) -> Response:
    receipt = web_practice_round.open_quiz_audio(lesson_id, request.get_json(silent=True))
    return jsonify(success=True, receipt=receipt)


@lessons_bp.post("/api/lesson/<int:lesson_id>/practice/round-check")
@login_required
@limiter.limit("90 per minute", key_func=get_authenticated_user_key)
@course_errors
def practice_round_check(lesson_id: int) -> Any:
    from app.utils.db import db

    try:
        return jsonify(web_practice_round.check_round(lesson_id, request.get_json(silent=True)))
    except Exception:
        db.session.rollback()
        raise


@lessons_bp.post("/api/lesson/<int:lesson_id>/practice/translation-help")
@login_required
@limiter.limit("90 per minute", key_func=get_authenticated_user_key)
@course_errors
def practice_translation_help(lesson_id: int) -> Response:
    from app.api.native_lessons import NativeLessonError, _lesson_and_progress
    from app.curriculum.routes.lessons import _legacy_page_lesson
    from app.curriculum.security import legacy_presentation_claims
    from app.curriculum.translation_help import open_legacy_help

    body = request.get_json(silent=True)
    if isinstance(body, dict) and set(body) == {'legacy_token', 'index'}:
        options = {}
        if request.headers.get('X-Lesson-Presentation'):
            issued = legacy_presentation_claims(lesson_id)
            if issued is None:
                raise NativeLessonError('lesson_changed', 409)
            options['locale'] = issued.get('explanation_locale', 'ru')
        lesson, _ = _lesson_and_progress(lesson_id, **options)
        lesson = _legacy_page_lesson(lesson)
        if lesson.type == 'translation':
            return jsonify(success=True, hint=open_legacy_help(lesson, body['index'], body['legacy_token']))
    return jsonify(success=True, hint=web_practice_round.open_translation_help(lesson_id, body))


@lessons_bp.post("/api/lesson/<int:lesson_id>/practice/collocation-v1/open")
@login_required
@limiter.limit("60 per minute", key_func=get_authenticated_user_key)
@course_errors
def collocation_open(lesson_id: int) -> Response:
    from app.curriculum.collocation_round import open_round

    round_view = open_round(lesson_id, request.get_json(silent=True), request.args.get('mode') == 'course')
    return _opened_practice_response(lesson_id, {'success': True, 'round': round_view})


@lessons_bp.post("/api/lesson/<int:lesson_id>/practice/collocation-v1/check")
@login_required
@limiter.limit("90 per minute", key_func=get_authenticated_user_key)
@course_errors
def collocation_check(lesson_id: int) -> Response:
    from app.curriculum.collocation_round import check_round

    return jsonify(success=True, round=check_round(
        lesson_id, request.get_json(silent=True), request.args.get('mode') == 'course',
    ))


@lessons_bp.post("/api/lesson/<int:lesson_id>/practice/check")
@login_required
@limiter.limit("90 per minute", key_func=get_authenticated_user_key)
@course_errors
def practice_check(lesson_id):
    from app.api.native_lessons import checked_course_answer

    lesson, question, _, feedback, _ = checked_course_answer(lesson_id, allow_web_course=True)
    if lesson.type in TRANSLATION_TYPES:
        feedback = project_translation_feedback(lesson, question['id'], feedback)
    return jsonify(success=True, feedback=reading_feedback(lesson, question['id'], feedback))


def _signed_attempt_id(value: object) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value) else None


@lessons_bp.post("/api/lesson/<int:lesson_id>/practice/dispute")
@login_required
@limiter.limit("10 per minute", key_func=get_authenticated_user_key)
@course_errors
def practice_dispute(lesson_id: int) -> Any:
    from app.api.native_lessons import NativeLessonError, checked_course_answer
    from app.curriculum.answer_disputes import DISPUTABLE_LESSON_TYPES, dispute_comment, record_rejected_answer
    from app.utils.db import db

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise NativeLessonError("invalid_input")
    comment = dispute_comment(body)
    body = {key: value for key, value in body.items() if key != "comment"}
    if request.args.get("weighted") == "1":
        lesson, question, answer, sealed, historical, already_accepted = web_practice_round.rejected_round_answer(lesson_id, body)
    else:
        lesson, question, answer, feedback, sealed = checked_course_answer(
            lesson_id, lesson_types=DISPUTABLE_LESSON_TYPES, allow_web_course=True, body=body,
        )
        if feedback["correct"] is not False:
            raise NativeLessonError("answer_not_rejected")
    from app.api.native_content import is_cyrillic_only_answer

    if lesson.type == 'translation_quiz' and is_cyrillic_only_answer(answer):
        raise NativeLessonError('translation_needs_english', 422)
    correction = sealed.get("correction_attempt") if sealed.get("quiz_phase") == "correction" else None
    if request.args.get("weighted") == "1":
        from app.curriculum.answer_disputes import AnswerDispute, DISPUTE_IDENTITY, _attribute_report, _record_case

        case = None
        if historical is not None:
            identity = {field: historical[field] for field in DISPUTE_IDENTITY}
            if already_accepted:
                case = AnswerDispute.query.filter_by(**identity, status='applied').populate_existing().with_for_update().one_or_none()
                if case is not None and (case.review or {}).get('accepts_report') is not True:
                    case = None
            else:
                case = _record_case(db.session, DISPUTE_IDENTITY, historical, lock=True)
            if case is not None:
                _attribute_report(db.session, case, current_user.id, course_nonce=_signed_attempt_id(sealed.get("nonce")),
                                  course_web_answer=answer, comment=comment,
                                  displayed_answer=historical['evidence'].get('displayed_answer'))
        db.session.commit()
        if already_accepted:
            return jsonify(success=True, already_accepted=True,
                           message='Этот ответ уже засчитывается — задание исправлено',
                           dispute_id=case.id if case is not None else None)
        return jsonify(success=True)
    record_rejected_answer(
        db.session, lesson, question, answer, user_id=current_user.id,
        course_nonce=_signed_attempt_id(sealed.get("nonce")), course_correction_id=_signed_attempt_id(correction),
        comment=comment,
    )
    db.session.commit()
    return jsonify(success=True)


@lessons_bp.post("/api/lesson/<int:lesson_id>/practice/submit")
@login_required
@limiter.limit("30 per minute", key_func=get_authenticated_user_key)
@course_errors
def practice_submit(lesson_id):
    from app.api.native_lessons import course_submission

    return course_submission(lesson_id, allow_web_course=True)


@lessons_bp.get('/api/lesson/<int:lesson_id>/practice/final-exam/v1')
@login_required
@course_errors
def web_final_exam(lesson_id: int) -> Response:
    from app.api.native_lessons import course_document
    from app.curriculum.final_exam import web_translation_instructions
    from app.utils.time_utils import get_user_local_date

    # Keep the canonical lesson in the identity map across document projection
    # and display enrichment, including when another session edits the lesson.
    lesson = learner_lesson(Lessons.query.get(lesson_id))
    value = course_document(lesson_id, web_course=request.args.get('mode') == 'course', final_exam_v1=True).get_json()
    web_translation_instructions(lesson, value['lesson']['questions'])
    value['account_id'] = str(current_user.id)
    value['lesson']['study_day'] = get_user_local_date(current_user.id).isoformat()
    if not is_lesson_retry_requested():
        _attach_legacy_exam_answers(value, lesson_id)
    return _opened_practice_response(lesson_id, value)


@lessons_bp.post('/api/lesson/<int:lesson_id>/practice/final-exam/v1/start', defaults={'operation': 'start'})
@lessons_bp.post('/api/lesson/<int:lesson_id>/practice/final-exam/v1/resume', defaults={'operation': 'resume'})
@login_required
@limiter.limit('10 per minute', key_func=get_authenticated_user_key)
@course_errors
def web_final_exam_edition(lesson_id: int, operation: str) -> Response | tuple[Response, int]:
    from app.curriculum.final_exam import edition_document

    return edition_document(lesson_id, request.get_json(silent=True), start=operation == 'start', web=True)


@lessons_bp.post('/api/lesson/<int:lesson_id>/practice/final-exam/v1/submit')
@login_required
@limiter.limit('30 per minute', key_func=get_authenticated_user_key)
@course_errors
def web_final_exam_submit(lesson_id: int) -> Response | tuple[Response, int]:
    from app.api.native_lessons import course_submission

    return course_submission(lesson_id, allow_web_course=True, require_final_exam_v1=True)


@lessons_bp.get('/api/lesson/<int:lesson_id>/practice/final-exam/v1/attempts')
@login_required
@course_errors
def web_final_exam_history(lesson_id: int) -> Response:
    from app.curriculum.final_exam import receipt_history

    return receipt_history(lesson_id)


@lessons_bp.get('/api/lesson/<int:lesson_id>/practice/final-exam/v1/attempts/<receipt_id>')
@login_required
@course_errors
def web_final_exam_receipt(lesson_id: int, receipt_id: str) -> Response:
    from app.curriculum.final_exam import owned_receipt, receipt_payload

    return jsonify(receipt_payload(owned_receipt(lesson_id, receipt_id)))


@lessons_bp.post('/api/lesson/<int:lesson_id>/practice/final-exam/v1/attempts/<receipt_id>/disputes')
@login_required
@limiter.limit('10 per minute', key_func=get_authenticated_user_key)
@course_errors
def web_final_exam_dispute(lesson_id: int, receipt_id: str) -> Response:
    from app.curriculum.final_exam import report_variant

    return jsonify(report_variant(lesson_id, receipt_id, request.get_json(silent=True)))
