"""The writing policy over the authored corpus keeps every verdict the old policy gave.

The corpus (``local_exports/curriculum-architecture``, ``module_completed``)
is gitignored; the tests skip when it is absent. The reference below is the
construction matcher as it was before hyphens, clause commas, minutes and
exclusions were handled, so a changed verdict shows up as a failure here.
"""

import glob
import importlib.util
import re
import sys
from pathlib import Path

import pytest

from app.curriculum.writing_policy import WritingPolicy

ROOT = Path(__file__).resolve().parents[2]
for candidate in (ROOT, *ROOT.parents):
    if (candidate / 'local_exports/curriculum-architecture').is_dir():
        CORPUS_ROOT = candidate
        break
else:
    CORPUS_ROOT = ROOT
ARCH = CORPUS_ROOT / 'local_exports/curriculum-architecture'
SOURCES = sorted({
    *glob.glob(str(ARCH / 'modules/*.json')),
    *glob.glob(str(ARCH / 'modules/draft*/*.json')),
    *glob.glob(str(ARCH / 'a2-night/modules/*.json')),
    *glob.glob(str(CORPUS_ROOT / 'module_completed/fixed/*.json')),
})
# Author probes recorded against the old policy that this change was written to fix.
FLIPPED_PROBES = {'POLICY LIMIT eight-hour shift', 'POLICY LIMIT comma after the clause', 'POLICY LIMIT twenty-four'}

pytestmark = pytest.mark.skipif(not SOURCES, reason='authored writing corpus is not checked out')


def _plain(value):
    if isinstance(value, list):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        if set(value) == {'content_key', 'value'}:
            return _plain(value['value'])
        return {key: _plain(item) for key, item in value.items() if key != 'content_key'}
    return value


def _writing_lessons():
    import json

    for path in SOURCES:
        data = json.loads(Path(path).read_text())
        module = data.get('module', data) if isinstance(data, dict) else {}
        for lesson in module.get('lessons') or []:
            if (isinstance(lesson, dict) and lesson.get('type', lesson.get('lesson_type')) == 'writing_prompt'
                    and isinstance(lesson.get('content'), dict)):
                yield f"{Path(path).relative_to(CORPUS_ROOT)}#{lesson.get('number')}", _plain(lesson['content'])


def _old_normalized(text: str) -> str:
    return ' '.join(text.lower().replace('’', "'").replace('‘', "'").replace('ʼ', "'").replace('…', '...').split())


def _old_phrase(variant: str) -> str:
    normalized = re.sub(r"\bcan not\b", 'cannot', _old_normalized(variant))
    if not re.fullmatch(r"[a-z0-9]+(?:[' ][a-z0-9]+)*", normalized):
        return ''
    return r"(?:^|[^a-z0-9'])" + re.escape(normalized) + r"(?![a-z0-9']|-[a-z0-9])"


def _old_status(content: dict, text: str) -> list[bool] | None:
    rows = content.get('required_constructions')
    if content.get('writing_mode') != 'constructions' or not isinstance(rows, list) or not rows:
        return None
    phrase_text = re.sub(r"\bcan not\b", 'cannot', _old_normalized(text))
    status = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('label'), str) or not row['label'].strip():
            return None
        variants = [v for v in row.get('variants') or [] if isinstance(v, str) and v.strip()]
        patterns = [_old_phrase(v) for v in variants]
        if not variants or not all(patterns):
            return None
        status.append(any(re.search(p, phrase_text) for p in patterns))
    return status


def test_every_authored_example_keeps_its_verdict() -> None:
    checked = 0
    for key, content in _writing_lessons():
        policy = WritingPolicy.from_content(content, words_required=True)
        old = _old_status(content, '')
        assert (old is None) == (not policy.constructions), f'{key}: the groups were read differently'
        example = content.get('example_response')
        if not isinstance(example, str) or not policy.constructions:
            continue
        new = [row['satisfied'] for row in policy.construction_status(example)]
        assert new == _old_status(content, example), key
        checked += 1
    assert checked


def _prove_cases():
    """(module code, case name, text, expected completed, expected missing) from the B2 proof scripts."""
    import os

    scripts = ARCH / 'b2_scripts'
    # The proof scripts extend sys.path and the environment when imported; undo it after reading the cases.
    saved_path, saved_env, saved_modules = list(sys.path), dict(os.environ), set(sys.modules)
    sys.path.insert(0, str(scripts))
    try:
        for path in sorted(scripts.glob('prove_*.py')):
            source = path.read_text()
            spec = importlib.util.spec_from_file_location(f'_writing_corpus_{path.stem}', path)
            module = importlib.util.module_from_spec(spec)
            try:
                spec.loader.exec_module(module)
            except Exception:  # a proof script that needs its own environment is skipped
                continue
            for code, name in re.findall(r"writing\('(B2\.\d+)',\s*(\w+)", source):
                for case in getattr(module, name, []):
                    yield (code, *case)
    finally:
        sys.path[:] = saved_path
        os.environ.clear()
        os.environ.update(saved_env)
        for name in set(sys.modules) - saved_modules:
            origin = str(getattr(sys.modules.get(name), '__file__', None) or '')
            if origin.startswith(str(CORPUS_ROOT / 'local_exports')):
                sys.modules.pop(name, None)


def test_b2_proof_probes_keep_their_verdicts_except_the_policy_limits() -> None:
    import json

    cases = list(_prove_cases())
    if not cases:
        pytest.skip('B2 proof scripts are not checked out')
    flipped = set()
    for code, name, text, completed, missing in cases:
        module = json.loads((ARCH / 'modules' / f'{code}.json').read_text())['module']
        content = _plain(next(les['content'] for les in module['lessons'] if les['type'] == 'writing_prompt'))
        result = WritingPolicy.from_content(content, words_required=True).evaluate(text, [])
        if name in FLIPPED_PROBES:
            # Recorded as the old policy's false rejection; the text is right.
            assert (result['completed'], result['missing_constructions']) == (True, []), name
            flipped.add(name)
        else:
            assert (result['completed'], len(result['missing_constructions'])) == (completed, missing), name
    assert flipped == FLIPPED_PROBES
