"""Plan and apply a course bundle through the existing admin import services.

Stages run in a fixed order, each on the state the previous ones left:

1. dictionary fixes (``WordManagementService``);
2. modules: in-place update of published modules, import of drafts;
3. audio of the modules (``stage_audio_batch``);
4. lesson translations, base locales before regional ones (one translation batch);
5. course word translations, base locales before regional ones.

Preview and apply run the same code in one database transaction. The preview
rolls it back and never writes audio files; the apply commits it. Audio files
are written into new names inside the transaction and removed again if the
commit fails, so a failure leaves neither rows nor files and the bundle can be
applied again. Every stage skips what is already in place, so applying the same
bundle twice reports everything as unchanged.
"""
# ruff: noqa: RUF001 -- messages are shown to the owner in Russian.
from __future__ import annotations

import csv
import io
import json
from collections import Counter
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import func
from werkzeug.datastructures import FileStorage

from app.admin.audit import log_admin_action
from app.admin.services.course_bundle import LEVELS, Bundle
from app.admin.services.curriculum_audio import (
    _SLOT_FILENAME, _audio_path, _signature, _sources, course_audio_report, stage_audio_batch,
)
from app.admin.services.curriculum_audio_files import file_signature
from app.admin.services.curriculum_audio_matching import audio_slots
from app.admin.services.curriculum_translation_archive import read_translation_module
from app.admin.services.curriculum_translation_batch import apply_translation_batch, plan_translation_batch
from app.admin.services.curriculum_v2_import import (
    PublishedModuleError, draft_key, import_v2_draft, lock_curriculum_level,
)
from app.admin.services.curriculum_v2_update import plan_fingerprint, stage_published_update
from app.admin.services.word_management_service import WordManagementService
from app.admin.services.word_translation_csv import COLUMNS, apply_csv, preview_csv
from app.curriculum.models import CEFRLevel, ExplanationLocale, Lessons, Module
from app.curriculum.mp3_duration import mp3_duration_ms
from app.curriculum.services.curriculum_cache_service import CurriculumCacheService
from app.utils.audio import get_clean_audio_filename
from app.utils.db import db
from app.utils.file_security import check_audio_mime_type
from app.words.course_vocabulary import course_modules, course_words
from app.words.models import CollectionWordLink, CollectionWords
from app.words.translations import word_locale_chain

STAGES = (
    ('dictionary', 'Словарь'),
    ('modules', 'Модули'),
    ('audio', 'Аудио'),
    ('translations', 'Переводы уроков'),
    ('words', 'Переводы слов'),
)
STATUS_NAMES = {'new': 'новое', 'changed': 'изменится', 'unchanged': 'без изменений', 'error': 'ошибка'}


class BundleApplyError(RuntimeError):
    """A stage failed while applying. The transaction must be rolled back."""


@dataclass
class StageItem:
    label: str
    level: str | None
    locale: str | None
    status: str
    counts: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    # What exactly would be applied; part of the confirmation fingerprint.
    signature: object = None


@dataclass
class StageReport:
    key: str
    title: str
    items: list[StageItem] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def totals(self) -> dict[str, int]:
        return dict(Counter(item.status for item in self.items))

    @property
    def groups(self) -> list[tuple[str, list[StageItem]]]:
        """Items grouped by level, then locale, for the preview table."""
        grouped: dict[str, list[StageItem]] = {}
        for item in self.items:
            grouped.setdefault(item.level or '—', []).append(item)
        order = {level: index for index, level in enumerate(LEVELS)}
        return sorted(grouped.items(), key=lambda pair: order.get(pair[0], len(order)))


@dataclass
class BundleReport:
    stages: list[StageReport]

    @property
    def errors(self) -> list[str]:
        return [f'{stage.title}: {error}' for stage in self.stages for error in stage.errors]

    @property
    def has_changes(self) -> bool:
        return any(item.status in ('new', 'changed') for stage in self.stages for item in stage.items)

    @property
    def fingerprint(self) -> str:
        payload = [[stage.key, [[item.label, item.level, item.locale, item.status, item.signature]
                                for item in stage.items], stage.errors] for stage in self.stages]
        return sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def _status(counts: Counter) -> str:
    if counts.get('error'):
        return 'error'
    if counts.get('new') and not counts.get('changed') and not counts.get('unchanged'):
        return 'new'
    return 'changed' if counts.get('new') or counts.get('changed') else 'unchanged'


