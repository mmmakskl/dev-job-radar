"""Concurrent old workers cannot replace a v8 registry decision."""

from dataclasses import replace
import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from scripts import reanalyze_ai_history as backfill
from tests.test_registry import decision
from tg_vacancy_bot.registry import VacancyRegistry
from tg_vacancy_bot.telegram.candidate_delivery_worker import PersonalDeliveryStore


def test_old_writer_cannot_overwrite_newer_analysis(tmp_path):
    registry = VacancyRegistry(str(tmp_path / 'candidate.sqlite3'))
    registry.candidates.create_profile(
        1,
        name='Backend',
        direction_id='development',
        specialization_id='backend',
        role_id='backend_developer',
        preferences={'profile_contract': 'catalog-v3'},
    )
    newer = replace(decision(), prompt_version='catalog-classifier.v8')
    older = replace(decision(), prompt_version='catalog-classifier.v7')
    first = registry.ingest(
        vacancy_id='job_1',
        post_link='https://t.me/jobs/1',
        raw_text='Original AI vacancy',
        decision=newer,
    )
    replay = registry.ingest(
        vacancy_id='job_1',
        post_link='https://t.me/jobs/1',
        raw_text='Original AI vacancy',
        decision=older,
    )
    assert replay.analysis_id == first.analysis_id
    assert replay.prompt_version == 'catalog-classifier.v8'
    assert replay.eligible_at is not None
    assert [m.vacancy_id for m in registry.list_personal_matches(1)] == ['job_1']
    changed = registry.ingest(
        vacancy_id='job_1',
        post_link='https://t.me/jobs/1',
        raw_text='Changed AI vacancy',
        decision=older,
    )
    assert changed.analysis_id == first.analysis_id
    assert changed.prompt_version == 'catalog-classifier.v8'
    assert changed.eligible_at is None
    assert registry.list_personal_matches(1) == []
    stale = registry.ingest(
        vacancy_id='job_1',
        post_link='https://t.me/jobs/1',
        raw_text='Original AI vacancy',
        decision=newer,
    )
    assert stale.eligible_at is None
    assert registry.list_personal_matches(1) == []
    with registry._connect() as db:
        deferred = db.execute('SELECT * FROM registry_deferred_reanalysis').fetchone()
    assert deferred['raw_text'] == 'Changed AI vacancy'
    recovered = registry.ingest(
        vacancy_id='job_1',
        post_link='https://t.me/jobs/1',
        raw_text='Changed AI vacancy',
        decision=newer,
    )
    assert recovered.analysis_id != first.analysis_id
    assert recovered.eligible_at is not None
    assert [m.vacancy_id for m in registry.list_personal_matches(1)] == ['job_1']
    with registry._connect() as db:
        assert (
            db.execute('SELECT COUNT(*) FROM registry_deferred_reanalysis').fetchone()[
                0
            ]
            == 0
        )


def test_deferred_source_survives_restart_and_can_be_reanalyzed(tmp_path, monkeypatch):
    path = str(tmp_path / 'candidate.sqlite3')
    registry = VacancyRegistry(path)
    newer = replace(decision(), prompt_version='catalog-classifier.v8')
    older = replace(decision(), prompt_version='catalog-classifier.v7')
    registry.ingest(
        vacancy_id='job',
        post_link='https://t.me/jobs/1',
        raw_text='old',
        decision=newer,
    )
    delivery = PersonalDeliveryStore(path)
    with delivery.connect() as db:
        db.execute(
            'INSERT INTO candidate_personal_deliveries VALUES (?,?,?,?,?,?)',
            (1, 'job', 'sent', 'old-token', datetime.now(timezone.utc).isoformat(), 42),
        )
    registry.ingest(
        vacancy_id='job',
        post_link='https://t.me/jobs/1',
        raw_text='changed',
        decision=older,
        source_type='premium',
        external_id='external',
        channel_name='Jobs',
    )
    reopened = VacancyRegistry(path)
    pending = backfill.candidates(path, 10)
    assert len(pending) == 1
    assert (
        pending[0]['raw_text'],
        pending[0]['source_type'],
        pending[0]['external_id'],
        pending[0]['channel_name'],
    ) == ('changed', 'premium', 'external', 'Jobs')
    monkeypatch.setattr(backfill, 'AI_ENGINEERING_ENABLED', True)
    monkeypatch.setattr(
        backfill, 'analyze_universal_text', AsyncMock(return_value=newer)
    )
    assert asyncio.run(backfill.run_batch(path, 10)) == 1
    assert reopened.get('job').raw_text == 'changed'
    assert reopened.get('job').eligible_at is not None
    _, claimed = delivery.reserve(1, ('job',), datetime.now(timezone.utc))
    assert not claimed
    with reopened._connect() as db:
        assert (
            db.execute('SELECT COUNT(*) FROM registry_deferred_reanalysis').fetchone()[
                0
            ]
            == 0
        )


def test_conflicting_texts_are_preserved_and_require_manual_resolution(
    tmp_path, monkeypatch
):
    path = str(tmp_path / 'candidate.sqlite3')
    registry = VacancyRegistry(path)
    newer = replace(decision(), prompt_version='catalog-classifier.v8')
    older = replace(decision(), prompt_version='catalog-classifier.v7')
    kwargs = {'vacancy_id': 'job', 'post_link': 'https://t.me/jobs/1'}
    registry.ingest(**kwargs, raw_text='A', decision=newer)
    registry.ingest(**kwargs, raw_text='B', decision=older, channel_name='source B')
    registry.ingest(**kwargs, raw_text='C', decision=newer, channel_name='source C')
    assert registry.get('job').eligible_at is None
    registry.ingest(**kwargs, raw_text='B', decision=newer)
    assert registry.get('job').eligible_at is None
    reopened = VacancyRegistry(path)
    with reopened._connect() as db:
        pending = db.execute(
            'SELECT raw_text,channel_name FROM registry_deferred_reanalysis'
        ).fetchone()
        conflict = db.execute(
            'SELECT raw_text,channel_name FROM registry_deferred_conflicts'
        ).fetchone()
    assert (pending['raw_text'], pending['channel_name']) == ('B', 'source B')
    assert (conflict['raw_text'], conflict['channel_name']) == ('C', 'source C')
    assert backfill.candidates(path, 10) == []
    summary = backfill.conflict_summary(path)
    assert summary == [
        {
            'review_key': backfill._review_key('job'),
            'text_hashes': sorted(
                [backfill._review_key('B'), backfill._review_key('C')]
            ),
        }
    ]
    with pytest.raises(ValueError):
        backfill.resolve_conflict(
            path, summary[0]['review_key'], backfill._review_key('wrong')
        )
    assert reopened.get('job').eligible_at is None
    backfill.resolve_conflict(path, summary[0]['review_key'], backfill._review_key('C'))
    assert backfill.conflict_summary(path) == []
    assert backfill.candidates(path, 10)[0]['raw_text'] == 'C'
    monkeypatch.setattr(backfill, 'AI_ENGINEERING_ENABLED', True)
    monkeypatch.setattr(
        backfill, 'analyze_universal_text', AsyncMock(return_value=newer)
    )
    assert asyncio.run(backfill.run_batch(path, 10)) == 1
    assert reopened.get('job').raw_text == 'C'
    assert reopened.get('job').eligible_at is not None
    with reopened._connect() as db:
        assert {
            row['raw_text']
            for row in db.execute('SELECT raw_text FROM registry_resolved_conflicts')
        } == {'B', 'C'}
