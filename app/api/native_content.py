"""Course content projection and grading shared by the native lesson API.

Only presentation is adapted here. Objective answers use the course's existing
pure graders; completed/practice/self-review remain separate from accuracy.
"""

from copy import deepcopy
from functools import partial
import json
import random
import re
import unicodedata
from urllib.parse import urlsplit

from app.curriculum.blank_answers import BLANK_TYPES as FILL_BLANKS, blank_instruction
from app.curriculum.localizations import canonical_lesson, lesson_locale, lesson_text
from app.curriculum.order_punctuation import automatic_order_terminal

QUIZZES = {
    "quiz",
    "ordering_quiz",
    "translation_quiz",
    "listening_quiz",
    "dialogue_completion_quiz",
    "final_test",
}
PASSAGE_READINGS = {"reading", "text", "listening_immersion_quiz"}
READINGS = PASSAGE_READINGS | {"listening_immersion"}
INPUTS = {
    "dictation",
    "audio_fill_blank",
    "translation",
    "sentence_correction",
    "sentence_completion",
}
ACTIVITIES = {"writing_prompt", "pronunciation", "shadow_reading", "idiom"}
EXTENDED = (
    QUIZZES | READINGS | INPUTS | ACTIVITIES | {"grammar", "collocation_matching", "matching"}
)
CHOICE = {"multiple_choice", "dialogue_completion", "listening_choice", "reading_comprehension"}
TEXT = {
    "",
    "fill_blank",
    "fill-blank",
    "fill_in_blank",
    "fill-in-blank",
    "translation",
    "transformation",
    "error_correction",
}
NATIVE_PROJECTION_VERSION = 2


def _error(code="unsupported_lesson", status=422):
    from app.api.native_lessons import NativeLessonError

    raise NativeLessonError(code, status)


def _plain(value):
    from app.api.native_lessons import plain

    return plain(value)


def content_for(lesson):
    value = lesson.content
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            _error()
    if not isinstance(value, dict):
        _error()
    return deepcopy(value)


def is_extended(lesson):
    if getattr(lesson, "_native_challenge", False):
        return True
    if lesson.type not in ("grammar", "quiz"):
        return True
    c = content_for(lesson)
    if c.get("learning_steps"):
        return True
    rows = c.get("exercises" if lesson.type == "grammar" else "questions")
    if rows is not None and not isinstance(rows, list):
        return True
    if rows is None and lesson.type == "quiz":
        return True
    if any(c.get(k) for k in ("audio", "audio_url", "video", "video_url")):
        return True
    simple = TEXT | {"multiple_choice", "true_false", "reorder"}
    return len(rows or []) > 100 or any(
        not isinstance(q, dict)
        or q.get("type", "") not in simple
        or (q.get("type") in FILL_BLANKS and q.get("options")
            and (lesson.type == "grammar" or q.get("type") != "fill_blank"))
        or (q.get("type") == "reorder" and (q.get("words") or q.get("tokens")))
        or any(
            q.get(k)
            for k in (
                "audio",
                "audio_url",
                "audio_clip_url",
                "image",
                "image_url",
                "video",
                "video_url",
            )
        )
        for q in rows or []
    )


def media_url(value, folder="audio"):
    if isinstance(value, dict):
        value = value.get("url") or value.get("src")
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    if value.startswith("[sound:") and value.endswith("]"):
        value = value[7:-1]
    if len(value) > 4096:
        _error()
    if value.startswith("https://"):
        parts = urlsplit(value)
        return value if parts.hostname and not parts.username and not parts.password else None
    if "://" in value or value.startswith("//") or ".." in value.split("/"):
        return None
    if value.startswith("/"):
        return value
    if value.startswith("static/"):
        return "/" + value
    if value.startswith("audio/"):
        return "/static/" + value
    return "/static/" + folder + "/" + value


def _pair(pair):
    from app.curriculum.grading import _pair_left, _pair_right

    if not isinstance(pair, dict):
        _error()
    return str(pair.get("phrase") or _pair_left(pair)), str(_pair_right(pair))


def rows_for(lesson, content=None):
    c = content if content is not None else content_for(lesson)
    if lesson.type == "grammar":
        rows = c.get("exercises") or []
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            _error()
        return [
            {**r, "type": "match" if r.get("type") == "matching" else r.get("type", "")}
            for r in rows
        ]
    if lesson.type == "final_test":
        from app.curriculum.final_exam import source_questions

        return [{**row, '_section_label': section} if section is not None else row
                for row, section in source_questions(lesson, c)]
    if lesson.type in READINGS:
        return c.get("comprehension_questions") or c.get("exercises") or c.get("questions") or []
    if lesson.type in QUIZZES:
        rows = [
            {
                **r,
                "type": "true_false" if r.get("type") == "tf" else r.get("type", "multiple_choice"),
            }
            for r in c.get("questions") or c.get("exercises") or []
        ]
        if lesson.type == 'translation_quiz':
            from app.curriculum.translation_variants import reviewed_teacher_variants

            for row in rows:
                if row['type'] != 'translation' or row.get('target_construction'):
                    continue
                english = next((row[key] for key in ('answer', 'correct_answer', 'correct') if key in row), None)
                russian = row.get('russian') or row.get('question') or row.get('prompt')
                if approved := reviewed_teacher_variants(english, russian):
                    authored = row.get('acceptable_answers')
                    row['acceptable_answers'] = [
                        *(authored if isinstance(authored, list) else []), *approved,
                    ]
        return rows
    if lesson.type == "dictation":
        from app.curriculum.routes.lessons import _dictation_items_from_content

        if c.get("gaps"):
            return [
                {
                    "type": "dictation_gap",
                    "prompt": _plain(g.get("hint")) or lesson_text(lesson, "Пропущенное слово", "Missing word"),
                    "answer": g["display"],
                }
                for g in _dictation_items_from_content(c, 0)
            ]
        return [
            {
                "type": "dictation_full",
                "prompt": lesson_text(lesson, "Запиши услышанный текст", "Write what you hear"),
                "answer": c.get("transcript", ""),
            }
        ]
    if lesson.type == "translation":
        from app.curriculum.routes.lessons import _translation_items_from_content

        return _translation_items_from_content(c)
    if lesson.type == "sentence_correction":
        return c.get("items") or [c]
    if lesson.type in ("collocation_matching", "matching"):
        row = {"type": "matching", "pairs": c.get("pairs") or []}
        if c.get('_selection_keys'):
            row.update(_content_key=c['_content_key'], _selection_keys=c['_selection_keys'])
        return [row]
    return c.get("items") or []


def _dialogue_text(value):
    """Only authored speaker/text fields are visible, never arbitrary metadata."""
    if not isinstance(value, list):
        return _plain(value)
    if len(value) > 100:
        _error()
    lines = []
    for line in value:
        if isinstance(line, str):
            text = _plain(line)
        elif isinstance(line, dict):
            text = _plain(line.get("text"))
            # Some authored blanks include surrounding words. Keep that useful
            # partial sentence, but never print a filled answer flagged blank.
            if line.get("blank") is True and not re.search(r"_{2,}", text):
                text = "___"
            speaker = _plain(line.get("speaker"))
            if speaker and text:
                text = f"{speaker}: {text}"
        else:
            _error()
        if text:
            lines.append(text)
    return _plain("\n".join(lines))