class BundleRun:
    def __init__(self, bundle: Bundle, *, admin_id: int, apply: bool, stack: ExitStack) -> None:
        self.bundle = bundle
        self.admin_id = admin_id
        self.apply = apply
        self.stack = stack
        self.stages = {key: StageReport(key, title) for key, title in STAGES}
        # Published modules touched by the bundle -> audio blockers before it.
        self.audio_before: dict[int, tuple[Module, set[str]]] = {}
        # Files the audio stage uploads, by module id.
        self.audio_uploads: dict[int, set[str]] = {}
        # english (casefold) -> example the dictionary stage leaves on the word.
        self.dictionary_examples: dict[str, tuple[str, str]] = {}
        self.course_changed = False

    def run(self) -> BundleReport:
        self._check_levels()
        self._dictionary()
        db.session.flush()
        self._modules()
        db.session.flush()
        self._audio()
        db.session.flush()
        self._audio_blockers()
        self._translations()
        db.session.flush()
        self._words()
        db.session.flush()
        if self.apply and self.course_changed:
            CurriculumCacheService.stage_course_revision()
        return BundleReport(list(self.stages.values()))

    def _fail(self, stage: str, message: str) -> None:
        self.stages[stage].errors.append(message)
        if self.apply:
            raise BundleApplyError(f'{self.stages[stage].title}: {message}')

    def _check_levels(self) -> None:
        levels = set(self.bundle.levels)
        for name, data in self.bundle.modules.items():
            try:
                level = draft_key(json.loads(data.decode('utf-8-sig')))[0]
            except (ValueError, UnicodeError):
                continue  # Reported by the module stage.
            if level not in levels:
                self._fail('modules', f'{name}: уровень {level} не указан в manifest.json.')
        for code in self.bundle.audio:
            if code[:2] not in levels:
                self._fail('audio', f'{code}: уровень не указан в manifest.json.')
        for item in self.bundle.words:
            if item.level not in levels:
                self._fail('words', f'{item.locale}/{item.level}.csv: уровень не указан в manifest.json.')

    # --- 1. Dictionary ---------------------------------------------------------

    @staticmethod
    def _dictionary_values(row: dict) -> tuple:
        """Everything ``import_translations`` writes for a row; the audio name follows the word itself."""
        values = (row['russian_translate'], row['english_sentence'], row['russian_sentence'], row['level'])
        if not row.get('has_enrichment'):
            return values
        return (*values, (row.get('topic') or '').strip(), row.get('ipa_transcription'), row.get('synonyms'),
                row.get('antonyms'), row.get('frequency_band'), row.get('etymology'))

    @staticmethod
    def _differs(word: CollectionWords, row: dict) -> bool:
        if (word.russian_word != row['russian_translate'] or (word.level or '') != row['level']
                or (word.sentences or '') != f"{row['english_sentence']}<br>{row['russian_sentence']}"
                or word.listening != get_clean_audio_filename(row['english_word'])):
            return True
        if not row.get('has_enrichment'):
            return False
        topic = (row.get('topic') or '').strip()
        return bool(
            (row.get('ipa_transcription') and word.ipa_transcription != row['ipa_transcription'])
            or (row.get('synonyms') is not None and word.synonyms != row['synonyms'])
            or (row.get('antonyms') is not None and word.antonyms != row['antonyms'])
            or (row.get('frequency_band') is not None and word.frequency_band != row['frequency_band'])
            or (row.get('etymology') and word.etymology != row['etymology'])
            or (topic and not any(item.name == topic for item in getattr(word, 'topics', [])))
        )

    def _dictionary(self) -> None:
        stage = 'dictionary'
        seen: dict[str, tuple[str, tuple]] = {}
        parsed = []
        for item in self.bundle.dictionary:
            try:
                text = item.data.decode('utf-8-sig')
            except UnicodeDecodeError:
                self._fail(stage, f'{item.name}: файл должен быть в UTF-8.')
                continue
            existing, missing, errors = WordManagementService.parse_import_file(text)
            for error in errors:
                self._fail(stage, f'{item.name}, строка {error["line_num"]}: {error["error"]}.')
            if missing and not item.add_new:
                for row in missing:
                    self._fail(stage, f'{item.name}, строка {row["line_num"]}: слова «{row["english_word"]}» нет '
                                      'в словаре. Новые слова кладите в файл с add_new: true в manifest.json.')
                missing = []
            repeated = set()
            for row in (*existing, *missing):
                key = row['english_word'].casefold()
                values = self._dictionary_values(row)
                if key in seen:
                    repeated.add(row['line_num'])
                    if seen[key][1] != values:
                        self._fail(stage, f'«{row["english_word"]}» есть в {seen[key][0]} и {item.name} с разными '
                                          'данными (перевод, пример, уровень, тема, транскрипция, синонимы, '
                                          'антонимы, частотность или этимология). Оставьте одну версию.')
                    continue
                seen[key] = (item.name, values)
                self.dictionary_examples[key] = (row['english_sentence'], item.name)
            # An identical repeat from an earlier file is already applied by it.
            parsed.append((item, [row for row in existing if row['line_num'] not in repeated],
                           [row for row in missing if row['line_num'] not in repeated]))

        for item, existing, missing in parsed:
            words = {word.english_word: word for word in CollectionWords.query.filter(
                CollectionWords.english_word.in_([row['english_word'] for row in existing])).all()} if existing else {}
            changed = [row for row in existing if row['english_word'] in words
                       and self._differs(words[row['english_word']], row)]
            unchanged = len(existing) - len(changed)
            counts = Counter(changed=len(changed), new=len(missing), unchanged=unchanged)
            notes = [f'добавится: {", ".join(row["english_word"] for row in missing)}'] if missing else []
            notes += [f'изменится «{row["english_word"]}»: {words[row["english_word"]].russian_word} → '
                      f'{row["russian_translate"]}' for row in changed
                      if words[row['english_word']].russian_word != row['russian_translate']]
            self.stages[stage].items.append(StageItem(
                item.name, item.level, None, _status(counts), dict(counts), notes,
                # The values before the change too: apply must find the dictionary as previewed.
                [[row['english_word'], *self._dictionary_values(row), *_word_state(words.get(row['english_word']))]
                 for row in (*changed, *missing)],
            ))
            if changed or missing:
                try:
                    WordManagementService.import_translations(
                        changed, missing, [str(row['line_num']) for row in missing], topic_resolutions=None)
                except ValueError as error:
                    # The service has rolled the session back: nothing after this can be planned.
                    raise BundleApplyError(f'Словарь: {item.name}: не удалось сохранить ({error}).') from error
                if self.apply:
                    log_admin_action(self.admin_id, 'word.import_translations', 'word', required=True)

    # --- 2. Modules ------------------------------------------------------------

    def _module_row(self, level_code: str, number: int, *, lock: bool) -> Module | None:
        level = CEFRLevel.query.filter_by(code=level_code).one_or_none()
        if level is None:
            return None
        if lock:
            lock_curriculum_level(level.id)
        query = Module.query.filter_by(level_id=level.id, number=number, curriculum_version=2).populate_existing()
        return (query.with_for_update() if lock else query).one_or_none()

    def _remember_audio(self, module: Module) -> None:
        if module.is_published and module.id not in self.audio_before:
            self.audio_before[module.id] = (module, _blocker_keys(course_audio_report(module, project=True)))

    def _modules(self) -> None:
        stage = 'modules'
        documents = []
        for name, raw in self.bundle.modules.items():
            try:
                data = json.loads(raw.decode('utf-8-sig'))
                documents.append((draft_key(data), name, data))
            except (ValueError, UnicodeError) as error:
                self._fail(stage, f'{name}: {error}')
        keys = [key for key, _, _ in documents]
        for key in {key for key in keys if keys.count(key) > 1}:
            self._fail(stage, f'Модуль {key[0]}.{key[1]:02d} есть в комплекте дважды.')
        for (level_code, number), name, data in sorted(documents, key=lambda row: row[0]):
            code = f'{level_code}.{number:02d}'
            module = self._module_row(level_code, number, lock=self.apply)
            # The state being replaced: apply must find the module as previewed.
            before = _module_state(module) if module is not None else None
            if module is not None and module.is_published:
                self._remember_audio(module)
                try:
                    plan = stage_published_update(data, lock=self.apply)
                except ValueError as error:
                    self.stages[stage].items.append(StageItem(code, level_code, None, 'error'))
                    self._fail(stage, str(error))
                    continue
                notes = []
                if plan.field_count:
                    notes.append(f'полей: {plan.field_count}, новая ревизия у уроков: {len(plan.revised_lessons)}')
                    if plan.outdated_by_locale:
                        notes.append('переводы станут устаревшими, если комплект их не обновит: ' + ', '.join(
                            f'{locale} {count}' for locale, count in plan.outdated_by_locale.items()))
                    if plan.all_audio_texts:
                        notes.append(f'изменился озвучиваемый текст в {len(plan.all_audio_texts)} местах')
                    self.course_changed = True
                    if self.apply:
                        log_admin_action(self.admin_id, 'curriculum.v2.update_published', 'module', plan.module_id,
                                         required=True)
                self.stages[stage].items.append(StageItem(
                    code, level_code, None, 'changed' if plan.field_count else 'unchanged',
                    {'fields': plan.field_count}, notes,
                    [plan_fingerprint([plan]), _digest(before)] if plan.field_count else None))
                db.session.flush()
                continue
            # A draft is unchanged only if importing it again would write nothing: run the
            # import itself in a savepoint and compare everything it writes.
            savepoint = db.session.begin_nested()
            try:
                result = import_v2_draft(data, admin_id=self.admin_id)
                db.session.flush()
            except PublishedModuleError as error:
                savepoint.rollback()
                self._fail(stage, str(error))
                continue
            except ValueError as error:
                savepoint.rollback()
                self.stages[stage].items.append(StageItem(code, level_code, None, 'error'))
                self._fail(stage, f'{name}: {error}')
                continue
            if before is not None and _module_state(result['module']) == before:
                savepoint.rollback()
                self.stages[stage].items.append(StageItem(code, level_code, None, 'unchanged', notes=['черновик']))
                continue
            savepoint.commit()
            self.course_changed = True
            if self.apply:
                log_admin_action(self.admin_id, 'curriculum.v2.import', 'module', result['module'].id, required=True)
            self.stages[stage].items.append(StageItem(
                code, level_code, None, 'new' if result['created'] else 'changed',
                {'lessons_new': result['lessons_created'], 'lessons_updated': result['lessons_updated']},
                ['черновик', *result['warnings']],
                [_digest(data), _digest(before)],
            ))

    # --- 3. Audio --------------------------------------------------------------

    def _audio(self) -> None:
        stage = 'audio'
        if not self.bundle.audio:
            return
        meta = self.bundle.audio_meta
        sources = None
        try:
            declared = _sources(meta.get('source', ''), meta.get('license', ''), meta.get('source_url', ''))
        except ValueError:
            declared = None  # Reported below if a recording has to be uploaded.
        for code, entries in sorted(self.bundle.audio.items()):
            level_code, number = code[:2], int(code[3:])
            module = self._module_row(level_code, number, lock=self.apply)
            if module is None:
                self.stages[stage].items.append(StageItem(code, level_code, None, 'error'))
                self._fail(stage, f'{code}: модуль v2 не найден. Добавьте его JSON в комплект.')
                continue
            self._remember_audio(module)
            report = course_audio_report(module)
            file_mode = report.file_mode
            assets = ({asset.file_name: asset for asset in module.audio_assets} if file_mode
                      else {asset.slot: asset for asset in module.audio_assets})
            slots = audio_slots(module.raw_content)
            counts: Counter = Counter()
            changed: list = []
            signature = []
            for entry in sorted(entries, key=lambda item: item.name):
                if file_mode:
                    place = report.declarations.get(entry.name)
                    if place is None:
                        counts['error'] += 1
                        self._fail(stage, f'{code}: файл {entry.name} не объявлен в модуле.')
                        continue
                    key, expected = entry.name, file_signature(entry.name, place)
                else:
                    match = _SLOT_FILENAME.fullmatch(entry.name)
                    slot = slots.get(int(match[1])) if match else None
                    if slot is None or slot.get('kind') != match[2].lower():
                        counts['error'] += 1
                        self._fail(stage, f'{code}: файл {entry.name} не входит в список записей модуля.')
                        continue
                    key, expected = int(match[1]), _signature(slot)
                asset = assets.get(key)
                # Upload writes the provenance too and, for slots, clears a TTS transcript.
                if (asset is not None and asset.slot_signature == expected and _same_file(asset.url, entry)
                        and declared is not None
                        and (asset.source, asset.license, asset.source_url) == declared
                        and (file_mode or asset.spoken_text is None)):
                    counts['unchanged'] += 1
                    continue
                problem = _mp3_problem(entry)
                if problem:
                    counts['error'] += 1
                    self._fail(stage, f'{code}/{entry.name}: {problem}')
                    continue
                counts['new' if asset is None else 'changed'] += 1
                changed.append(entry)
                # The recording it replaces too: if someone uploads another one after the
                # preview, apply must stop instead of overwriting it.
                signature.append([entry.name, entry.sha256, *_asset_state(asset)])
            if changed and sources is None:
                try:
                    sources = _sources(meta.get('source', ''), meta.get('license', ''), meta.get('source_url', ''))
                except ValueError as error:
                    self._fail(stage, f'manifest.json, audio: {error}')
                    sources = ('', '', None)
            notes = [f'загрузится: {", ".join(entry.name for entry in changed)}'] if changed else []
            self.stages[stage].items.append(StageItem(code, level_code, None, _status(counts), dict(counts), notes,
                                                      signature or None))
            if not changed:
                continue
            self.audio_uploads[module.id] = {
                entry.name if file_mode else int(_SLOT_FILENAME.fullmatch(entry.name)[1]) for entry in changed}
            self.course_changed = True
            if self.apply:
                self._upload(module, changed, sources)

    def _upload(self, module: Module, entries: list, sources: tuple) -> None:
        directory = Path(self.stack.enter_context(TemporaryDirectory()))
        files = []
        for index, entry in enumerate(entries):
            path = directory / f'{index}.mp3'
            path.write_bytes(entry.read())
            files.append(FileStorage(self.stack.enter_context(path.open('rb')), filename=entry.name))
        source, license_name, source_url = sources
        try:
            self.stack.enter_context(stage_audio_batch(
                module, files, source=source, license_name=license_name, source_url=source_url or '',
                admin_id=self.admin_id,
            ))
        except ValueError as error:
            self._fail('audio', f'{module.level.code}.{module.number:02d}: {error}')
        log_admin_action(self.admin_id, 'curriculum.v2.upload_audio', 'module', module.id, required=True)

    def _audio_blockers(self) -> None:
        """Published lessons must keep playing once the module text and its audio change.

        Problems are compared by identity (file name, slot, place), not by message
        text: a lesson title fixed by the bundle must not turn an old problem into
        a new one. Both sides are read as projected bindings (as an upload rebinds
        them: links to recordings of an old text are cleared). The preview writes no
        files, so it also projects the recordings the bundle uploads; the apply reads
        the state after the real upload.
        """
        for module, previous in self.audio_before.values():
            code = f'{module.level.code}.{module.number:02d}'
            report = course_audio_report(module, project=True)
            current = _blocker_keys(report)
            if not self.apply:
                current = _project_uploads(report, current, self.audio_uploads.get(module.id, set()))
            new = {key: text for key, text in current.items() if key not in previous}
            if new:
                self._fail('audio', f'{code}: изменение нарушит воспроизведение опубликованного урока. '
                                    + ' '.join(new.values()))

    # --- 4. Lesson translations ---------------------------------------------------

    def _translations(self) -> None:
        stage = 'translations'
        if not self.bundle.translations:
            return
        modules = []
        for item in self.bundle.translations:
            try:
                modules.append(read_translation_module(item.data, item.name, item.locale))
            except ValueError as error:
                self._fail(stage, f'{item.locale}/{item.name}: {error}')
        keys = Counter((module.code, module.locale) for module in modules)
        for (code, locale), count in keys.items():
            if count > 1:
                self._fail(stage, f'{locale}/{code}: модуль и язык повторяются в комплекте.')
        publish = self.bundle.translation_mode == 'publish'
        plans = plan_translation_batch(modules, publish=publish, lock=self.apply)
        groups: dict[tuple[str, str], list] = {}
        for plan in plans:
            groups.setdefault((plan.code[:2], plan.locale), []).append(plan)
        regional = {module.locale for module in modules if module.base_locale}
        for (level, locale), group in sorted(groups.items(), key=lambda pair: (pair[0][1] in regional, pair[0])):
            counts = Counter({'same': 'unchanged', 'update': 'changed', 'new': 'new', 'conflict': 'error'}[plan.status]
                             for plan in group)
            for plan in group:
                for reason in plan.reasons:
                    self._fail(stage, f'{locale} · {plan.code} урок {plan.number}: {reason}')
            self.stages[stage].items.append(StageItem(
                f'{level} · {locale}', level, locale, _status(counts), dict(counts), [],
                [[plan.code, plan.number, plan.status, asdict(plan.candidate) if plan.candidate else None]
                 for plan in group if plan.candidate or plan.reasons] or None,
            ))
        if not any(plan.candidate for plan in plans):
            return
        self.course_changed = True
        batch_id = log_admin_action(self.admin_id, 'curriculum.localization.batch_import', 'translation_batch',
                                    required=self.apply)
        saved = apply_translation_batch(plans, publish=publish, admin_id=self.admin_id, digest=self.bundle.digest,
                                        batch_id=batch_id, commit=False)
        for before, after in zip(plans, saved, strict=True):
            if after.reasons != before.reasons:
                self._fail(stage, f'{after.locale} · {after.code} урок {after.number}: {after.reasons[-1]}')

    # --- 5. Word translations ---------------------------------------------------------

    def _check_word_files(self) -> None:
        """Conflicts inside the bundle: one word translated differently, or examples that disagree."""
        stage = 'words'
        parsed = []
        for item in self.bundle.words:
            try:
                rows = list(csv.DictReader(io.StringIO(item.data.decode('utf-8-sig'), newline='')))
            except (UnicodeDecodeError, csv.Error):
                continue  # Reported by preview_csv.
            parsed.extend((item, row) for row in rows if None not in row and set(row) == set(COLUMNS)
                          and not any(value is None for value in row.values()))
        # A row may name its word by id or only by English, like preview_csv accepts:
        # compare them as the same word, or a conflict passes and the later level wins.
        unnamed = {row['english'].strip().removeprefix("'").casefold() for _item, row in parsed
                   if not row['word_id'].strip()}
        resolved: dict[str, int] = {}
        if unnamed:
            for word_id, english in db.session.query(CollectionWords.id, CollectionWords.english_word).filter(
                    func.lower(func.trim(CollectionWords.english_word)).in_(unnamed)).order_by(CollectionWords.id):
                resolved.setdefault(english.strip().casefold(), word_id)
        seen: dict[tuple[str, str], tuple[str, tuple]] = {}
        for item, row in parsed:
            name = f'{item.locale}/{item.level}.csv'
            english = row['english'].strip().removeprefix("'")
            raw_id = row['word_id'].strip()
            identity = raw_id if raw_id else str(resolved.get(english.casefold(), english.casefold()))
            key = (identity, item.locale)
            values = tuple(row[column].strip() for column in COLUMNS[-3:])
            if key in seen and seen[key][1] != values:
                self._fail(stage, f'{item.locale} · «{english}»: в {seen[key][0]} и {name} разный перевод, '
                                  'перевод примера или примечание. Оставьте одну версию.')
            seen.setdefault(key, (name, values))
            dictionary = self.dictionary_examples.get(english.casefold())
            example = row['example'].strip().removeprefix("'")
            if dictionary and example != dictionary[0]:
                self._fail(stage, f'{name} · «{english}»: пример «{example}» отличается от примера '
                                  f'«{dictionary[0]}», который ставит словарь ({dictionary[1]}).')

    def _words(self) -> None:
        stage = 'words'
        if not self.bundle.words:
            return
        self._check_word_files()
        registry = {locale.code: locale for locale in ExplanationLocale.query}
        order = {level: index for index, level in enumerate(LEVELS)}
        a0_ids = {row.word.id for row in course_words(course_modules('A0')) if row.word is not None}
        files = []
        for item in self.bundle.words:
            language = registry.get(item.locale)
            if language is None or item.locale == 'ru':
                self.stages[stage].items.append(StageItem(f'{item.level} · {item.locale}', item.level, item.locale,
                                                          'error'))
                self._fail(stage, f'{item.locale}/{item.level}.csv: язык {item.locale} не добавлен в переводы.')
                continue
            files.append((bool(language.base_locale), order[item.level], item.locale, item))
        for _regional, _order, locale, item in sorted(files, key=lambda row: row[:3]):
            label = f'{item.level} · {locale}'
            modules = course_modules(item.level)
            if not modules:
                self.stages[stage].items.append(StageItem(label, item.level, locale, 'error'))
                self._fail(stage, f'{label}: в курсе v2 нет модулей уровня {item.level}.')
                continue
            if self.apply:
                lock_curriculum_level(modules[0].level_id)
                ExplanationLocale.query.filter(ExplanationLocale.code.in_(word_locale_chain(locale))).order_by(
                    ExplanationLocale.code).populate_existing().with_for_update().all()
            changes, errors = preview_csv(item.data, course_words(modules), locale)
            for error in errors:
                self._fail(stage, f'{label}: {error}')
            counts = Counter({'new': 'new', 'changed': 'changed', 'inherit': 'changed',
                              'unchanged': 'unchanged'}[change.action] for change in changes)
            if errors:
                counts['error'] += len(errors)
            for change in changes:
                old = change.old
                if change.action not in ('changed', 'inherit') or old is None or old.status != 'published':
                    continue
                shared = ' (слово A0, видят ученики всех уровней)' if change.term.word.id in a0_ids else ''
                before = (old.translation, old.example_translation or '', old.note or '')
                after = 'наследуется от основного варианта языка' if change.action == 'inherit' else \
                    ' · '.join(value for value in change.values if value)
                self.stages[stage].warnings.append(
                    f'{label} · «{change.term.english}»{shared}: '
                    f'{" · ".join(value for value in before if value)} → {after}')
            self.stages[stage].items.append(StageItem(
                label, item.level, locale, _status(counts), dict(counts), [],
                [[change.term.english, change.action, list(change.values),
                  [change.old.translation, change.old.example_translation, change.old.note, change.old.status]
                  if change.old else None, change.term.word.sentences if change.term.word else None]
                 for change in changes if change.action != 'unchanged'] or None,
            ))
            if errors or not any(change.action != 'unchanged' for change in changes):
                continue
            count = apply_csv(changes, locale, self.admin_id, item.level)
            db.session.flush()
            if count and self.apply:
                log_admin_action(self.admin_id, f'curriculum.v2.word_translations.{locale}', 'cefr_level',
                                 modules[0].level_id, required=True)


