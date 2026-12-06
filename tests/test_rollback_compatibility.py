import importlib.util
import sqlite3
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'check_ai_rollback.py'
spec = importlib.util.spec_from_file_location('check_ai_rollback', SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_empty_or_old_database_is_compatible(tmp_path):
    path = tmp_path / 'candidate.sqlite3'
    assert module.compatible(path)
    with sqlite3.connect(path) as db:
        db.execute('PRAGMA user_version = 5')
    assert module.compatible(path)


def test_migrated_database_is_not_compatible(tmp_path):
    path = tmp_path / 'candidate.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('PRAGMA user_version = 6')
    assert not module.compatible(path)


def test_v8_analysis_blocks_rollback_even_before_profile_migration(tmp_path):
    path = tmp_path / 'candidate.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE registry_analyses (prompt_version TEXT NOT NULL)')
        db.execute("INSERT INTO registry_analyses VALUES ('catalog-classifier.v8')")
    assert not module.compatible(path)


def test_unreadable_database_fails_closed(tmp_path):
    path = tmp_path / 'candidate.sqlite3'
    path.write_text('not a database')
    assert not module.compatible(path)


def test_new_role_blocks_rollback_even_if_version_is_old(tmp_path):
    path = tmp_path / 'candidate.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE candidate_profiles (direction_id TEXT, role_id TEXT)')
        db.execute(
            "INSERT INTO candidate_profiles VALUES ('ai_engineering', 'ai_engineer')"
        )
    assert not module.compatible(path)


def test_failed_rollback_guard_never_tags_or_starts_previous_image(tmp_path):
    deploy = (SCRIPT.parent / 'deploy.sh').read_text()
    rollback = deploy[deploy.index('rollback() {') : deploy.index('trap rollback EXIT')]
    log = tmp_path / 'calls'
    mock = tmp_path / 'docker'
    mock.write_text(
        '#!/bin/sh\n'
        f"printf '%s\\n' \"$*\" >> '{log}'\n"
        'case "$*" in *"compose run"*|"run --rm --entrypoint"*) exit 1;; esac\n'
        'exit 0\n'
    )
    mock.chmod(0o755)
    script = (
        f'PATH="{tmp_path}:$PATH"\n'
        'build_context=""\nservices_changed=1\n'
        'PREVIOUS_IMAGE=previous\nIMAGE_NAME=latest\n'
        f'{rollback}\nfalse\nrollback\n'
    )
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    calls = log.read_text().splitlines()
    assert result.returncode != 0
    assert any('stop bot admin candidate-bot' in call for call in calls)
    assert any('compose run' in call for call in calls)
    assert not any(call.startswith('tag ') or ' up ' in call for call in calls)


def test_compatible_previous_image_does_not_require_old_database(tmp_path):
    deploy = (SCRIPT.parent / 'deploy.sh').read_text()
    rollback = deploy[deploy.index('rollback() {') : deploy.index('trap rollback EXIT')]
    log = tmp_path / 'calls'
    mock = tmp_path / 'docker'
    mock.write_text('#!/bin/sh\n' f"printf '%s\\n' \"$*\" >> '{log}'\n" 'exit 0\n')
    mock.chmod(0o755)
    script = (
        f'PATH="{tmp_path}:$PATH"\n'
        'build_context=""\nservices_changed=1\n'
        'PREVIOUS_IMAGE=previous\nIMAGE_NAME=latest\n'
        f'{rollback}\nfalse\nrollback\n'
    )
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
    calls = log.read_text().splitlines()
    assert result.returncode != 0  # The original deploy failure is preserved.
    assert not any('compose run' in call for call in calls)
    assert any(call.startswith('tag ') for call in calls)
    assert any(' up ' in f' {call} ' for call in calls)


@pytest.mark.parametrize('stop_fails', [False, True])
def test_deploy_stops_previous_writers_before_starting_new_image(tmp_path, stop_fails):
    deploy = (SCRIPT.parent / 'deploy.sh').read_text()
    start = deploy.index('services_changed=1\necho "Stopping previous')
    end = deploy.index('\ncontainer_id=""', start)
    segment = deploy[start:end]
    log = tmp_path / 'calls'
    mock = tmp_path / 'docker'
    mock.write_text(
        '#!/bin/sh\n'
        f"printf '%s\\n' \"$*\" >> '{log}'\n"
        + ('case "$*" in *" stop "*) exit 1;; esac\n' if stop_fails else '')
        + 'exit 0\n'
    )
    mock.chmod(0o755)
    result = subprocess.run(
        ['bash', '-c', f'PATH="{tmp_path}:$PATH"\n{segment}'],
        capture_output=True,
        text=True,
    )
    calls = log.read_text().splitlines()
    assert 'stop bot admin candidate-bot' in calls[0]
    if stop_fails:
        assert result.returncode != 0
        assert not any(' up ' in f' {call} ' for call in calls)
    else:
        assert result.returncode == 0
        assert 'up -d --no-build' in calls[1]
