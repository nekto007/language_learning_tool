"""Presentation of the authored passage in the web Reading lesson."""
import re
from typing import Any

from app.curriculum.language_support import language_support_mode

_QUOTES = re.compile(r'''«([^«»]+)»|“([^“”]+)”|„([^„“]+)“|"([^"]+)"|‘(.+?)’(?!\w)|(?<!\w)'(.+?)'(?!\w)''', re.DOTALL)
_APOSTROPHES = str.maketrans('’‘ʼ', "'''")
_SENTENCE_END = re.compile(r'[.!?]+["»”’\']?(?=\s|$)')
_ABBREVIATION = re.compile(r'\b(?:[A-Za-z]|Mr|Mrs|Ms|Dr|Prof|St|Jr|Sr|vs|etc)\.$', re.IGNORECASE)


def _normalized(text: str) -> str:
    return ' '.join(text.translate(_APOSTROPHES).casefold().split())


def _literal_match(phrase: str) -> re.Pattern[str]:
    return re.compile(r"(?<!\w)(?<!\w')(?=" + re.escape(phrase) + r"(?!\w|'\w))")


def _whole_sentences(line: str) -> list[str]:
    sentences = []
    start = 0
    for ending in _SENTENCE_END.finditer(line):
        prefix = line[:ending.end()]
        if _ABBREVIATION.search(prefix):
            continue
        sentences.append(_normalized(line[start:ending.start()].strip(' \"«»“”‘’')))
        start = ending.end()
    return sentences


def quoted_passage_line(explanation: str, lines: list[str]) -> str | None:
    """Find one unambiguous authored quote or verbatim full sentence."""
    phrases = {_normalized(next(group for group in match.groups() if group))
               .rstrip('.,!?;:') for match in _QUOTES.finditer(explanation)}
    original_explanation = _normalized(explanation)
    phrases.update(sentence for line in lines for sentence in _whole_sentences(line)
                   if _literal_match(sentence).search(original_explanation))
    normalized = [_normalized(line) for line in lines]
    matches = []
    for quote in phrases:
        if len(re.findall(r"\b\w+(?:'\w+)*\b", quote)) < 3:
            continue
        pattern = _literal_match(quote)
        for line, text in zip(lines, normalized, strict=True):
            matches.extend(line for _ in pattern.finditer(text))
            if len(matches) > 1:
                return None
    return matches[0] if matches else None

def reading_passage(lesson: Any, content: dict | None = None, *, legacy_audio: bool = False) -> dict | None:
    if lesson.type != 'reading':
        return None
    content = lesson.content if content is None else content
    if not isinstance(content, dict):
        return None
    source = content.get('text') or content.get('content')
    if not isinstance(source, dict):
        return None
    authored = source.get('lines') or source.get('paragraphs')
    if not isinstance(authored, list):
        return None

    def field(value: Any) -> str:
        return value.strip() if isinstance(value, str) else ''

    support = language_support_mode(lesson)
    lines = []
    for row in authored:
        if isinstance(row, str):
            row = {'text': row}
        if not isinstance(row, dict) or not (body := field(row.get('text'))):
            continue
        speaker = field(row.get('speaker'))
        if speaker.casefold() in {'narrator', 'рассказчик'}:
            speaker = ''
        lines.append({
            'text': body,
            'speaker': speaker,
            'translation': field(row.get('translation')),
            'audio': field(row.get('audio')) if legacy_audio else '',
            'audio_url': field(row.get('audio_url')),
        })
    if not lines:
        return None

    speakers = {line['speaker'].casefold() for line in lines if line['speaker']}
    return {
        'title': field(source.get('title')),
        'audio_url': field(content.get('audio_url') or content.get('audio')),
        'dialogue': len(speakers) >= 2,
        'lines': lines,
        'has_translation': any(line['translation'] for line in lines),
        'show_translation': support == 'inline',
        'long': sum(len(line['text']) for line in lines) >= 1800,
    }


def reading_feedback(lesson: Any, question_id: str, feedback: dict | None) -> dict | None:
    if lesson.type != 'reading' or not feedback or feedback.get('correct') is not False:
        return feedback
    if not re.fullmatch(r'0|[1-9][0-9]{0,3}', question_id):
        return feedback
    from app.api.native_content import rows_for

    passage = reading_passage(lesson)
    if not passage:
        return feedback
    rows = rows_for(lesson)
    index = int(question_id)
    explanation = rows[index].get('explanation') if index < len(rows) else None
    if not isinstance(explanation, str):
        return feedback
    line = quoted_passage_line(explanation, [row['text'] for row in passage['lines']])
    return {**feedback, 'web_reading_evidence': line} if line else feedback