def _prompt(row, lesson=None):
    # In listening_choice, text/sentence/dialogue are listening material. The
    # authored question remains visible; transcripts/audio_text never become a
    # fallback question simply because another display field is empty. Reading
    # questions retain their explicitly authored text.
    if row.get("type") == "listening_choice" and row.get("prompt_role") == "audio":
        return _plain(row.get("question_ru")) or lesson_text(lesson, "Что вы услышали?", "What did you hear?")
    keys = ("question", "prompt") if row.get("type") == "listening_choice" else (
        "question", "prompt", "text", "sentence", "incorrect_sentence",
        "dialogue", "russian", "statement",
    )
    values = (_dialogue_text(row.get(key)) if key == "dialogue" else _plain(row.get(key)) for key in keys)
    return "\n".join(dict.fromkeys(filter(None, values)))


def _listening_spoken_prompt(row: dict, prompt: str) -> bool:
    """Identify authored audio text that was entered as a question."""
    from app.utils.normalization import normalize_quiz_answer

    if row.get('prompt_role') == 'audio':
        return True
    transcript = normalize_quiz_answer(row.get('transcript') or row.get('audio_text'))
    shown = normalize_quiz_answer(prompt)
    if transcript and shown == transcript:
        return True
    if (transcript and transcript == normalize_quiz_answer(row.get('correct'))
            and transcript not in {'true', 'false'} and '?' not in prompt and '__' not in prompt
            and re.search(r'[a-z]', prompt, re.I) and not re.search(r'[а-яё]', prompt, re.I)
            and f' {transcript} ' in f' {shown} '):
        return True
    return bool(not transcript and 'перевод' in str(row.get('instruction') or '').casefold()
                and re.search(r'[a-z]', prompt, re.I) and not re.search(r'[а-яё]', prompt, re.I))


def _safe_listening_prompt(lesson, row, source_row):
    if 'перевод' in _plain(source_row.get('instruction')).casefold():
        return lesson_text(lesson, 'Прослушайте и выберите перевод.', 'Listen and choose the meaning.')
    if source_row.get('prompt_role') == 'audio':
        return _prompt(row, lesson)
    return lesson_text(lesson, 'Прослушайте и выберите правильный вариант.', 'Listen and choose the correct option.')


def _sentence_prompt(row, fallback_prompt=""):
    prefix = _prompt(row) or _plain(row.get("text_with_gap"))
    suffix = _plain(row.get("prompt_after"))
    if not prefix and not suffix and not _visible_context(row):
        if not fallback_prompt:
            _error()
        prefix = fallback_prompt
    if not re.search(r"_{2,}", prefix):
        prefix = (prefix + " ___").strip()
    sentence = " ".join(filter(None, (prefix, suffix)))
    # Empty-prefix transformations often continue with a comma; keep normal
    # sentence punctuation instead of an artificial space before it.
    return _plain(re.sub(r"\s+([,.;:!?])", r"\1", sentence))


def _visible_context(row):
    value = _plain(row.get("context"))
    return "" if value.casefold() == "vocab use" else value


def _question_hints(lesson, row, index, instruction):
    values = [instruction]
    hint = _plain(row.get("hint"))
    if hint:
        values.append(lesson_text(lesson, "Подсказка: ", "Hint: ") + hint)
    if lesson.type == "translation" and content_for(lesson).get("mode") not in ("open", "rubric"):
        bank = row.get("hint_words") or []
        if not isinstance(bank, list) or len(bank) > 100 or any(not isinstance(word, str) for word in bank):
            _error()
        words = [_plain(word) for word in bank]
        if any(not word for word in words):
            _error()
        if words:
            # Keep multiword chunks and duplicate tokens intact. Do not derive
            # a bank from the private English reference or accepted answers.
            random.Random(f"native:hints:{lesson.id}:{index}").shuffle(words)
            values.append(lesson_text(lesson, "Слова для перевода: ", "Word bank: ") + " · ".join(words))
    return _plain("\n".join(filter(None, values)))


