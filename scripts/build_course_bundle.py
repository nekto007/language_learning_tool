#!/usr/bin/env python3
# ruff: noqa: RUF002 -- Russian strings for the owner.
"""Build a course bundle for «Курс v2 → Загрузить комплект» from the local_exports layout.

    python scripts/build_course_bundle.py --levels A0 A1 A2 B1 --out local_exports/curriculum-v2/bundles

Sources (relative to --exports, default ./local_exports):
  modules        curriculum-architecture/modules/<LEVEL>.<NN>.json
  audio          audio-pilot/v2_audio_upload_changed/<MODULE>[_partN].zip
  dictionary     curriculum-v2/i18n-A1-B1/review/*_source_fixes/words_{existing,new}_<LEVEL>_import.csv
  translations   curriculum-v2/i18n-A1-B1/upload_newsource/<LEVEL>_<locale>.zip
  words          curriculum-v2/i18n-A1-B1/upload_newsource/words/<LEVEL>_<locale>.csv

The bundle is written as numbered ZIP parts no larger than --max-part bytes,
because one request to the site is limited. Every part carries the same
manifest.json listing all files with their part and SHA-256; the owner selects
all parts at once and the site checks the set is complete.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
import sys
import zipfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

FORMAT = 'llt-course-bundle/1'
LEVEL_ORDER = ('A0', 'A1', 'A2', 'B1', 'B2', 'C1', 'C2')
DEFAULT_AUDIO_SOURCE = 'edge-tts (Microsoft Edge neural voices)'
DEFAULT_AUDIO_LICENSE = 'Временная озвучка (D39), к замене'
# A 14.4 MB upload is known to pass the production proxy; stay below it.
DEFAULT_MAX_PART = 14_000_000
ZIP_TIME = (2026, 1, 1, 0, 0, 0)
ARCHIVE_MODULE = re.compile(r'^([ABC][0-2])\.(\d{2,})(?:$|[ _.\-])', re.IGNORECASE)


def _module_code(name: str) -> str | None:
    match = ARCHIVE_MODULE.match(name)
    return f'{match[1].upper()}.{int(match[2]):02d}' if match else None


def _csv_rows(data: bytes) -> int:
    lines = [line for line in data.decode('utf-8-sig').splitlines() if line.strip() and not line.startswith('#')]
    return max(len(lines) - 1, 0)  # minus the header


def collect(exports: Path, levels: list[str]) -> tuple[dict[str, bytes], list[dict]]:
    files: dict[str, bytes] = {}
    dictionary: list[dict] = []
    i18n = exports / 'curriculum-v2' / 'i18n-A1-B1'

    def add(path: str, data: bytes) -> None:
        if path in files and files[path] != data:
            sys.exit(f'Conflicting content for {path}')
        files[path] = data

    for level in levels:
        modules = sorted((exports / 'curriculum-architecture' / 'modules').glob(f'{level}.[0-9][0-9].json'))
        for path in modules:
            add(f'modules/{path.name}', path.read_bytes())

    for archive_path in sorted((exports / 'audio-pilot' / 'v2_audio_upload_changed').glob('*.zip')):
        code = _module_code(archive_path.name)
        if code is None or code[:2] not in levels:
            continue
        with zipfile.ZipFile(archive_path) as archive:
            for info in archive.infolist():
                name = PurePosixPath(info.filename).name
                if info.is_dir() or '__MACOSX' in info.filename or not name.lower().endswith('.mp3'):
                    continue
                add(f'audio/{code}/{name}', archive.read(info))

    for level in levels:
        for kind in ('existing', 'new'):
            for path in sorted((i18n / 'review').glob(f'*_source_fixes/words_{kind}_{level}_import.csv')):
                data = path.read_bytes()
                if not _csv_rows(data):
                    continue
                name = f'{level}_{kind}.csv'
                add(f'dictionary/{name}', data)
                dictionary.append({'file': name, 'level': level, 'add_new': kind == 'new'})

    upload = i18n / 'upload_newsource'
    for level in levels:
        for archive_path in sorted(upload.glob(f'{level}_*.zip')):
            locale = archive_path.stem.split('_', 1)[1]
            with zipfile.ZipFile(archive_path) as archive:
                for info in archive.infolist():
                    if info.is_dir():
                        continue
                    folder, _, name = info.filename.partition('/')
                    if folder != locale or '/' in name or not name.endswith('.json'):
                        sys.exit(f'{archive_path.name}: unexpected member {info.filename}')
                    add(f'translations/{locale}/{name}', archive.read(info))
        for path in sorted((upload / 'words').glob(f'{level}_*.csv')):
            locale = path.stem.split('_', 1)[1]
            data = path.read_bytes()
            csv.reader(io.StringIO(data.decode('utf-8-sig')))  # must be UTF-8
            add(f'words/{locale}/{level}.csv', data)
    return files, dictionary


def _compressed_size(path: str, data: bytes) -> int:
    if path.endswith('.mp3'):
        return len(data) + 200
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(path, data)
    return len(buffer.getvalue())


def _pack(files: dict[str, bytes], budget: int) -> list[list[str]]:
    """First-fit decreasing by compressed size."""
    sizes = {path: _compressed_size(path, data) for path, data in files.items()}
    parts: list[tuple[int, list[str]]] = []
    for path in sorted(files, key=lambda item: (-sizes[item], item)):
        if sizes[path] > budget:
            sys.exit(f'{path} ({sizes[path]} bytes) does not fit into one part; raise --max-part.')
        for index, (used, members) in enumerate(parts):
            if used + sizes[path] <= budget:
                parts[index] = (used + sizes[path], [*members, path])
                break
        else:
            parts.append((sizes[path], [path]))
    return [sorted(members) for _used, members in parts]


def _write_part(target: Path, manifest: dict, members: list[str], files: dict[str, bytes]) -> int:
    with zipfile.ZipFile(target, 'w') as archive:
        info = zipfile.ZipInfo('manifest.json', ZIP_TIME)
        info.compress_type = zipfile.ZIP_DEFLATED
        archive.writestr(info, json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True))
        for path in members:
            info = zipfile.ZipInfo(path, ZIP_TIME)
            info.compress_type = zipfile.ZIP_STORED if path.endswith('.mp3') else zipfile.ZIP_DEFLATED
            archive.writestr(info, files[path])
    return target.stat().st_size


def build(files: dict[str, bytes], dictionary: list[dict], levels: list[str], out: Path, *, max_part: int,
          source: str, license_name: str, source_url: str) -> list[Path]:
    content = hashlib.sha256(json.dumps(
        sorted((path, hashlib.sha256(data).hexdigest()) for path, data in files.items())).encode()).hexdigest()
    bundle_id = f'{"-".join(levels)}-{content[:12]}'
    stem = f'bundle_{"-".join(levels)}_{content[:8]}'
    out.mkdir(parents=True, exist_ok=True)
    budget = max_part - 64 * 1024
    while True:
        parts = _pack(files, budget)
        manifest = {
            'format': FORMAT, 'bundle_id': bundle_id, 'created_at': datetime.now(UTC).isoformat(timespec='seconds'),
            'levels': levels, 'parts': len(parts),
            'audio': {'source': source, 'license': license_name, 'source_url': source_url},
            'translations': {'mode': 'publish'},
            'dictionary': dictionary,
            'files': {path: {'part': number, 'size': len(files[path]),
                             'sha256': hashlib.sha256(files[path]).hexdigest()}
                      for number, members in enumerate(parts, 1) for path in members},
        }
        for old in out.glob(f'{stem}.part*.zip'):
            old.unlink()
        written = []
        for number, members in enumerate(parts, 1):
            target = out / f'{stem}.part{number}of{len(parts)}.zip'
            size = _write_part(target, {**manifest, 'part': number}, members, files)
            written.append((target, size))
        if all(size <= max_part for _target, size in written):
            return [target for target, _size in written]
        budget -= max(size for _target, size in written) - max_part + 64 * 1024


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--levels', nargs='+', required=True, choices=LEVEL_ORDER)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--exports', type=Path, default=Path('local_exports'))
    parser.add_argument('--max-part', type=int, default=DEFAULT_MAX_PART)
    parser.add_argument('--audio-source', default=DEFAULT_AUDIO_SOURCE)
    parser.add_argument('--audio-license', default=DEFAULT_AUDIO_LICENSE)
    parser.add_argument('--audio-source-url', default='')
    args = parser.parse_args()
    levels = sorted(set(args.levels), key=LEVEL_ORDER.index)
    files, dictionary = collect(args.exports, levels)
    if not files:
        sys.exit('Nothing to bundle.')
    parts = build(files, dictionary, levels, args.out, max_part=args.max_part, source=args.audio_source,
                  license_name=args.audio_license, source_url=args.audio_source_url)
    counts: dict[str, int] = {}
    for path in files:
        counts[path.split('/')[0]] = counts.get(path.split('/')[0], 0) + 1
    print('files:', ', '.join(f'{kind} {count}' for kind, count in sorted(counts.items())))
    for part in parts:
        print(f'{part}  {part.stat().st_size / 1_000_000:.1f} MB')


if __name__ == '__main__':
    main()
