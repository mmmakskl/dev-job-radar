#!/usr/bin/env python3
"""Fail closed before starting the pre-AI-catalog image against candidate data."""

import sqlite3
import sys
from pathlib import Path


def compatible(path: Path) -> bool:
    """Check read-only whether the previous release can consume candidate data."""
    try:
        path.stat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    try:
        with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True) as db:
            if db.execute('PRAGMA user_version').fetchone()[0] >= 6:
                return False
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            if (
                'registry_analyses' in tables
                and db.execute(
                    "SELECT 1 FROM registry_analyses "
                    "WHERE prompt_version = 'catalog-classifier.v8' LIMIT 1"
                ).fetchone()
            ):
                return False
            if (
                'candidate_profiles' in tables
                and db.execute(
                    "SELECT 1 FROM candidate_profiles WHERE direction_id = 'ai_engineering' "
                    "OR role_id IN ('applied_ai_engineer', 'mlops_engineer') LIMIT 1"
                ).fetchone()
            ):
                return False
            return True
    except (OSError, sqlite3.Error):
        return False


if __name__ == '__main__':
    from tg_vacancy_bot import config

    paths = [Path(config.CANDIDATE_BOT_DB_PATH), *(Path(p) for p in sys.argv[1:])]
    if not all(compatible(path) for path in paths):
        print(
            'Candidate database is incompatible with automatic rollback.',
            file=sys.stderr,
        )
        sys.exit(1)