def _question(lesson, row, index, *, fallback_prompt="", source_row=None):
    from app.curriculum.language_support import language_support_mode, question_translation

    if not isinstance(row, dict):
        _error()
    text = partial(lesson_text, lesson)
    kind = row.get("type", "multiple_choice" if lesson.type in QUIZZES else "")
    if lesson.type == "sentence_completion":
        prompt = _sentence_prompt(row, fallback_prompt)
    else:
        prompt = _prompt(row, lesson)
        if lesson.type in ("translation", "sentence_correction", "audio_fill_blank"):
            prompt = prompt or _plain(row.get("text_with_gap"))
    question = {
        "id": str(index),
        "prompt": prompt or fallback_prompt,
        "instruction": _plain(blank_instruction(row, locale=lesson_locale(lesson))
                              if lesson.type in QUIZZES | READINGS | {"grammar"}
                              else row.get("instruction")),
        "options": [],
        "input": "text",
        "translation": (
            _plain(question_translation(row))
            if lesson.type != "final_test" and language_support_mode(lesson) in ("inline", "toggle")
            else None
        ),
        "audio_url": media_url(
            row.get("audio_clip_url") or row.get("audio_url") or row.get("audio")
        ),
        "image_url": media_url(row.get("image_url") or row.get("image"), "images"),
        "video_url": media_url(row.get("video_url") or row.get("video"), "video"),
        "section": row.get("_section_label"),
    }
    if lesson.type == 'listening_quiz' and kind == 'listening_choice':
        source_row = row if source_row is None else source_row
        spoken = _listening_spoken_prompt(source_row, _prompt(source_row))
        if spoken:
            question['prompt'] = _safe_listening_prompt(lesson, row, source_row)
        if spoken or question['translation'] == question['prompt']:
            question['translation'] = None
    if kind in CHOICE or (kind in FILL_BLANKS and row.get("options")):
        choices = row.get("options")
        if (
            not isinstance(choices, list)
            or not 2 <= len(choices) <= 30
            or not all(isinstance(x, str) and _plain(x) for x in choices)
        ):
            _error()
        question["input"] = "choice"
        question["options"] = [{"value": str(i), "label": _plain(v)} for i, v in enumerate(choices)]
    elif kind in ("true_false", "tf"):
        question["input"] = "choice"
        question["options"] = [
            {"value": "true", "label": text("Верно / True", "True")},
            {"value": "false", "label": text("Неверно / False", "False")},
        ]
    elif kind in ("matching", "match"):
        pairs = row.get("pairs") or []
        if not pairs or len(pairs) > 50:
            _error()
        values = [_pair(p) for p in pairs]
        if any(not a or not b for a, b in values):
            _error()
        question["input"] = "match"
        question["left_options"] = [
            {"value": str(i), "label": _plain(a)} for i, (a, _) in enumerate(values)
        ]
        question["options"] = [
            {"value": str(i), "label": _plain(b)} for i, (_, b) in enumerate(values)
        ]
        question["prompt"] = question["prompt"] or text("Подбери соответствия", "Match the pairs")
    elif kind in ("ordering", "reorder", "sentence_builder"):
        words = row.get("words") or row.get("tokens")
        if (
            not isinstance(words, list)
            or not 1 <= len(words) <= 80
            or not all(isinstance(w, str) and _plain(w) for w in words)
        ):
            _error()
        question["input"] = "order"
        question["options"] = [{"value": str(i), "label": _plain(w)} for i, w in enumerate(words)]
        terminal = automatic_order_terminal(row)
        if terminal is not None:
            position, mark = terminal
            question["order_terminal"] = {"value": str(position), "label": mark}
            question["options"].pop(position)
        question["prompt"] = question["prompt"] or text("Собери предложение", "Put the sentence together")
    elif kind in TEXT or kind in ("dictation_gap", "dictation_full"):
        if kind == "dictation_full":
            question["input"] = "long_text"
    else:
        _error()
    if lesson.type == "translation" and content_for(lesson).get("mode") in ("open", "rubric"):
        question["input"] = "translation_review"
    if lesson.type == "audio_fill_blank" and row.get("options"):
        question["input"] = "choice"
        question["options"] = [
            {"value": str(i), "label": _plain(v)} for i, v in enumerate(row["options"])
        ]
    if lesson.type == "dictation" and content_for(lesson).get("gap_text"):
        question["context"] = re.sub(
            r"\{(\d+)\}", lambda m: f" [{int(m.group(1))+1}] ____ ", content_for(lesson)["gap_text"]
        )
        question["prompt"] = text("Пропуск", "Blank") + f" {index + 1}" + (
            text(" · подсказка: ", " · hint: ") + question["prompt"] if question["prompt"] else ""
        )
    if lesson.type == 'translation_quiz':
        target = _plain(row.get('target_construction'))
        question['translation_mode'] = 'targeted' if target else 'free'
        if target:
            question['target_construction'] = target
    context = _visible_context(row)
    if context and "context" not in question:
        question["context"] = context
    if not question["prompt"]:
        _error()
    if not question["instruction"]:
        question["instruction"] = {
            'dialogue_completion_quiz': ('Дополните диалог подходящей репликой.', 'Choose a reply to complete the dialogue.'),
            'ordering_quiz': ('Расположите слова в правильном порядке.', 'Put the words in the correct order.'),
            'translation_quiz': ('Переведите на английский.', 'Translate into English.'),
            'audio_fill_blank': (('Прослушай фразу и выбери слово для пропуска.', 'Listen and choose the missing word.')
                                 if question['input'] == 'choice' else
                                 ('Прослушай фразу и впиши пропущенное слово.', 'Listen and enter the missing word.')),
            'dictation': (('Прослушай запись и запиши весь текст.', 'Listen and write everything you hear.')
                          if question['input'] == 'long_text' else
                          ('Прослушай запись и заполни этот пропуск.', 'Listen and fill in this blank.')),
            'sentence_completion': ('Дополни фразу: впиши пропущенное слово или часть предложения.',
                                    'Complete the sentence with the missing word or phrase.'),
            'sentence_correction': ('Найди ошибку и перепиши предложение правильно.',
                                    'Find the mistake and rewrite the sentence.'),
            'translation': ('Переведи фразу на английский язык.', 'Translate the phrase into English.'),
            'collocation_matching': ('Подбери перевод к каждой фразе. Каждый вариант используй один раз.',
                                     'Match each phrase with its meaning. Use each option once.'),
        }.get(lesson.type) or {
            "match": ("Подбери пары", "Match the pairs"),
            "order": ("Расположи слова по порядку", "Put the words in order"),
            "choice": ("Выбери ответ", "Choose an answer"),
        }.get(question["input"], ("Введи ответ", "Enter your answer"))
        question["instruction"] = text(*question["instruction"])
    if lesson.type != "final_test":
        question["instruction"] = _question_hints(lesson, row, index, question["instruction"])
    # Final module tests deliberately offer no theory during the attempt.
    if lesson.type != "final_test" and language_support_mode(lesson) in ("inline", "toggle"):
        from app.grammar_lab.guided_learning import question_help

        help_blocks = question_help(content_for(lesson), row, index, len(rows_for(lesson)))
        if help_blocks:
            question["theory_help"] = help_blocks
    random.Random(f"native:{lesson.id}:{index}").shuffle(question["options"])
    return question


def reading_text_blocks(lesson, text):
    from app.curriculum.language_support import language_support_mode

    default_title = lesson_text(lesson, "Чтение", "Reading")
    if isinstance(text, str):
        body = _plain(text)
        return [{"title": default_title, "body": body}] if body else []
    if not isinstance(text, dict):
        return []
    lines = text.get("lines") or text.get("paragraphs")
    if not isinstance(lines, list):
        return []
    title = _plain(text.get("title")) or default_title
    mode = language_support_mode(lesson)
    blocks = []
    for line in lines:
        body = _plain(line.get("text") if isinstance(line, dict) else line)
        if not body:
            continue
        block = {"title": title, "body": body}
        if isinstance(line, dict) and (source := media_url(line.get("audio_url") or line.get("audio"))):
            block["audio_url"] = source
        if mode != "off" and isinstance(line, dict) and (translation := _plain(line.get("translation"))):
            if mode == "inline":
                block["body"] += "\n" + translation
            else:
                block["translation"] = translation
        blocks.append(block)
    return blocks


def theory_for(lesson):
    from app.api.native_lessons import _theory

    c = content_for(lesson)
    text_label = partial(lesson_text, lesson)
    if lesson.type in ("final_test", "audio_fill_blank", "listening_quiz"):
        return []
    if lesson.type == "dictation" and not c.get("gap_text"):
        return []
    if lesson.type == "listening_immersion" and rows_for(lesson, c):
        return []
    blocks = _theory(c)
    text = c.get("text") or c.get("content")
    if isinstance(text, dict):
        blocks.extend(reading_text_blocks(lesson, text))
    elif lesson.type in PASSAGE_READINGS:
        blocks.extend(block for block in reading_text_blocks(lesson, text)
                      if all(other["body"] != block["body"] for other in blocks))
    if lesson.type == "listening_immersion" and not rows_for(lesson, c) and isinstance(text, str):
        reference = _plain(text)
        if reference:
            title = text_label("Текст записи", "Transcript")
            if any(block.get("body") == reference for block in blocks):
                blocks = [{**block, "title": title} if block.get("body") == reference else block
                          for block in blocks]
            else:
                blocks.append({"title": title, "body": reference})
    if lesson.type == "writing_prompt":
        for key, russian, english in [
            ("template", "Шаблон", "Template"),
            ("hint_words", "Полезные слова", "Useful words"),
            ("target_phrases", "Полезные конструкции", "Useful phrases"),
        ]:
            value = c.get(key)
            if isinstance(value, list):
                value = " · ".join(map(_plain, value))
            if _plain(value):
                blocks.append({"title": text_label(russian, english), "body": _plain(value)})
    if lesson.type == "shadow_reading" and _plain(c.get("transcript")):
        blocks.append({"title": text_label("Повторяй за записью", "Speak along with the recording"),
                       "body": _plain(c["transcript"])})
    if lesson.type == "idiom":
        blocks += [
            {
                "title": _plain(i.get("phrase")),
                "body": "\n".join(
                    filter(None, [_plain(i.get("meaning")), _plain(i.get("example"))])
                ),
            }
            for i in c.get("items") or []
        ]
    if lesson.type == "dictation" and c.get("gap_text"):
        blocks = [
            {
                "title": text_label("Текст с пропусками", "Text with blanks"),
                "body": re.sub(
                    r"\{(\d+)\}", lambda m: f" [{int(m.group(1))+1}] ____ ", c["gap_text"]
                ),
            }
        ]
    return blocks