def _digest(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def _module_state(module: Module) -> list:
    """Everything a module import or in-place update writes, read back from the database."""
    db.session.flush()
    lessons = Lessons.query.filter_by(module_id=module.id).order_by(Lessons.number, Lessons.id).all()
    collections = {lesson.collection_id for lesson in lessons if lesson.collection_id}
    links: dict[int, list[int]] = {}
    for collection_id, word_id in db.session.query(CollectionWordLink.collection_id, CollectionWordLink.word_id).filter(
            CollectionWordLink.collection_id.in_(collections)).order_by(CollectionWordLink.word_id):
        links.setdefault(collection_id, []).append(word_id)
    return [
        module.title, module.description, module.input_mode, module.prerequisites, module.publication_status,
        module.raw_content, module.course_audio_overrides,
        [[lesson.id, lesson.number, lesson.title, lesson.type, lesson.description, lesson.order, lesson.content,
          lesson.content_keys, lesson.source_revision, lesson.collection_id, links.get(lesson.collection_id, [])]
         for lesson in lessons],
    ]


def _asset_state(asset) -> list:
    if asset is None:
        return []
    return [asset.id, asset.url, asset.slot_signature, asset.size_bytes, asset.source, asset.license,
            asset.source_url, asset.spoken_text]


def _word_state(word: CollectionWords | None) -> list:
    if word is None:
        return []
    return [word.russian_word, word.sentences, word.level, word.listening, word.ipa_transcription, word.synonyms,
            word.antonyms, word.frequency_band, word.etymology,
            sorted(topic.name for topic in getattr(word, 'topics', []))]


def _blocker_keys(report) -> dict[tuple, str]:
    """Playback problems of a module by identity, with the text shown to the owner."""
    keys: dict[tuple, str] = {}
    if report.file_mode:
        if not report.declarations:
            keys.update((('declaration', text), text) for text in report.file_blockers)
        for name in report.declarations:
            if name not in report.assets:
                keys[('file', name)] = f'нет записи {name}'
    else:
        for index in report.missing_slots:
            keys[('slot', index)] = f'Слот №{index:02d} ({report.slots[index]["kind"]}) без актуального файла'
        for index in report.unbound_slots:
            keys[('unbound', index)] = f'Слот №{index:02d}: файл есть, но не привязан к уроку'
    for place in report.required_places:
        keys[('required', place.key)] = f'{place.label}: обязательная запись отсутствует'
    keys.update((('link', text), text) for text in report.broken_links)
    return keys


def _project_uploads(report, keys: dict[tuple, str], uploads: set) -> dict[tuple, str]:
    """The problems left once the bundle's recordings are uploaded (file names or slot numbers)."""
    projected = dict(keys)
    if report.file_mode:
        for name in uploads:
            projected.pop(('file', name), None)
        return projected
    for index in uploads:
        projected.pop(('slot', index), None)
        places = report.matched.get(index) or []
        if places:
            # Upload binds a fresh recording to the places its slot matches.
            projected.pop(('unbound', index), None)
            for place in places:
                projected.pop(('required', place.key), None)
        else:
            projected[('unbound', index)] = f'Слот №{index:02d}: файл есть, но не привязан к уроку'
    return projected


def _same_file(url: str | None, entry) -> bool:
    path = _audio_path(url)
    try:
        if path is None or not path.is_file() or path.stat().st_size != entry.size:
            return False
        digest = sha256()
        with path.open('rb') as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest() == entry.sha256
    except OSError:
        return False


def _mp3_problem(entry) -> str | None:
    data = entry.read()
    if check_audio_mime_type(data[:12]) != 'audio/mpeg':
        return 'ожидается MP3.'
    with TemporaryDirectory() as directory:
        path = Path(directory) / 'check.mp3'
        path.write_bytes(data)
        if not mp3_duration_ms(path):
            return 'не удалось прочитать звуковые кадры MP3.'
    return None


def run_bundle(bundle: Bundle, *, admin_id: int, apply: bool, stack: ExitStack) -> BundleReport:
    """Run every stage in the current transaction. The caller commits (apply) or rolls back (preview).

    With ``apply`` the audio files are staged inside ``stack``: the caller must
    commit before the stack closes, so a failed commit removes them again.
    """
    return BundleRun(bundle, admin_id=admin_id, apply=apply, stack=stack).run()
