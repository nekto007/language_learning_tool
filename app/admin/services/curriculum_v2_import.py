"""Import authored v2 modules into the admin review workflow."""

from marshmallow import ValidationError
from sqlalchemy.orm.attributes import flag_modified

from app.admin.services.curriculum_audio import course_audio_report
from app.admin.services.curriculum_audio_files import declared_audio_files
from app.admin.services.curriculum_import_service import ALLOWED_CEFR_LEVELS, CurriculumImportService
from app.curriculum.answer_disputes import preserve_approved_answers
from app.curriculum.answer_keys import reconcile_choice_bindings
from app.curriculum.content_fields import read_authored_lesson
from app.curriculum.localizations import lesson_document, set_source_bindings, source_revision
from app.curriculum.models import CEFRLevel, Lessons, Module
from app.curriculum.prerequisites import normalize_prerequisites
from app.curriculum.validators import LessonContentValidator
from app.utils.db import db
from app.words.models import Collection, CollectionWordLink


class PublishedModuleError(ValueError):
    """The upload addresses a published module. The admin updates it in place instead."""


def _number(data):
    number = data.get('number', data.get('order', data.get('id')))
    if type(number) is not int or not 1 <= number <= 2_147_483_647:
        raise ValueError(f'Некорректный номер: {number!r}')
    return number


def draft_key(data):
    """Validate the module envelope and return its authored position."""
    module = data.get('module') if isinstance(data, dict) else None
    if not isinstance(module, dict) or type(module.get('curriculum_version')) is not int or module['curriculum_version'] != 2:
        raise ValueError('Ожидается module с curriculum_version: 2')
    level = module.get('level')
    if level not in ('A0', *ALLOWED_CEFR_LEVELS):
        raise ValueError(f'Некорректный уровень CEFR: {level!r}')
    return level, _number(module)


def lock_curriculum_level(level_id):
    """Serialize changes to a level, including insertion of new module positions."""
    return CEFRLevel.query.filter_by(id=level_id).with_for_update().one()


def _module_level(code):
    level = CEFRLevel.query.filter_by(code=code).first()
    if level:
        return lock_curriculum_level(level.id)
    level = CEFRLevel(
        code=code,
        name='Pre-A1' if code == 'A0' else CurriculumImportService.get_level_name(code),
        order=-1 if code == 'A0' else CurriculumImportService.get_level_order(code),
    )
    db.session.add(level)
    db.session.flush()
    return level


def _title(value, label):
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise ValueError(f'{label}: требуется название длиной до 200 символов')
    return value


def _authored_lessons(source):
    lessons = source.get('lessons')
    if not isinstance(lessons, list) or not lessons:
        raise ValueError('Модуль должен содержать список уроков')
    by_number = {}
    for lesson in lessons:
        if not isinstance(lesson, dict):
            raise ValueError('Каждый урок должен быть объектом JSON')
        number = _number(lesson)
        if number in by_number:
            raise ValueError(f'Повторяется номер урока {number}')
        lesson_type = lesson.get('lesson_type', lesson.get('type'))
        content = lesson.get('content')
        _title(lesson.get('title'), f'Урок №{number}')
        if not isinstance(lesson_type, str) or not isinstance(content, dict):
            raise ValueError(f'Урок №{number}: требуется тип урока и объект content')
        try:
            keyed = read_authored_lesson(lesson)
        except ValueError as err:
            raise ValueError(f'Урок №{number} ({lesson_type}): {err}') from err
        content = keyed.content
        if lesson.get('xp_reward') is not None:
            content['xp_reward'] = lesson['xp_reward']
        try:
            LessonContentValidator.validate(lesson_type, content)
        except ValidationError as err:
            # Several existing renderers require an audio_url field, which is
            # optional while preparing a draft. The publication gate checks it.
            if set(err.messages) != {'audio_url'} or content.get('audio_url') is not None:
                raise ValueError(f'Урок №{number} ({lesson_type}): {err.messages}') from err
        except ValueError as err:
            raise ValueError(f'Урок №{number}: неизвестный тип {lesson_type!r}') from err
        by_number[number] = (lesson, lesson_type, content, keyed)
    return by_number


def _lesson_description(entry):
    return entry.get('description') or entry.get('grammar_focus') or entry['title']


def _content_differences(authored, live, path):
    if type(authored) is not type(live):
        yield f'{path}: различается тип значения'
    elif isinstance(authored, dict):
        for key in sorted(authored.keys() | live.keys()):
            child = f'{path}.{key}' if path else key
            if key not in authored:
                yield f'{child}: отсутствует в файле'
            elif key not in live:
                yield f'{child}: отсутствует в опубликованном уроке'
            else:
                yield from _content_differences(authored[key], live[key], child)
    elif isinstance(authored, list):
        if len(authored) != len(live):
            yield f'{path}: количество элементов в файле {len(authored)}, в уроке {len(live)}'
        for index, (left, right) in enumerate(zip(authored, live, strict=False)):
            yield from _content_differences(left, right, f'{path}[{index}]')
    elif authored != live:
        yield f'{path}: различается значение'