PRONUNCIATION_FLOW = "exercises_v1"
_STARTER_PRONUNCIATION = "curriculum:v2:A0:01:pronunciation"


def starter_pronunciation(lesson) -> bool:
    module = lesson.module
    return (lesson.type == "pronunciation" and module.curriculum_version == 2
            and module.level.code == "A0" and module.number == 1
            and content_for(lesson).get("external_key") == _STARTER_PRONUNCIATION)


def pronunciation_exercise_rows(lesson) -> list[dict]:
    from app.curriculum.answer_keys import keyed_content

    if not starter_pronunciation(lesson):
        _error()
    rows = keyed_content(lesson, content_for(lesson)).get("exercises")
    if (not isinstance(rows, list) or not rows
            or not all(isinstance(row, dict) and row.get("type") in {"multiple_choice", "matching"} for row in rows)):
        _error()
    return rows


def pronunciation_exercise_feedback(lesson, question: dict, answer: str) -> dict:
    from app.grammar_lab.guided_learning import check_answer

    index = int(question["id"]) - len(content_for(lesson).get("items") or [])
    rows = pronunciation_exercise_rows(lesson)
    if not 0 <= index < len(rows):
        _error("invalid_input", 400)
    return check_answer(rows[index], question, answer, grammar=False, locale=lesson_locale(lesson))


def project(lesson, *, pronunciation_exercises: bool = False):
    if lesson.type not in EXTENDED:
        _error()
    c = content_for(lesson)
    text = partial(lesson_text, lesson)
    if lesson.type == "writing_prompt":
        from app.curriculum.language_support import language_support_mode, question_translation
        from app.curriculum.routes.lessons import _writing_words_required
        from app.curriculum.writing_policy import WritingPolicy

        policy = WritingPolicy.from_content(c, words_required=_writing_words_required(lesson), locale=lesson_locale(lesson))
        # Name each required construction by its authored label. The accepted
        # phrase variants are the grader's answer key and stay on the server.
        requirement = "; ".join(_plain(group["label"]) for group in policy.constructions)
        q = {
            "id": "0",
            "prompt": _plain(c.get("prompt")) or lesson.title,
            "instruction": text("Напиши свой текст", "Write your own text") + (
                text(". Используй: ", ". Use: ") + requirement + "." if requirement else ""
            ),
            "input": "essay",
            "options": [],
            "checklist": list(map(_plain, policy.checklist)),
            "min_words": policy.min_words,
            "min_sentences": policy.min_sentences,
            "min_checklist": 0,
            "translation": (
                _plain(question_translation(c))
                if language_support_mode(lesson) in ("inline", "toggle")
                else None
            ),
        }
        questions = [q]
    elif lesson.type == "pronunciation":
        questions = [
            {
                "id": str(i),
                "prompt": _plain(row.get("word")),
                "instruction": _plain(row.get("pronunciation_hint")) or text("Произнеси слово вслух", "Say the word aloud"),
                "input": "speech",
                "options": [],
                "translation": None,
                "audio_url": media_url(row.get("audio_url") or row.get("audio")),
            }
            for i, row in enumerate(c.get("items") or [])
        ]
        if pronunciation_exercises:
            objective = []
            offset = len(questions)
            for i, row in enumerate(pronunciation_exercise_rows(lesson), start=offset):
                public_row = {key: row[key] for key in ("type", "question", "prompt", "options", "pairs") if key in row}
                projected = _question(lesson, public_row, i)
                objective.append({key: projected[key] for key in ("id", "prompt", "instruction", "input",
                                   "options", "left_options", "translation") if key in projected})
            questions.extend(objective)
    elif lesson.type in ("shadow_reading", "idiom") or (
        lesson.type in READINGS and not rows_for(lesson, c)
    ):
        questions = [
            {
                "id": "0",
                "prompt": (
                    text("Я прослушал запись и повторил вслух", "I listened to the recording and repeated it aloud")
                    if lesson.type == "shadow_reading"
                    else (
                        text("Я изучил все выражения", "I studied all the expressions") if lesson.type == "idiom"
                        else text("Я закончил занятие", "I finished the activity")
                    )
                ),
                "instruction": text("Подтверди выполненную практику", "Confirm that you completed the practice"),
                "input": "confirm",
                "options": [],
                "translation": None,
            }
        ]
    else:
        rows = rows_for(lesson, c)
        if lesson.type == 'grammar' and not rows and theory_for(lesson):
            return []
        if not isinstance(rows, list) or not rows:
            _error()
        source = canonical_lesson(lesson)
        source_rows = rows_for(source) if lesson.type == "listening_quiz" and source is not lesson else rows
        questions = [_question(lesson, row, i, source_row=source_row)
                     for i, (row, source_row) in enumerate(zip(rows, source_rows, strict=True))]
        if lesson.type == "listening_quiz" and (source := media_url(c.get("audio_url") or c.get("audio"))):
            for question in questions:
                question["audio_url"] = question.get("audio_url") or source
    if not questions or len(questions) > 500 or any(not q["prompt"] for q in questions):
        _error()
    return questions


def extras(lesson):
    from app.curriculum.journey_pack import lesson_guidance as presentation_guidance

    c = content_for(lesson)
    text = partial(lesson_text, lesson)
    guidance = presentation_guidance(lesson)
    assessment = "graded"
    if lesson.type in READINGS:
        assessment = "graded" if rows_for(lesson, c) else "self_assessed"
    if lesson.type in ACTIVITIES:
        assessment = {"writing_prompt": "writing", "pronunciation": "pronunciation"}.get(
            lesson.type, "self_assessed"
        )
    if lesson.type == "translation" and c.get("mode") in ("open", "rubric"):
        assessment = "self_review"
    theory = theory_for(lesson)
    if lesson.type == "pronunciation":
        theory.extend(
            {"title": text("Послушайте запись", "Listen to the recording"), "body": _plain(row.get("question") or row.get("prompt")),
             "audio_url": source}
            for row in c.get("exercises") or [] if isinstance(row, dict)
            and (source := media_url(row.get("audio_url") or row.get("audio")))
        )
    return {
        **({'learning_goal': guidance['learning_goal']} if guidance.get('learning_goal') else {}),
        "assessment": assessment,
        "audio_url": media_url(c.get("audio_url") or c.get("audio")) if lesson.type != "grammar" else None,
        "video_url": media_url(c.get("video_url") or c.get("video"), "video"),
        "theory": theory,
        "instruction": _plain(guidance.get('instruction') or c.get("instruction") or (
            c.get("description") if lesson.type != "final_test" else "")) or (
            text("Сначала послушай запись. Затем повторяй текст вслух вместе с записью, "
                 "при необходимости на скорости 0,75×. После этого прочитай текст самостоятельно "
                 "и подтверди выполненную практику. Это самостоятельная тренировка без автоматической оценки речи.",
                 "Listen first. Then read aloud with the recording, using 0.75× speed if needed. "
                 "Finally, read the text on your own and confirm you finished. This practice has no automatic speech assessment.")
            if lesson.type == "shadow_reading" else ""
        ),
    }


