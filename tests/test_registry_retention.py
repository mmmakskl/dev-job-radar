from datetime import datetime, timedelta, timezone
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from tests.test_registry import decision
from tg_vacancy_bot.registry import VacancyRegistry
from tg_vacancy_bot.registry_retention import prune_registry, run_retention_cycle
from tg_vacancy_bot.telegram.candidate_delivery_worker import PersonalDeliveryStore
from scripts.prune_registry import main


def test_retention_preserves_saved_recent_and_pending_and_identity(tmp_path):
    path = str(tmp_path / 'candidate.sqlite3')
    registry = VacancyRegistry(path)
    PersonalDeliveryStore(path)
    now = datetime(2026, 11, 26, tzinfo=timezone.utc)
    for name in ('old', 'saved', 'pending', 'recent'):
        registry.ingest(
            vacancy_id=name,
            post_link=f'https://t.me/jobs/{name}',
            decision=decision(),
            raw_text='complete source',
        )
    with registry._connect() as c:
        c.execute(
            'UPDATE registry_vacancies SET updated_at=?, discovered_at=?',
            (((now - timedelta(days=61)).isoformat(),) * 2),
        )
        c.execute(
            'UPDATE registry_vacancies SET updated_at=? WHERE vacancy_id=?',
            (now.isoformat(), 'recent'),
        )
        c.execute(
            "INSERT INTO user_saved_vacancies VALUES (1,'saved',?)", (now.isoformat(),)
        )
        c.execute(
            "INSERT INTO candidate_personal_deliveries VALUES (1,'pending','pending',NULL,?,NULL)",
            (now.isoformat(),),
        )
    assert prune_registry(path, now=now, dry_run=True)['vacancies'] == 1
    with registry._connect() as c:
        assert c.execute('SELECT count(*) FROM registry_analyses').fetchone()[0] == 4
    assert prune_registry(path, now=now, dry_run=False)['vacancies'] == 1
    with registry._connect() as c:
        assert tuple(
            c.execute(
                "SELECT eligible_at,latest_analysis_id FROM registry_vacancies WHERE vacancy_id='old'"
            ).fetchone()
        ) == (None, None)
        assert (
            c.execute(
                "SELECT count(*) FROM registry_sources WHERE vacancy_id='old'"
            ).fetchone()[0]
            == 1
        )
        assert c.execute('SELECT count(*) FROM registry_analyses').fetchone()[0] == 3
        assert c.execute('PRAGMA foreign_key_check').fetchall() == []
    assert prune_registry(path, now=now, dry_run=False)['vacancies'] == 0

    registry.ingest(
        vacancy_id='old',
        post_link='https://t.me/jobs/old',
        decision=decision(),
        raw_text='reimported source',
    )
    assert registry.get('old').raw_text == 'reimported source'


def test_uncomputed_profile_is_protected(tmp_path):
    path = str(tmp_path / 'candidate.sqlite3')
    registry = VacancyRegistry(path)
    PersonalDeliveryStore(path)
    now = datetime.now(timezone.utc)
    registry.ingest(
        vacancy_id='old',
        post_link='https://t.me/jobs/old',
        decision=decision(),
        raw_text='source',
    )
    with registry._connect() as c:
        old = (now - timedelta(days=61)).isoformat()
        c.execute(
            'UPDATE registry_vacancies SET updated_at=?,discovered_at=?', (old, old)
        )
    registry.candidates.create_profile(
        1,
        name='Go',
        direction_id='development',
        specialization_id='backend',
        role_id='backend_developer',
    )
    assert prune_registry(path, now=now, dry_run=False)['vacancies'] == 0


def test_match_requires_confirmed_delivery(tmp_path):
    path = str(tmp_path / 'candidate.sqlite3')
    registry = VacancyRegistry(path)
    PersonalDeliveryStore(path)
    now = datetime.now(timezone.utc)
    registry.ingest(
        vacancy_id='old',
        post_link='https://t.me/jobs/old',
        decision=decision(),
        raw_text='source',
    )
    registry.candidates.create_profile(
        1,
        name='Backend',
        direction_id='development',
        specialization_id='backend',
        role_id='backend_developer',
    )
    assert len(registry.list_personal_matches(1)) == 1
    old = (now - timedelta(days=61)).isoformat()
    with registry._connect() as c:
        c.execute(
            'UPDATE registry_vacancies SET updated_at=?,discovered_at=?', (old, old)
        )
    assert prune_registry(path, now=now, dry_run=False)['vacancies'] == 0
    with registry._connect() as c:
        c.execute(
            "INSERT INTO candidate_personal_deliveries VALUES (1,'old','sent',NULL,?,123)",
            (now.isoformat(),),
        )
    assert prune_registry(path, now=now, dry_run=False)['vacancies'] == 1
    with registry._connect() as c:
        assert (
            c.execute(
                "SELECT state FROM candidate_personal_deliveries WHERE vacancy_id='old'"
            ).fetchone()[0]
            == 'sent'
        )


