"""Load the immutable author package for the optional local self-check."""
import json
from pathlib import Path
from typing import Any

PACKAGE_ID = 'school-a1.lost-property'
VERSION = '0.1.0-draft.1'
PACKAGE_PATH = Path(__file__).with_name('content') / 'school-a1' / f'school-lost-property.v{VERSION}.json'
KINDS = {'matching', 'single_choice', 'exact_text'}
STATIC = Path(__file__).resolve().parents[1] / 'static'
STYLE_PATH = STATIC / 'css' / 'landing' / 'school-a1-pilot.css'
SCRIPT_PATH = STATIC / 'js' / 'school-a1-pilot.js'


def load_package() -> dict[str, Any]:
    package = json.loads(PACKAGE_PATH.read_text(encoding='utf-8'))
    if (package['schema_version'], package['package_id'], package['version']) != (1, PACKAGE_ID, VERSION):
        raise ValueError('School A1 package identity mismatch')
    activities = [activity for stage in package['stages'] for activity in stage['activities']]
    if not activities or len({activity['id'] for activity in activities}) != len(activities):
        raise ValueError('School A1 package needs unique activity IDs')
    if any(activity['kind'] not in KINDS for activity in activities):
        raise ValueError('Unsupported School A1 activity')
    return package

def load_assets() -> tuple[str, str]:
    """Embed fixed first-party assets in the same versioned page response."""
    return STYLE_PATH.read_text(encoding='utf-8'), SCRIPT_PATH.read_text(encoding='utf-8')
