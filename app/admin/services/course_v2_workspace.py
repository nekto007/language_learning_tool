"""Read models for the course v2 workspace."""

# ruff: noqa: RUF001
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from functools import cached_property

from sqlalchemy import or_
from sqlalchemy.orm import joinedload, selectinload

from app.admin.audit import AdminAuditLog
from app.admin.services.curriculum_audio import AudioReport, course_audio_file_exists
from app.admin.services.curriculum_audio_matching import URL_FIELDS, AudioPlace, content_nodes
from app.admin.services.curriculum_publication import (
    ModulePublicationCheck, level_sequence_blocker, module_publication_check,
)
from app.curriculum.models import CEFRLevel, Lessons, Module
from app.curriculum.transfer_models import CourseTransferBatch
from app.utils.db import db

LEVEL_CODES = ('A0', 'A1', 'A2', 'B1', 'B2', 'C1')
ROLLOUT_ORDER = ('A0', 'A2', 'B1', 'A1', 'B2', 'C1')
LESSON_TYPES = {
    'audio_fill_blank': 'Аудирование с пропусками', 'card': 'Карточки',
    'collocation_matching': 'Сочетания слов', 'dialogue_completion_quiz': 'Дополнение диалога',
    'dictation': 'Диктант', 'final_test': 'Итоговый тест', 'grammar': 'Грамматика',
    'listening_immersion': 'Аудирование', 'listening_immersion_quiz': 'Задания к аудированию',
    'listening_quiz': 'Аудирование', 'matching': 'Сопоставление', 'ordering_quiz': 'Порядок слов',
    'pronunciation': 'Произношение', 'quiz': 'Тест', 'reading': 'Чтение',
    'sentence_completion': 'Дополнение предложений', 'sentence_correction': 'Исправление предложений',
    'shadow_reading': 'Чтение за диктором', 'text': 'Чтение', 'translation': 'Перевод',
    'translation_quiz': 'Задания на перевод', 'vocabulary': 'Словарь', 'writing_prompt': 'Письмо',
    'multiple_choice': 'Выбор ответа', 'listening_choice': 'Выбор ответа на слух',
    'fill_blank': 'Заполнение пропуска', 'ordering': 'Порядок слов', 'dialogue_completion': 'Дополнение диалога',
}
PLACE_NAMES = {
    'items': 'упражнение', 'exercises': 'упражнение', 'questions': 'вопрос',
    'comprehension_questions': 'вопрос по тексту', 'test_sections': 'раздел теста',
    'sections': 'раздел', 'rules': 'правило', 'examples': 'пример', 'starter': 'разминка',
    'vocabulary': 'словарная карточка', 'cards': 'карточка', 'lines': 'строка', 'paragraphs': 'абзац',
    'grammar': 'грамматика',
}
_PLACE_PART = re.compile(r'([^.\[]+)(?:\[(\d+)\])?')


@dataclass
class ModuleRow:
    module: Module
    check: ModulePublicationCheck
    imported_at: datetime | None

    @cached_property
    def audio_counts(self) -> tuple[int, int]:
        audio = self.check.audio
        if audio.file_mode:
            return len(audio.assets), len(audio.declarations)
        groups = audio_places_by_lesson(self.module.lessons, audio)
        entries = [entry for group in groups for entry in group['entries']]
        return sum(bool(entry['url']) for entry in entries), len(entries)

    @property
    def audio_total(self) -> int:
        return self.audio_counts[1]

    @property
    def audio_ready(self) -> int:
        return self.audio_counts[0]


@dataclass
class LevelRow:
    code: str
    level_id: int | None
    versions: str
    modules: list[ModuleRow]
    batch: CourseTransferBatch | None
    a0_rollback: bool

    @property
    def drafts(self) -> list[ModuleRow]:
        return [row for row in self.modules if not row.module.is_published]

    @property
    def ready_drafts(self) -> int:
        return sum(not row.check.blockers for row in self.drafts)

    @property
    def can_publish(self) -> bool:
        return (bool(self.modules) and len(self.drafts) == len(self.modules)
                and self.ready_drafts == len(self.modules) and not self.sequence_blocker)

    @property
    def sequence_blocker(self) -> str | None:
        return level_sequence_blocker(self.code, [row.module for row in self.modules])


def module_rows(modules: list[Module]) -> list[ModuleRow]:
    dates = dict(db.session.query(AdminAuditLog.target_id, db.func.max(AdminAuditLog.created_at)).filter(
        AdminAuditLog.action == 'curriculum.v2.import', AdminAuditLog.target_type == 'module',
        AdminAuditLog.target_id.in_([module.id for module in modules]),
    ).group_by(AdminAuditLog.target_id))
    return [ModuleRow(module, module_publication_check(module), dates.get(module.id)) for module in modules]