def test_cli_requires_offline_backup_and_creates_usable_backup(tmp_path, monkeypatch):
    path = str(tmp_path / 'candidate.sqlite3')
    backup = str(tmp_path / 'backup.sqlite3')
    VacancyRegistry(path)
    PersonalDeliveryStore(path)
    monkeypatch.setattr(
        sys,
        'argv',
        ['prune_registry', '--candidate-db', path, '--apply', '--backup', backup],
    )
    with pytest.raises(SystemExit):
        main()
    assert not (tmp_path / 'backup.sqlite3').exists()
    monkeypatch.setattr(
        sys,
        'argv',
        [
            'prune_registry',
            '--candidate-db',
            path,
            '--apply',
            '--backup',
            backup,
            '--workers-stopped',
        ],
    )
    main()
    assert (tmp_path / 'backup.sqlite3').stat().st_mode & 0o077 == 0
    with sqlite3.connect(backup) as c:
        assert c.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'


def test_active_search_defers_cleanup(tmp_path):
    candidate = str(tmp_path / 'candidate.sqlite3')
    search = str(tmp_path / 'search.sqlite3')
    premium = str(tmp_path / 'premium.sqlite3')
    registry = VacancyRegistry(candidate)
    PersonalDeliveryStore(candidate)
    now = datetime.now(timezone.utc)
    registry.ingest(
        vacancy_id='old',
        post_link='https://t.me/jobs/old',
        decision=decision(),
        raw_text='source',
    )
    with registry._connect() as c:
        old = (now - timedelta(days=61)).isoformat()
        c.execute(
            'UPDATE registry_vacancies SET updated_at=?,discovered_at=?', (old, old)
        )
    with sqlite3.connect(search) as c:
        c.executescript(
            "CREATE TABLE search_tasks(status TEXT); CREATE TABLE search_items(action_state TEXT); INSERT INTO search_tasks VALUES('running');"
        )
    with sqlite3.connect(premium) as c:
        c.executescript(
            'CREATE TABLE premium_search_runs(status TEXT); CREATE TABLE premium_search_results(action_state TEXT);'
        )
    assert prune_registry(
        candidate, now=now, dry_run=False, search_path=search, premium_path=premium
    ) == {'vacancies': 0, 'deferred': 1}
    with sqlite3.connect(search) as c:
        c.execute("UPDATE search_tasks SET status='completed'")
    with sqlite3.connect(premium) as c:
        c.execute("INSERT INTO premium_search_results VALUES('queued')")
    assert prune_registry(
        candidate, now=now, dry_run=False, search_path=search, premium_path=premium
    ) == {'vacancies': 0, 'deferred': 1}
    with sqlite3.connect(premium) as c:
        c.execute("UPDATE premium_search_results SET action_state='idle'")
    assert prune_registry(
        candidate, now=now, dry_run=False, search_path=search, premium_path=premium
    ) == {'vacancies': 1}


def test_automatic_cycle_creates_private_backup_before_pruning(tmp_path):
    candidate = str(tmp_path / 'candidate.sqlite3')
    search = str(tmp_path / 'search.sqlite3')
    registry = VacancyRegistry(candidate)
    PersonalDeliveryStore(candidate)
    registry.ingest(
        vacancy_id='old',
        post_link='https://t.me/jobs/old',
        decision=decision(),
        raw_text='source',
    )
    old = (datetime.now(timezone.utc) - timedelta(days=61)).isoformat()
    with registry._connect() as c:
        c.execute(
            'UPDATE registry_vacancies SET updated_at=?,discovered_at=?', (old, old)
        )
    with sqlite3.connect(search) as c:
        c.executescript(
            'CREATE TABLE search_tasks(status TEXT); CREATE TABLE search_items(action_state TEXT);'
        )
    backup_dir = tmp_path / 'backups'
    assert run_retention_cycle(candidate, search, None, str(backup_dir)) == {
        'vacancies': 1
    }
    backup = backup_dir / 'registry-retention-latest.sqlite3'
    assert backup.stat().st_mode & 0o077 == 0
    with sqlite3.connect(backup) as c:
        assert c.execute('SELECT count(*) FROM registry_analyses').fetchone()[0] == 1
    assert run_retention_cycle(candidate, search, None, str(backup_dir)) == {
        'vacancies': 0
    }