def bind_published_v2_source(data):
    """Stage private metadata only after the whole keyed source matches live."""
    level_code, number = draft_key(data)
    authored = _authored_lessons(data['module'])
    code = f'{level_code}.{number:02d}'
    level = CEFRLevel.query.filter_by(code=level_code).one_or_none()
    if level is None:
        raise ValueError(f'{code}: опубликованный модуль v2 не найден.')
    lock_curriculum_level(level.id)
    module = (Module.query.filter_by(level_id=level.id, number=number, curriculum_version=2)
              .populate_existing().with_for_update().one_or_none())
    if module is None or not module.is_published:
        raise ValueError(f'{code}: опубликованный модуль v2 не найден.')
    lessons = (Lessons.query.filter_by(module_id=module.id).order_by(Lessons.id)
               .populate_existing().with_for_update().all())
    live = {}
    differences = []
    for lesson in lessons:
        if lesson.number in live:
            differences.append(f'Урок №{lesson.number}: номер повторяется в опубликованном модуле')
        live[lesson.number] = lesson
    for number in sorted(authored.keys() | live.keys()):
        if number not in authored:
            differences.append(f'Урок №{number}: отсутствует в файле')
        elif number not in live:
            differences.append(f'Урок №{number}: отсутствует в опубликованном модуле')
        else:
            entry, lesson_type, content, _ = authored[number]
            expected = {'title': entry['title'], 'description': _lesson_description(entry),
                        'type': lesson_type, 'content': content}
            actual = {**lesson_document(live[number]), 'type': live[number].type}
            differences.extend(f'Урок №{number}, {diff}' for diff in _content_differences(expected, actual, ''))
    if differences:
        raise ValueError('\n'.join([f'{code}: исходник отличается от опубликованного модуля.', *differences]))

    changed = []
    for number, lesson in live.items():
        source = authored[number][3]
        bindings = lesson.content_keys or {}
        if (not lesson.source_revision or lesson.source_revision != source_revision(lesson)
                or bindings.get('choices') != source.choices or bindings.get('selections') != source.selections):
            set_source_bindings(lesson, source)
            # Keep the lesson's editorial timestamp during a metadata backfill.
            flag_modified(lesson, 'updated_at')
            changed.append(lesson.id)
    return code, changed


def _sync_vocabulary(lesson, level_code, admin_id):
    if lesson.type != 'vocabulary':
        return
    collection = lesson.collection
    if collection is None:
        collection = Collection(
            name=f'Course v2 · {level_code}.{lesson.module.number:02d} · lesson {lesson.number}',
            created_by=admin_id,
        )
        db.session.add(collection)
        db.session.flush()
        lesson.collection = collection
    else:
        CollectionWordLink.query.filter_by(collection_id=collection.id).delete()
    CurriculumImportService.process_vocabulary(
        lesson.content.get('vocabulary', lesson.content.get('words', [])),
        collection, level_code, update_existing=False,
    )


def import_v2_draft(data, *, admin_id):
    """Stage an import. The caller commits the module and its audit together."""
    level_code, number = draft_key(data)
    source = data['module']
    code = f'{level_code}.{number:02d}'
    title = _title(source.get('title'), code)
    authored = _authored_lessons(source)
    declared_audio_files(code, ((number, kind, content) for number, (_, kind, content, _) in authored.items()))
    slots = source.get('audio_todo', [])
    if not isinstance(slots, list) or any(
        not isinstance(slot, dict)
        or not isinstance(slot.get('kind'), str)
        or not isinstance(slot.get('text'), str)
        for slot in slots
    ):
        raise ValueError(f'{code}: записи audio_todo должны содержать kind и text')
    for index, slot in enumerate(slots, 1):
        if 'unused_reason' in slot:
            reason = slot['unused_reason']
            if not isinstance(reason, str) or not 0 < len(reason.strip()) <= 500:
                raise ValueError(f'{code}: причина исключения записи №{index:02d} должна содержать от 1 до 500 символов')

    level = _module_level(level_code)
    module = (
        Module.query.filter_by(level_id=level.id, number=number, curriculum_version=2)
        .populate_existing().with_for_update().one_or_none()
    )
    if module and module.is_published:
        raise PublishedModuleError(f'{code} v2 уже опубликован. Импорт разрешён только в черновик.')
    prerequisites = normalize_prerequisites(
        source.get('prerequisites', []), level.id, curriculum_version=2,
    )

    created = module is None
    if created:
        module = Module(level=level, number=number, curriculum_version=2)
        db.session.add(module)
    module.publication_status = Module.PUBLICATION_STATUS_DRAFT
    module.title = title
    module.description = source.get('description', '')
    module.input_mode = source.get('input_mode', 'selection_only')
    module.raw_content = data
    module.prerequisites = prerequisites
    db.session.flush()

    existing = {
        lesson.number: lesson
        for lesson in Lessons.query.filter_by(module_id=module.id).order_by(Lessons.id)
        .populate_existing().with_for_update()
    }
    created_count = updated_count = 0
    for lesson_number, (entry, lesson_type, content, keyed) in authored.items():
        lesson = existing.pop(lesson_number, None)
        reimport = lesson is not None
        if reimport:
            updated_count += 1
        else:
            lesson = Lessons(module=module, number=lesson_number)
            db.session.add(lesson)
            created_count += 1
        lesson.title = entry['title']
        lesson.type = lesson_type
        lesson.description = _lesson_description(entry)
        lesson.order = lesson_number
        lesson.content = content
        if reimport and lesson_type in ('quiz', 'grammar', 'translation_quiz'):
            preserve_approved_answers(db.session, lesson)
            reconcile_choice_bindings(keyed, lesson.content, grammar=lesson_type == 'grammar')
        set_source_bindings(lesson, keyed)
        _sync_vocabulary(lesson, level_code, admin_id)
    db.session.flush()
    if existing:
        # Import keeps lessons omitted from the upload. Their declarations
        # still share the filename namespace of the full module.
        declared_audio_files(code, ((lesson.number, lesson.type, lesson.content) for lesson in module.lessons))
    return {
        'module': module,
        'code': code,
        'created': created,
        'lessons_created': created_count,
        'lessons_updated': updated_count,
        'warnings': [f'Урок №{number} отсутствует в файле и сохранён' for number in sorted(existing)],
        'audio': course_audio_report(module, bind=True, include_choices=True),
    }
