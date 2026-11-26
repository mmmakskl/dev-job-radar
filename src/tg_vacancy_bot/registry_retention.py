"""Conservative, transactional retention for the shared vacancy registry."""

import fcntl
import os
import shutil
import sqlite3
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tg_vacancy_bot.registry import MATCHER_VERSION


def prune_registry(
    path: str,
    *,
    now: datetime | None = None,
    dry_run: bool = True,
    batch_size: int = 100,
    search_path: str | None = None,
    premium_path: str | None = None,
    _connection: sqlite3.Connection | None = None,
    _expected_version: int | None = None,
    _backup_stage: tuple[str, str] | None = None,
) -> dict[str, int]:
    """Remove old analyses, preserving identities and all uncertain deliveries."""
    if batch_size < 1 or batch_size > 1000:
        raise ValueError('invalid batch size')
    now = now or datetime.now(timezone.utc)
    if now.utcoffset() is None:
        raise ValueError('timezone required')
    cutoff = (now - timedelta(days=60)).isoformat()
    uri = Path(path).resolve().as_uri() + ('?mode=ro' if dry_run else '?mode=rw')
    connection = _connection or sqlite3.connect(uri, uri=True, timeout=10)
    with connection as c:
        c.execute('PRAGMA foreign_keys=ON')
        for name, other_path in (
            ('search_db', search_path),
            ('premium_db', premium_path),
        ):
            if other_path:
                other_uri = Path(other_path).resolve().as_uri() + '?mode=rw'
                c.execute(f'ATTACH DATABASE ? AS {name}', (other_uri,))
        if not dry_run:
            c.execute('BEGIN IMMEDIATE')
            if (
                _expected_version is not None
                and c.execute('PRAGMA data_version').fetchone()[0] != _expected_version
            ):
                return {'vacancies': 0, 'deferred': 1}
        if (
            search_path
            and c.execute(
                "SELECT 1 FROM search_db.search_tasks WHERE status IN ('queued','running') "
                "UNION ALL SELECT 1 FROM search_db.search_items WHERE action_state IN ('queued','running') LIMIT 1"
            ).fetchone()
        ):
            return {'vacancies': 0, 'deferred': 1}
        if (
            premium_path
            and c.execute(
                "SELECT 1 FROM premium_db.premium_search_runs WHERE status IN ('queued','running') "
                "UNION ALL SELECT 1 FROM premium_db.premium_search_results WHERE action_state IN ('queued','running') LIMIT 1"
            ).fetchone()
        ):
            return {'vacancies': 0, 'deferred': 1}
        if not c.execute(
            "SELECT 1 FROM sqlite_master WHERE name='candidate_personal_deliveries'"
        ).fetchone():
            raise RuntimeError('delivery history unavailable')
        rows = c.execute(
            '''SELECT v.vacancy_id FROM registry_vacancies v
            WHERE v.latest_analysis_id IS NOT NULL
              AND julianday(v.updated_at) < julianday(?)
              AND julianday(v.discovered_at) < julianday(?)
              AND NOT EXISTS (SELECT 1 FROM user_saved_vacancies s WHERE s.vacancy_id=v.vacancy_id)
              AND NOT EXISTS (SELECT 1 FROM registry_aliases a WHERE a.alias_vacancy_id=v.vacancy_id OR a.canonical_vacancy_id=v.vacancy_id)
              AND NOT EXISTS (SELECT 1 FROM candidate_personal_deliveries d WHERE d.vacancy_id=v.vacancy_id AND d.state!='sent')
              AND NOT EXISTS (SELECT 1 FROM vacancies card WHERE card.vacancy_id=v.vacancy_id AND card.go_visible=1 AND card.delivery_state IN ('pending','sending'))
              AND NOT EXISTS (SELECT 1 FROM registry_projections p WHERE p.vacancy_id=v.vacancy_id AND p.state NOT IN ('published','exported'))
              AND NOT EXISTS (SELECT 1 FROM candidate_profiles p WHERE p.is_active=1 AND NOT EXISTS (
                  SELECT 1 FROM registry_profile_matches m WHERE m.analysis_id=v.latest_analysis_id
                  AND m.profile_id=p.profile_id AND m.profile_version=p.current_version AND m.matcher_version=?
                  AND (m.status='no_match' OR (m.status='match' AND EXISTS (
                      SELECT 1 FROM candidate_personal_deliveries d WHERE d.vacancy_id=v.vacancy_id
                      AND d.telegram_user_id=p.telegram_user_id AND d.state='sent')))))
            ORDER BY v.updated_at LIMIT ?''',
            (cutoff, cutoff, MATCHER_VERSION, batch_size),
        ).fetchall()
        if not dry_run:
            if rows and _backup_stage:
                os.replace(*_backup_stage)
            for (vacancy_id,) in rows:
                c.execute(
                    'UPDATE registry_vacancies SET eligible_at=NULL,latest_analysis_id=NULL WHERE vacancy_id=?',
                    (vacancy_id,),
                )
                c.execute(
                    'DELETE FROM registry_profile_matches WHERE analysis_id IN (SELECT analysis_id FROM registry_analyses WHERE vacancy_id=?)',
                    (vacancy_id,),
                )
                c.execute(
                    'DELETE FROM registry_classifications WHERE analysis_id IN (SELECT analysis_id FROM registry_analyses WHERE vacancy_id=?)',
                    (vacancy_id,),
                )
                c.execute(
                    'DELETE FROM registry_analyses WHERE vacancy_id=?', (vacancy_id,)
                )
                c.execute(
                    'UPDATE vacancies SET go_visible=0 WHERE vacancy_id=?',
                    (vacancy_id,),
                )
        return {'vacancies': len(rows)}


def run_retention_cycle(
    candidate_path: str, search_path: str, premium_path: str | None, backup_dir: str
) -> dict[str, int]:
    """Back up and prune one bounded batch when no search work is in flight."""
    directory = Path(backup_dir)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = directory / 'registry-retention.lock'
    with lock_path.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'vacancies': 0, 'deferred': 1}
        options = {'search_path': search_path, 'premium_path': premium_path}
        preview = prune_registry(candidate_path, batch_size=100, **options)
        if not preview['vacancies']:
            return preview
        size = Path(candidate_path).stat().st_size
        if shutil.disk_usage(directory).free < size * 2 + 256 * 1024 * 1024:
            raise RuntimeError('insufficient disk space for registry backup')
        fd, name = tempfile.mkstemp(
            prefix='.registry-retention-', suffix='.sqlite3', dir=directory
        )
        os.close(fd)
        try:
            source = sqlite3.connect(
                Path(candidate_path).resolve().as_uri() + '?mode=rw',
                uri=True,
                timeout=10,
            )
            try:
                version = source.execute('PRAGMA data_version').fetchone()[0]
                started = time.monotonic()

                def check_backup_time(
                    _status: int, _remaining: int, _total: int
                ) -> None:
                    if time.monotonic() - started > 20:
                        raise TimeoutError('registry backup timed out')

                with sqlite3.connect(name) as backup:
                    source.backup(backup, pages=128, progress=check_backup_time)
                return prune_registry(
                    candidate_path,
                    dry_run=False,
                    batch_size=100,
                    _connection=source,
                    _expected_version=version,
                    _backup_stage=(
                        name,
                        str(directory / 'registry-retention-latest.sqlite3'),
                    ),
                    **options,
                )
            finally:
                source.close()
        finally:
            Path(name).unlink(missing_ok=True)
