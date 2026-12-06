"""Versioned IT role catalog and profile path validation."""

import json
import os
import sqlite3
from pathlib import Path

from tg_vacancy_bot.paths import resolve_candidate_bot_db_path

CATALOG_PATH = Path(__file__).parent / 'data' / 'it_roles.v1.json'
_EXPLICIT_AI_ENABLED = os.getenv(
    'AI_ENGINEERING_ENABLED', 'true'
).strip().casefold() in {
    '1',
    'true',
    'yes',
    'on',
}


def _ai_already_migrated() -> bool:
    """Never revert classification after the candidate DB reached version 6."""
    path = Path(
        resolve_candidate_bot_db_path(
            data_dir=os.getenv('DATA_DIR') or None,
            db_path=os.getenv('CANDIDATE_BOT_DB_PATH') or None,
        )
    )
    if not path.exists():
        return False
    try:
        with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True) as db:
            return db.execute('PRAGMA user_version').fetchone()[0] >= 6
    except sqlite3.Error as exc:
        raise RuntimeError('Cannot read candidate database rollout version') from exc


AI_ENGINEERING_ENABLED = _EXPLICIT_AI_ENABLED or _ai_already_migrated()
FULL_CATALOG = json.loads(CATALOG_PATH.read_text(encoding='utf-8'))
BRIDGE_CATALOG = json.loads(
    (CATALOG_PATH.parent / 'it_roles.v3.json').read_text(encoding='utf-8')
)
CATALOG = FULL_CATALOG if AI_ENGINEERING_ENABLED else BRIDGE_CATALOG
CATALOG_VERSION = CATALOG['version']
PROFILE_CONTRACT = 'catalog-v3'
LEGACY_CATALOG = json.loads(
    (CATALOG_PATH.parent / 'it_roles.v2.json').read_text(encoding='utf-8')
)


def classification_matches_direction(
    classification_direction: str, profile_direction: str, role_id: str
) -> bool:
    """The pre- and post-migration paths identify the same AI Engineer role."""
    return classification_direction == profile_direction or (
        role_id == 'ai_engineer'
        and {classification_direction, profile_direction}
        == {'data_ai', 'ai_engineering'}
    )


def roles_for_direction(
    direction_id: str, *, include_disabled: bool = False
) -> list[dict]:
    """Return the public roles of one direction in display order."""
    direction = next(
        (
            item
            for item in (FULL_CATALOG if include_disabled else CATALOG)['directions']
            if item['id'] == direction_id
        ),
        None,
    )
    if direction is None:
        raise ValueError('Invalid profile direction')
    return [
        role
        for specialization in direction['specializations']
        for role in specialization['roles']
    ]


def role_path(
    role_id: str, *, include_disabled: bool = False
) -> tuple[str, str, str] | None:
    """Resolve a current role ID to its direction and internal specialization."""
    for direction in (FULL_CATALOG if include_disabled else CATALOG)['directions']:
        for specialization in direction['specializations']:
            for role in specialization['roles']:
                if role['id'] == role_id:
                    return direction['id'], specialization['id'], role_id
    return None


def migrate_legacy_role(role_id: str) -> tuple[str, str, str] | None:
    """Map only roles with an unchanged meaning to the current catalog."""
    return role_path(role_id)


def resolve_alias(value: str) -> tuple[str, str] | None:
    """Resolve a Russian or English catalog label/alias to (kind, stable ID)."""
    normalized = value.strip().casefold()
    for direction in [*CATALOG['directions'], *LEGACY_CATALOG['directions']]:
        for label in [direction['id'], *direction['synonyms']]:
            if normalized == label.casefold():
                return 'direction', direction['id']
        for specialization in direction['specializations']:
            for label in [specialization['id'], *specialization['synonyms']]:
                if normalized == label.casefold():
                    return 'specialization', specialization['id']
            for role in specialization['roles']:
                for label in [role['id'], *role['synonyms']]:
                    if normalized == label.casefold():
                        return 'role', role['id']
    return None


def validate_profile_path(
    direction_id: str,
    specialization_id: str,
    role_id: str,
    stacks: list[str] | None = None,
    *,
    include_disabled: bool = False,
) -> None:
    """Ensure the selected role belongs to the path and stacks apply to it."""
    selected_catalog = FULL_CATALOG if include_disabled else CATALOG
    if include_disabled and (direction_id, specialization_id, role_id) == (
        'data_ai',
        'ai_engineer',
        'ai_engineer',
    ):
        selected_catalog = BRIDGE_CATALOG
    direction = next(
        (d for d in selected_catalog['directions'] if d['id'] == direction_id), None
    )
    specialization = (
        next(
            (s for s in direction['specializations'] if s['id'] == specialization_id),
            None,
        )
        if direction
        else None
    )
    role = (
        next((r for r in specialization['roles'] if r['id'] == role_id), None)
        if specialization
        else None
    )
    if role is None:
        legacy_direction = next(
            (d for d in LEGACY_CATALOG['directions'] if d['id'] == direction_id),
            None,
        )
        legacy_specialization = next(
            (
                s
                for s in (legacy_direction or {}).get('specializations', [])
                if s['id'] == specialization_id
            ),
            None,
        )
        role = next(
            (
                r
                for r in (legacy_specialization or {}).get('roles', [])
                if r['id'] == role_id
            ),
            None,
        )
        if role is None:
            raise ValueError('Invalid direction, specialization, role path')
    allowed = role['stacks']
    invalid = set(stacks or []) - set(allowed)
    if invalid:
        raise ValueError(f'Stacks do not apply to this role: {sorted(invalid)}')


def direction_stacks(direction_id: str, *, include_disabled: bool = False) -> list[str]:
    """Return every distinct language/technology option catalogued for a direction."""
    direction = next(
        (
            item
            for item in (FULL_CATALOG if include_disabled else CATALOG)['directions']
            if item['id'] == direction_id
        ),
        None,
    )
    if direction is None:
        raise ValueError('Invalid profile direction')
    return list(
        dict.fromkeys(
            stack
            for specialization in direction['specializations']
            for role in specialization['roles']
            for stack in role['stacks']
        )
    )


def validate_direction_stacks(
    direction_id: str, stacks: list[str] | None = None
) -> None:
    """Validate a role-neutral profile against all catalogued direction options."""
    allowed = set(direction_stacks(direction_id))
    invalid = set(stacks or []) - allowed
    if invalid:
        raise ValueError(f'Stacks do not apply to this direction: {sorted(invalid)}')