def _json_answer(value):
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        _error("invalid_input", 400)


def _converted(row, q, value, grammar=False):
    from app.curriculum.grading import choice_keys

    form = q.get("input")
    if form == "choice":
        if value not in {o["value"] for o in q["options"]}:
            _error("invalid_input", 400)
        if row.get("type") in ("true_false", "tf"):
            return value
        if keys := choice_keys(row):
            return {"option_key": keys[int(value)]}
        if row.get("type") in FILL_BLANKS and grammar:
            return row["options"][int(value)]
        return value
    if form == "order":
        indexes = _json_answer(value)
        words = row.get("words") or row.get("tokens") or []
        if not isinstance(indexes, list) or not all(type(index) is str for index in indexes):
            _error("invalid_input", 400)
        terminal = q.get("order_terminal")
        all_ids = set(map(str, range(len(words))))
        if (terminal and len(indexes) == len(words) - 1
                and set(indexes) == all_ids - {terminal["value"]}):
            indexes.append(terminal["value"])
        if len(indexes) != len(words) or set(indexes) != all_ids:
            _error("invalid_input", 400)
        if grammar and row.get("type") == "sentence_builder":
            expected = row.get("correct_order") or []
            return (
                [int(i) for i in indexes]
                if expected and isinstance(expected[0], int)
                else [words[int(i)] for i in indexes]
            )
        return " ".join(words[int(i)] for i in indexes)
    if form == "match":
        indexes = _json_answer(value)
        pairs = row.get("pairs") or []
        if (
            not isinstance(indexes, dict)
            or set(indexes) != set(map(str, range(len(pairs))))
            or any(
                type(v) is not str or v not in set(map(str, range(len(pairs))))
                for v in indexes.values()
            )
            or len(set(indexes.values())) != len(pairs)
        ):
            _error("invalid_input", 400)
        if grammar:
            return indexes
        return {_pair(pairs[int(i)])[0]: _pair(pairs[int(j)])[1] for i, j in indexes.items()}
    return value


def display_answer(question, value):
    """Use learner-visible labels in feedback, never transport indexes/JSON."""
    options = {option["value"]: option["label"] for option in question.get("options", [])}
    if question.get("input") == "choice":
        return options.get(value, _plain(value))
    if question.get("input") == "match":
        left = {option["value"]: option["label"] for option in question.get("left_options", [])}
        indexes = _json_answer(value)
        return "\n".join(f"{left[i]} → {options[indexes[i]]}" for i in left if i in indexes)
    if question.get("input") == "order":
        terminal = question.get("order_terminal")
        if terminal:
            options[terminal["value"]] = terminal["label"]
        return " ".join(options[index] for index in _json_answer(value))
    # This is learner input in a JSON document, displayed as native Text.
    # Treating it as authored HTML drops e.g. the brackets in "<hello>" and
    # breaks the client's confirmation that feedback belongs to its answer.
    return str(value)


def matching_answer(row):
    return "\n".join(f"{_plain(a)} → {_plain(b)}" for a, b in map(_pair, row.get("pairs") or []))


def _order_feedback(question: dict, value: str, feedback: dict) -> dict:
    terminal = question.get("order_terminal")
    if terminal is None:
        return feedback
    mark = terminal["label"]
    indexes = _json_answer(value)
    echo = feedback["answer"]
    # Older clients correlate feedback with the join of visible labels.
    # Keep that echo and return a punctuated presentation separately.
    if terminal["value"] not in indexes:
        feedback["answer_display"] = echo + mark
    elif indexes[-1] == terminal["value"]:
        feedback["answer_display"] = echo[:-len(mark)].rstrip() + mark
    expected = feedback["expected"].rstrip()
    if expected:
        feedback["expected"] = expected.removesuffix(mark).rstrip() + mark
    return feedback


def is_cyrillic_only_answer(answer: str) -> bool:
    letters = [char for char in answer if char.isalpha()]
    return bool(letters) and all(unicodedata.name(char, '').startswith('CYRILLIC ') for char in letters)


def check_course_answer(lesson, question, answer, *, include_pair_results: bool = False,
                        include_sentence_match: bool = False) -> dict:
    """Use the submit grader for feedback without writing learner state."""
    from app.curriculum.constants import is_objective_practice
    from app.api.native_lessons import NativeLessonError

    if not is_objective_practice(lesson):
        raise NativeLessonError("not_found", 404)
    limit = 50000 if question.get("input") == "long_text" else 20000
    if (not isinstance(answer, str) or not answer.strip() or len(answer) > limit
            or (question.get("input") == "choice"
                and answer not in {o['value'] for o in question.get('options', [])})):
        raise NativeLessonError("invalid_input")
    from app.curriculum.answer_keys import keyed_content

    rows = rows_for(lesson, keyed_content(lesson, content_for(lesson)))
    try:
        row = rows[int(question['id'])]
    except (ValueError, IndexError, KeyError):
        raise NativeLessonError("invalid_input") from None
    if lesson.type == 'grammar' or lesson.type in QUIZZES:
        from app.grammar_lab.guided_learning import check_answer
        result = _order_feedback(question, answer, check_answer(
            row, question, answer, grammar=lesson.type == 'grammar', locale=lesson_locale(lesson),
        ))
        if lesson.type == 'translation_quiz' and not result['correct'] and is_cyrillic_only_answer(answer):
            result['translation_needs_english'] = True
        if lesson.type == 'listening_quiz':
            transcript = _plain(row.get('transcript') or row.get('audio_text'))
            authored_prompt = _plain(row.get('question') or row.get('prompt'))
            source = canonical_lesson(lesson)
            source_row = rows_for(source)[int(question['id'])] if source is not lesson else row
            if _listening_spoken_prompt(source_row, _plain(source_row.get('question') or source_row.get('prompt'))):
                transcript = authored_prompt or transcript
            if transcript.rstrip('.').casefold() not in {'', 'true', 'false'}:
                result['transcript'] = transcript
            translation = _plain(row.get('audio_translation') or row.get('translation'))
            if translation:
                result['transcript_translation'] = translation
        if lesson.type in {'listening_quiz', 'dialogue_completion_quiz', 'ordering_quiz', 'translation_quiz'}:
            prefix = lesson_text(lesson, 'Сравни свой ответ с правильным вариантом: ', 'Compare your answer with the correct one: ')
            if result['explanation'] == prefix + result['expected']:
                result['explanation'] = ''
        if lesson.type == 'ordering_quiz' and (translation := _plain(row.get('translation'))):
            result['answer_translation'] = translation
        if row.get('type') == 'dialogue_completion' and (source := media_url(row.get('review_audio_url'))):
            result['review_audio_url'] = source
        return result
    scored, feedback, _, _ = grade(lesson, [question], {question['id']: answer}, 50,
                                  selected_rows=[row], include_sentence_match=include_sentence_match)
    result = feedback[0]
    if include_pair_results and lesson.type == 'collocation_matching':
        result['pair_results'] = [pair['correct'] for pair in scored['pair_results']]
    if not result['correct'] and not result.get('explanation'):
        result['explanation'] = "\n".join(b['body'] for b in question.get('theory_help', []))
        if not result['explanation']:
            result['explanation'] = lesson_text(lesson, 'Сравни свой ответ с образцом: ', 'Compare your answer with the example: ') + result.get('expected', '')
    return result