def test_concurrent_write_after_backup_defers_without_pruning(tmp_path):
    candidate = str(tmp_path / 'candidate.sqlite3')
    registry = VacancyRegistry(candidate)
    PersonalDeliveryStore(candidate)
    now = datetime.now(timezone.utc)
    registry.ingest(
        vacancy_id='old',
        post_link='https://t.me/jobs/old',
        decision=decision(),
        raw_text='source',
    )
    old = (now - timedelta(days=61)).isoformat()
    with registry._connect() as c:
        c.execute(
            'UPDATE registry_vacancies SET updated_at=?,discovered_at=?', (old, old)
        )
    with sqlite3.connect(candidate) as monitor:
        version = monitor.execute('PRAGMA data_version').fetchone()[0]
        staged = tmp_path / 'staged.sqlite3'
        staged.write_text('new backup')
        previous = tmp_path / 'previous.sqlite3'
        previous.write_text('previous backup')
        with registry._connect() as c:
            c.execute(
                "UPDATE registry_vacancies SET post_link='https://t.me/jobs/changed' WHERE vacancy_id='old'"
            )
        result = prune_registry(
            candidate,
            now=now,
            dry_run=False,
            _connection=monitor,
            _expected_version=version,
            _backup_stage=(str(staged), str(previous)),
        )
        assert result == {'vacancies': 0, 'deferred': 1}
        assert previous.read_text() == 'previous backup'
    assert registry.get('old').raw_text == 'source'


def test_backup_timeout_does_not_prune(tmp_path, monkeypatch):
    candidate = str(tmp_path / 'candidate.sqlite3')
    search = str(tmp_path / 'search.sqlite3')
    registry = VacancyRegistry(candidate)
    PersonalDeliveryStore(candidate)
    registry.ingest(
        vacancy_id='old',
        post_link='https://t.me/jobs/old',
        decision=decision(),
        raw_text='source',
    )
    old = (datetime.now(timezone.utc) - timedelta(days=61)).isoformat()
    with registry._connect() as c:
        c.execute(
            'UPDATE registry_vacancies SET updated_at=?,discovered_at=?', (old, old)
        )
    with sqlite3.connect(search) as c:
        c.executescript(
            'CREATE TABLE search_tasks(status TEXT); CREATE TABLE search_items(action_state TEXT);'
        )
    clock = iter([0.0, 61.0])
    monkeypatch.setattr(
        'tg_vacancy_bot.registry_retention.time',
        SimpleNamespace(monotonic=lambda: next(clock)),
    )
    with pytest.raises(TimeoutError):
        run_retention_cycle(candidate, search, None, str(tmp_path / 'backups'))
    assert registry.get('old').raw_text == 'source'
    assert not list((tmp_path / 'backups').glob('*.sqlite3'))


def test_cleanup_respects_batch_limit(tmp_path):
    path = str(tmp_path / 'candidate.sqlite3')
    registry = VacancyRegistry(path)
    PersonalDeliveryStore(path)
    now = datetime.now(timezone.utc)
    for index in range(3):
        registry.ingest(
            vacancy_id=f'old-{index}',
            post_link=f'https://t.me/jobs/{index}',
            decision=decision(),
            raw_text='source',
        )
    old = (now - timedelta(days=61)).isoformat()
    with registry._connect() as c:
        c.execute(
            'UPDATE registry_vacancies SET updated_at=?,discovered_at=?', (old, old)
        )
    assert prune_registry(path, now=now, dry_run=False, batch_size=2) == {
        'vacancies': 2
    }
    assert prune_registry(path, now=now, dry_run=False, batch_size=2) == {
        'vacancies': 1
    }
    assert prune_registry(path, now=now, dry_run=False, batch_size=2) == {
        'vacancies': 0
    }


@pytest.mark.parametrize('state', ['pending', 'reserved', 'sending', 'unknown'])
def test_unresolved_delivery_is_never_pruned(tmp_path, state):
    path = str(tmp_path / 'candidate.sqlite3')
    registry = VacancyRegistry(path)
    PersonalDeliveryStore(path)
    now = datetime.now(timezone.utc)
    registry.ingest(
        vacancy_id='old',
        post_link='https://t.me/jobs/old',
        decision=decision(),
        raw_text='source',
    )
    old = (now - timedelta(days=61)).isoformat()
    with registry._connect() as c:
        c.execute(
            'UPDATE registry_vacancies SET updated_at=?,discovered_at=?', (old, old)
        )
        c.execute(
            'INSERT INTO candidate_personal_deliveries VALUES (1,?,?,NULL,?,NULL)',
            ('old', state, now.isoformat()),
        )
    assert prune_registry(path, now=now, dry_run=False) == {'vacancies': 0}
    assert registry.get('old').raw_text == 'source'


def test_missing_delivery_history_fails_closed(tmp_path):
    path = str(tmp_path / 'candidate.sqlite3')
    registry = VacancyRegistry(path)
    registry.ingest(
        vacancy_id='old',
        post_link='https://t.me/jobs/old',
        decision=decision(),
        raw_text='source',
    )
    with pytest.raises(RuntimeError, match='delivery history unavailable'):
        prune_registry(path, dry_run=False)
    assert registry.get('old').raw_text == 'source'