def workspace_levels(level_code: str | None = None) -> list[LevelRow]:
    levels = {code: level_id for code, level_id in db.session.query(CEFRLevel.code, CEFRLevel.id)}
    codes = (level_code,) if level_code else (*LEVEL_CODES, *sorted(set(levels) - set(LEVEL_CODES)))
    level_ids = [levels[code] for code in codes if code in levels]
    published = defaultdict(list)
    for level_id, version in db.session.query(Module.level_id, Module.curriculum_version).filter(
        Module.level_id.in_(level_ids), Module.is_published,
    ).distinct().order_by(Module.curriculum_version):
        published[level_id].append(f'v{version}')
    batches = {}
    a0_rollback = False
    for batch in CourseTransferBatch.query.filter(
        CourseTransferBatch.level_id.in_(level_ids),
        or_(CourseTransferBatch.rolled_back_at.is_(None), CourseTransferBatch.level_code == 'A0'),
    ):
        if batch.rolled_back_at is None:
            batches[batch.level_id] = batch
        else:
            a0_rollback = True
    modules = (Module.query.filter(Module.curriculum_version == 2, Module.level_id.in_(level_ids))
               .options(joinedload(Module.level), selectinload(Module.lessons), selectinload(Module.audio_assets))
               .order_by(Module.number, Module.id).all())
    by_level = defaultdict(list)
    for row in module_rows(modules):
        by_level[row.module.level_id].append(row)
    return [LevelRow(code, level_id, ' / '.join(published[level_id]), by_level[level_id],
                     batches.get(level_id), code == 'A0' and a0_rollback)
            for code in codes if (level_id := levels.get(code)) is not None or code in LEVEL_CODES]


def lesson_type_label(lesson_type: str) -> str:
    return LESSON_TYPES.get(lesson_type, lesson_type.replace('_', ' ').capitalize())


def place_label(place: AudioPlace, lesson: Lessons) -> str:
    path = place.path.removeprefix('content').lstrip('.')
    parts = []
    for name, number in _PLACE_PART.findall(path):
        if name in PLACE_NAMES:
            parts.append(' '.join(part for part in (PLACE_NAMES[name], number) if part))
        elif number:
            parts.append(f'фрагмент {number}')
    if place.field == 'review_audio_url':
        parts.append('запись после ответа')
    return ' · '.join([f'Урок {lesson.number}', lesson_type_label(lesson.type),
                       *(parts or ['общая запись'])])


def displayed_places(lesson: Lessons, report: AudioReport) -> list[AudioPlace]:
    """Include direct audio links, such as dictionary audio outside v2 matching."""
    places = [place for place in report.places if place.lesson_number == lesson.number]
    known = {(place.path, place.field) for place in places}
    positions = dict(content_nodes(lesson.content))
    for path, node in positions.items():
        legacy = node.get('audio')
        clip = node.get('audio_clip_url')
        legacy_audio = (isinstance(legacy, str) and legacy and not node.get('audio_url')
                        and legacy != clip and (clip or (path, 'audio_clip_url') not in known))
        for field in URL_FIELDS:
            authored_letter = (lesson.type == 'pronunciation' and field == 'audio_url'
                               and re.fullmatch(r'content\.items\[\d+\]', path) and node.get('audio_text'))
            authored_card = (lesson.type in ('vocabulary', 'card') and field == 'audio_url' and field in node
                             and re.fullmatch(r'content\.(vocabulary|cards)\[\d+\]', path))
            has_url = node.get(field) or (field == 'audio_url' and legacy_audio)
            if (has_url or authored_letter or authored_card) and (path, field) not in known:
                value = next((node[key] for key in ('audio_text', 'word', 'english', 'transcript', 'text', 'front')
                              if isinstance(node.get(key), str) and node[key]), '')
                places.append(AudioPlace(lesson.number, path, node, field, (value,)))
    order = {path: index for index, path in enumerate(positions)}
    return sorted(places, key=lambda place: order[place.path])


def expected_filename(index: int, slot: dict) -> str:
    return f'{index:02d}_{slot["kind"]}.mp3'


def audio_places_by_lesson(lessons: list[Lessons], report: AudioReport) -> list[dict]:
    missing = {place.key for place in report.missing_places}
    required = {place.key for place in report.required_places}
    checked = {place.key for place in report.places}
    related = {place.key: index for index, places in report.matched.items() for place in places}
    assets = {asset.url: asset for asset in report.assets.values()}
    declared = {place.key: name for name, place in report.declarations.items()}
    owners = {place.key: report.declarations[name] for name, sharing in report.shared_places.items()
              for place in sharing}
    groups = []
    for lesson in lessons:
        entries = []
        for place in displayed_places(lesson, report):
            index = related.get(place.key)
            playable = place.key not in missing if place.key in checked else course_audio_file_exists(place.url)
            asset = assets.get(place.url) if playable else None
            slot = report.slots.get(index)
            name = declared.get(place.key) or next(
                (file for file, sharing in report.shared_places.items() if place in sharing), None)
            entries.append({
                'label': place_label(place, lesson),
                'text': (place.text or (place.key in owners and owners[place.key].text)
                         or (asset and asset.spoken_text) or (slot and slot['text']) or place.preview),
                'url': place.url if playable else None, 'broken': bool(place.url and not playable),
                'file': name or (expected_filename(index, slot) if slot else None),
                'stale': name in report.stale_files,
                'required': place.key in required, 'asset': asset,
                'review': index in report.fuzzy, 'index': index,
            })
        if entries:
            groups.append({'lesson': lesson, 'entries': entries})
    return groups