def grade(lesson, questions, answers, passing, *, selected_rows=None, include_sentence_match: bool = False):
    """Return (grade fields, per-question feedback, assessment, completion)."""
    from app.curriculum import grading as graders
    from app.curriculum.answer_keys import keyed_content, structured_answer_keys

    c = content_for(lesson)
    text_label = partial(lesson_text, lesson)
    t = lesson.type
    assessment = extras(lesson)["assessment"]
    rows = rows_for(lesson, keyed_content(lesson, c)) if selected_rows is None else selected_rows
    feedback = []
    telemetry = {}

    def fb(q, correct, answer, expected="", explanation=""):
        return {
            "id": q["id"],
            "prompt": q["prompt"],
            "correct": bool(correct),
            "answer": str(answer),
            "expected": _plain(expected),
            "explanation": _plain(explanation),
        }

    if t in QUIZZES or t == "grammar" or (t in READINGS and rows):
        converted = {
            str(index): _converted(row, q, answers[q["id"]], t == "grammar")
            for index, (row, q) in enumerate(zip(rows, questions, strict=True))
        }
        result = (
            graders.process_grammar_submission
            if t == "grammar"
            else graders.process_quiz_submission
        )(rows, converted)
        if t == "grammar" and c.get("learning_steps"):
            from app.grammar_lab.guided_learning import grade_guided_answers

            result = grade_guided_answers(rows, converted)
        for index, (row, q) in enumerate(zip(rows, questions, strict=True)):
            checked = result["feedback"].get(str(index), {})
            expected = (
                checked.get("correct_matches")
                or checked.get("correct_answer")
                or checked.get("correct_pairs")
                or ""
            )
            if isinstance(expected, dict):
                expected = "\n".join(f"{a} → {b}" for a, b in expected.items())
            elif isinstance(expected, list):
                if q.get("input") == "order":
                    labels = {option["value"]: option["label"] for option in q["options"]}
                    if terminal := q.get("order_terminal"):
                        labels[terminal["value"]] = terminal["label"]
                    expected = " ".join(labels.get(str(value), str(value)) for value in expected)
                else:
                    expected = " / ".join(map(str, expected))
            if q.get("input") == "match":
                expected = matching_answer(row)
            given = display_answer(q, answers[q["id"]])
            if q.get("input") == "choice" and row.get("options"):
                if (
                    t == "grammar"
                    and str(expected).isdigit()
                    and expected not in row["options"]
                    and int(str(expected)) < len(row["options"])
                ):
                    expected = row["options"][int(str(expected))]
            verdict = _order_feedback(q, answers[q["id"]], {**fb(
                    q,
                    checked.get("status") == "correct" or checked.get("is_correct") is True,
                    given,
                    expected,
                    checked.get("explanation") or row.get("explanation"),
                ), **graders.gap_feedback(checked)})
            if row.get('type') == 'dialogue_completion' and (source := media_url(row.get('review_audio_url'))):
                verdict['review_audio_url'] = source
            feedback.append(verdict)
    elif t in (
        "dictation",
        "audio_fill_blank",
        "translation",
        "sentence_correction",
        "sentence_completion",
    ):
        values = [answers[q["id"]] for q in questions]
        if t == "audio_fill_blank":
            for index, (row, q, value) in enumerate(zip(rows, questions, values, strict=True)):
                if q.get("input") == "choice":
                    selected = _converted(row, q, value)
                    values[index] = row["options"][int(selected)] if isinstance(selected, str) else selected
            result = graders.grade_audio_fill_blank(values, rows, passing_score=passing)
        elif t == "translation":
            tokens = []
            texts = []
            for v in values:
                parsed = _json_answer(v) if assessment == "self_review" else {"text": v}
                if not isinstance(parsed, dict) or not isinstance(parsed.get("text"), str):
                    _error("invalid_input", 400)
                texts.append(parsed["text"])
                tokens.append(parsed.get("review_token"))
            if assessment == "self_review":
                from app.curriculum.translation_review import review_submission

                result = review_submission(lesson, _user_id(), rows, texts, tokens)
                if not result.get("success"):
                    _error("review_required", 409)
            else:
                result = graders.grade_translation_multi(texts, rows, passing_score=passing)
            telemetry["writing_text"] = "\n".join(texts)
        elif t == "sentence_correction":
            result = graders.grade_sentence_correction_multi(values, rows, passing_score=passing)
            telemetry["writing_text"] = "\n".join(values)
        elif t == "sentence_completion":
            result = graders.grade_sentence_completion(values, rows, passing_score=passing,
                                                       include_match=include_sentence_match)
        else:
            reference = (
                " ".join(row["answer"] for row in rows)
                if c.get("gaps")
                else c.get("transcript", "")
            )
            result = (
                graders.grade_dictation_gaps(values, rows, passing_score=passing)
                if c.get("gaps") else
                graders.grade_dictation(" ".join(values), reference, passing_score=passing)
            )
            telemetry["listening"] = True
            result["correct_items"] = result["correct_words"]
            result["total_items"] = result["total_words"]
        items = result.get("item_results") or []
        for index, q in enumerate(questions):
            checked = items[index] if index < len(items) else {}
            if t == "dictation":
                if c.get("gaps"):
                    single = graders.grade_dictation(
                        values[index], rows[index]["answer"], passing_score=passing
                    )
                    checked = {
                        "correct": single["total_words"] > 0 and single["correct_words"] == single["total_words"],
                        "answer": rows[index]["answer"],
                        "user_answer": values[index],
                    }
                else:
                    checked = {
                        "correct": result["total_words"] > 0 and result["correct_words"] == result["total_words"],
                        "answer": reference,
                        "user_answer": values[index],
                    }
            verdict = fb(
                q,
                checked.get("correct") is True or checked.get("status") == "matched",
                checked.get("user_answer") or checked.get("answer") or values[index],
                checked.get("answer") or checked.get("reference_answer") or "",
                rows[index].get("explanation", ""),
            )
            verdict.update(graders.gap_feedback(checked))
            if "accepted_form" in checked:
                verdict.update(accepted_form=_plain(checked["accepted_form"]), accepted_typo=checked["accepted_typo"])
            feedback.append(verdict)
        if t == "audio_fill_blank":
            telemetry["listening"] = True
    elif t in ("matching", "collocation_matching"):
        row = rows[0]
        q = questions[0]
        matches = _converted(row, q, answers["0"])
        if t == "collocation_matching":
            submitted = [{"phrase": a, "translation": b} for a, b in matches.items()]
            result = graders.grade_collocation_matching(
                submitted, c.get("pairs") or [], passing_score=passing
            )
            correct = result["correct_items"]
            total = result["total_items"]
        else:
            result = graders.process_matching_submission(c.get("pairs") or [], matches)
            correct = result["correct_answers"]
            total = result["total_questions"]
        feedback = [
            fb(
                q,
                total > 0 and correct == total,
                display_answer(q, answers[q['id']]),
                matching_answer(row),
                text_label("Подбор пар проверен сервером.", "Your matches were checked."),
            )
        ]
        result["correct_items"] = correct
        result["total_items"] = total
    elif t == "writing_prompt":
        value = _json_answer(answers["0"])
        if not isinstance(value, dict) or not isinstance(value.get("text"), str):
            _error("invalid_input", 400)
        checked = value.get("checked", [] if questions[0].get("min_checklist") == 0 else None)
        if not isinstance(checked, list):
            _error("invalid_input", 400)
        from app.curriculum.routes.lessons import _writing_words_required
        from app.curriculum.writing_policy import MAX_WRITING_LENGTH, WritingPolicy

        if len(value["text"]) > MAX_WRITING_LENGTH:
            # Refused rather than graded as a cut-off copy, as on the web.
            from app.api.native_lessons import NativeLessonError

            message = text_label("Текст слишком длинный: не больше %(limit)s символов.",
                                 "The text is too long: at most %(limit)s characters.")
            raise NativeLessonError("text_too_long", 400, max_length=MAX_WRITING_LENGTH,
                                    message=message % {"limit": MAX_WRITING_LENGTH})
        policy = WritingPolicy.from_content(c, words_required=_writing_words_required(lesson), locale=lesson_locale(lesson))
        writing = policy.evaluate(value["text"], checked)
        completed = writing["completed"]
        text = writing["response_text"]
        telemetry["writing_text"] = text
        telemetry["writing_checklist"] = writing
        explanation = text_label(f"Слов: {writing['word_count']}. Предложений: {writing['sentence_count']}.",
                                 f"Words: {writing['word_count']}. Sentences: {writing['sentence_count']}.")
        if writing["template_unfinished"]:
            explanation += text_label(" Заполните все поля шаблона.", " Fill in every blank in the template.")
        if writing["missing_constructions"]:
            explanation += text_label(" Добавьте конструкции: ", " Add these phrases: ") + ", ".join(writing["missing_constructions"]) + "."
        result = {
            "score": None,
            "passed": completed,
            "correct_items": int(completed),
            "total_items": 1,
            **writing,
        }
        feedback = [
            fb(
                questions[0],
                completed,
                text,
                "",
                explanation,
            )
        ]
    elif t == "pronunciation":
        attempts = []
        for q in questions:
            if q["input"] != "speech":
                feedback.append(pronunciation_exercise_feedback(lesson, q, answers[q["id"]]))
                continue
            value = _json_answer(answers[q["id"]])
            if (
                not isinstance(value, dict)
                or type(value.get("self_assessed", False)) is not bool
                or not isinstance(value.get("recognized", ""), str)
            ):
                _error("invalid_input", 400)
            recognized = value.get("recognized", "").strip()[:500]
            self_assessed = value.get("self_assessed", False)
            if not recognized and not self_assessed:
                _error("answers_required", 400)
            checked = (
                graders.grade_pronunciation_match(recognized, q["prompt"])
                if recognized and not self_assessed
                else {"matched": False}
            )
            attempts.append(
                {
                    "word": q["prompt"],
                    "recognized": recognized if not self_assessed else "",
                    "matched": checked["matched"],
                }
            )
            feedback.append(
                fb(
                    q,
                    checked["matched"],
                    recognized or text_label("Самопроверка", "Self-check"),
                    q["prompt"],
                    (
                        text_label("Сравнивается распознанный текст, а не качество акцента.",
                                   "The check compares recognized words with the prompt.")
                        if not self_assessed
                        else text_label("Ты выполнил практику с самостоятельной проверкой.", "You completed the self-check.")
                    ),
                )
            )
        telemetry["pronunciation"] = attempts
        result = {
            "score": None,
            "passed": True,
            "correct_items": sum(a["matched"] for a in attempts),
            "total_items": len(attempts),
        }
    elif assessment == "self_assessed":
        if any(answers[q["id"]] != "confirmed" for q in questions):
            _error("answers_required", 400)
        result = {
            "score": None,
            "passed": True,
            "correct_items": len(questions),
            "total_items": len(questions),
        }
        feedback = [
            fb(
                q,
                True,
                text_label("Практика выполнена", "Practice completed"),
                "",
                text_label("Завершение подтверждено тобой; это не экзаменационная оценка.",
                           "You confirmed completion of this ungraded practice."),
            )
            for q in questions
        ]
    else:
        _error()
    if t in ("listening_quiz", "listening_immersion", "listening_immersion_quiz"):
        telemetry["listening"] = True
    result["passed"] = result.get("passed", (result.get("score") or 0) >= passing)
    completed = True if assessment == "practice" else result["passed"]
    result["_telemetry"] = telemetry
    selection_keys = structured_answer_keys(rows, questions, answers) if rows else {}
    if selection_keys:
        result = graders.GradingResult(result, {**getattr(result, 'answer_keys', {}), **selection_keys})
    return result, feedback, assessment, completed


def _user_id():
    from flask_login import current_user

    return current_user.id


def persist(lesson, progress, grade, feedback, assessment, completed, sealed, passing,
            answers=None, questions=None, *, xp_score: float | None = None, commit: bool = True,
            include_xp: bool = False, review_rows=None, retry_started_at=None):
    """Commit progress, attempt, diagnostics and repeat receipt atomically."""
    from datetime import datetime, UTC
    from flask_login import current_user
    from app.utils.db import db
    from app.curriculum.models import LessonProgress, LessonAttempt, save_writing_attempt
    from app.curriculum.services.progress_service import _invalidate_user_progress_cache
    from app.daily_plan.linear.xp import (
        maybe_award_curriculum_xp,
        maybe_award_listening_xp,
        maybe_award_writing_xp,
    )
    from app.curriculum.listening_service import log_listening_attempt, log_pronunciation_attempt
    from app.curriculum.grading import check_final_test_attempts_exhausted
    from app.curriculum.progress_drafts import legacy_final_input_archive
    from app.curriculum.answer_disputes import DISPUTABLE_LESSON_TYPES
    from app.curriculum.routes.lessons import (
        _count_writing_attempts_today,
        _count_pronunciation_attempts_today,
        WRITING_DAILY_LIMIT,
        PRONUNCIATION_DAILY_LIMIT,
    )

    if lesson.type == "final_test":
        retry_started_at = retry_started_at or datetime.fromisoformat(sealed["started_at"])
    if lesson.type == "final_test" and check_final_test_attempts_exhausted(
        current_user.id, lesson.id, db_session=db, started_at=retry_started_at
    ):
        _error("rate_limit_exceeded", 429)
    telemetry = grade.pop("_telemetry", {})
    if (
        telemetry.get("writing_text")
        and _count_writing_attempts_today(current_user.id) >= WRITING_DAILY_LIMIT
    ):
        _error("rate_limit_exceeded", 429)
    if (
        telemetry.get("pronunciation")
        and _count_pronunciation_attempts_today(current_user.id) + len(telemetry["pronunciation"])
        > PRONUNCIATION_DAILY_LIMIT
    ):
        _error("rate_limit_exceeded", 429)
    if lesson.type == "writing_prompt" and not completed:
        return {
            "success": True, "lesson_id": lesson.id, "score": None, "passed": False,
            "completed": False, "assessment": assessment, "correct_count": 0,
            "total_count": len(feedback), "feedback": feedback,
        }
    now = datetime.now(UTC)
    score = grade.get("score")
    from app.api.quiz_corrections import FLOW, eligible, first_round_state, pending_state

    previous_correction = pending_state(progress)
    if (sealed.get('quiz_flow') == FLOW and eligible(lesson)
            and getattr(progress, 'status', None) != 'completed'
            and (previous_correction is None or previous_correction.get('revision') != sealed['revision'])):
        from app.daily_plan.linear.errors import archive_superseded_quiz_errors

        # Enrollment replaces legacy live diagnostics; a changed revision also
        # replaces the previous deferred round. Keep both as unresolved history.
        archive_superseded_quiz_errors(current_user.id, lesson.id, db)
    correction = first_round_state(lesson, progress, grade, feedback, answers or {}, sealed)
    if correction:
        grade["quiz_correction"] = correction
        completed = False
    was_completed = getattr(progress, "status", None) == "completed"
    if progress is None:
        progress = LessonProgress(
            user_id=current_user.id,
            lesson_id=lesson.id,
            status="in_progress",
            started_at=datetime.fromisoformat(sealed["started_at"]),
        )
        db.session.add(progress)
    if score is not None:
        progress.record_score(float(score))
    if completed:
        progress.status = "completed"
        if not progress.completed_at:
            progress.completed_at = now
    elif progress.status != "completed":
        progress.status = "in_progress"
    progress.last_activity = now
    response = {
        "success": True,
        "lesson_id": lesson.id,
        "score": score,
        "passed": bool(grade["passed"]),
        "completed": bool(completed),
        "assessment": assessment,
        "correct_count": sum(f["correct"] for f in feedback),
        "total_count": len(feedback),
        "feedback": feedback,
    }
    if weighted := grade.get("web_weighted"):
        response["web_weighted"] = weighted
    if correction:
        response["correction_pending"] = True
    if grade.get("total_items") is not None and lesson.type in (
        "dictation",
        "matching",
        "collocation_matching",
    ):
        response.update(
            units_correct=grade.get("correct_items", 0),
            units_total=grade["total_items"],
            unit_label=(lesson_text(lesson, "Слов", "Words") if lesson.type == "dictation"
                        else lesson_text(lesson, "Пар", "Pairs")),
        )
    legacy_archive = legacy_final_input_archive(progress) if lesson.type == 'final_test' else None
    weighted_translation_dispute = bool(weighted and lesson.type == 'translation'
                                        and sealed.get('translation_dispute') is True)
    progress.data = {
        **grade,
        "_native_submission": {"nonce": sealed["nonce"], "response": response},
    }
    if legacy_archive:
        progress.data['_native_legacy_draft'] = legacy_archive
    if telemetry.get("writing_checklist"):
        progress.data.update(telemetry["writing_checklist"])
    db.session.flush()
    if score is not None:
        attempt = LessonAttempt.create_attempt(current_user.id, lesson.id, progress.id)
        attempt.explanation_locale = sealed.get("explanation_locale", "ru")
        attempt.answer_keys = getattr(grade, "answer_keys", None) or None
        attempt.started_at = datetime.fromisoformat(sealed["started_at"])
        attempt.completed_at = now
        attempt.score = score
        attempt.passed = bool(grade["passed"])
        attempt.correct_answers = grade.get("correct_answers", grade.get("correct_items", 0))
        attempt.total_questions = grade.get(
            "total_questions", grade.get("total_items", len(feedback))
        )
        if (lesson.type in DISPUTABLE_LESSON_TYPES or weighted_translation_dispute or sealed.get('final_exam_v1')) and questions is not None:
            attempt.submission_nonce = sealed["nonce"]
            from app.curriculum.dispute_credit import submitted_mistakes

            attempt.mistakes = submitted_mistakes(questions, feedback, answers)
        else:
            attempt.mistakes = [
                {"question": f["prompt"], "answer": f["answer"]} for f in feedback if not f["correct"]
            ]
        if lesson.type == 'final_test':
            from app.curriculum.final_exam_retry import consume_retry

            consume_retry(db.session, current_user.id, lesson.id, attempt, started_at=retry_started_at)
    if telemetry.get("writing_text"):
        writing_attempt = save_writing_attempt(
            current_user.id,
            lesson.id,
            telemetry["writing_text"],
            telemetry.get("writing_checklist", {}).get("checklist_completed", bool(completed)),
            db,
            prompt_snapshot=sealed.get('writing_prompt_snapshot') if lesson.type == 'writing_prompt' else None,
        )
        if writing_attempt is not None and lesson.type == 'writing_prompt' and writing_attempt.prompt_snapshot:
            response = {**response, 'writing_attempt_id': writing_attempt.id}
            progress.data = {**progress.data, '_native_submission': {'nonce': sealed['nonce'], 'response': response}}
    if telemetry.get("listening"):
        # Legacy self-assessed listening logs completion, not an exam score.
        log_listening_attempt(
            current_user.id, lesson.id, score if score is not None else 100.0, 0, db
        )
    for attempt in telemetry.get("pronunciation") or []:
        log_pronunciation_attempt(
            current_user.id, attempt["word"], attempt["recognized"], attempt["matched"], db
        )
    if score is not None and lesson.type in QUIZZES | READINGS | INPUTS | {"grammar", "matching", "collocation_matching"}:
        from app.daily_plan.linear.errors import log_course_review

        log_course_review(
            lesson, current_user.id, rows_for(lesson) if review_rows is None else review_rows,
            feedback, db, questions=questions, correction=grade.get("quiz_correction"),
        )
    award = listening_award = None
    if completed:
        trace_translation_reward = lesson.type == 'translation_quiz' or weighted_translation_dispute
        trace_reward = lesson.type in DISPUTABLE_LESSON_TYPES or (weighted and trace_translation_reward) or sealed.get('final_exam_v1')
        reward_details = {'submission_nonce': sealed['nonce']} if trace_reward else {}
        award = maybe_award_curriculum_xp(
            current_user.id, lesson, db_session=db, score=score if xp_score is None else xp_score,
            **reward_details,
        )
        if telemetry.get("listening"):
            listening_award = maybe_award_listening_xp(
                current_user.id,
                lesson.id,
                score=score if score is not None else 100.0,
                db_session=db,
            )
        if telemetry.get("writing_text"):
            maybe_award_writing_xp(current_user.id, lesson.id, db_session=db)
    if include_xp:
        response = {**response, "xp_awarded": award.xp_awarded if award is not None else 0}
        if lesson.type in ('listening_quiz', 'dictation') or (lesson.type == 'audio_fill_blank' and weighted):
            response['xp_breakdown'] = {
                'course': award.xp_awarded if award else 0,
                'listening': listening_award.xp_awarded if listening_award else 0,
            }
        progress.data = {**progress.data, "_native_submission": {"nonce": sealed["nonce"], "response": response}}
    db.session.flush()
    deferred_web = weighted and not was_completed and response["correct_count"] < response["total_count"]
    if completed and not sealed.get('web_course') and not deferred_web:
        from app.daily_plan.challenge import maybe_auto_complete_challenge

        challenge_score = xp_score if weighted else score
        challenge_passed = (challenge_score or 0) >= passing if weighted else bool(grade["passed"])
        maybe_auto_complete_challenge(
            current_user.id,
            lesson.id,
            challenge_passed,
            challenge_score,
            max(0, int((now - datetime.fromisoformat(sealed["started_at"])).total_seconds())),
            db,
        )
    if commit:
        db.session.commit()
        _invalidate_user_progress_cache(current_user.id)
    return response
