import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from scripts import reanalyze_ai_history as backfill
from tests.test_registry import decision
from tg_vacancy_bot.registry import VacancyRegistry


def test_batch_limits_window_and_resumes_without_repeating(tmp_path, monkeypatch):
    monkeypatch.setattr(backfill, 'AI_ENGINEERING_ENABLED', True)
    path = str(tmp_path / 'candidate.sqlite3')
    registry = VacancyRegistry(path)
    now = datetime.now(timezone.utc)
    for name, days, text in (
        ('recent', 1, 'AI engineer builds LLM systems'),
        ('old', 61, 'AI engineer builds LLM systems'),
        ('unrelated', 1, 'A backend role'),
        ('empty', 1, ''),
    ):
        registry.ingest(
            vacancy_id=name,
            post_link=f'https://t.me/jobs/{name}',
            published_at=now - timedelta(days=days),
            raw_text=text,
            decision=replace(decision(), prompt_version='older'),
        )
    assert [row['vacancy_id'] for row in backfill.candidates(path, 10)] == ['recent']
    analyze = AsyncMock(return_value=decision())
    monkeypatch.setattr(backfill, 'analyze_universal_text', analyze)
    assert asyncio.run(backfill.run_batch(path, 10)) == 1
    assert asyncio.run(backfill.run_batch(path, 10)) == 0
    assert analyze.await_count == 1


def test_apply_requires_paused_delivery_and_stopped_workers(tmp_path, monkeypatch):
    monkeypatch.setattr(backfill.config, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr('sys.argv', ['reanalyze', '--candidate-db', 'x', '--apply'])
    with pytest.raises(SystemExit):
        backfill.main()
    monkeypatch.setattr(
        'sys.argv',
        ['reanalyze', '--candidate-db', 'x', '--apply', '--workers-stopped'],
    )
    with pytest.raises(SystemExit):
        backfill.main()


def test_unconfirmed_result_preserves_previous_analysis(tmp_path, monkeypatch):
    monkeypatch.setattr(backfill, 'AI_ENGINEERING_ENABLED', True)
    path = str(tmp_path / 'candidate.sqlite3')
    registry = VacancyRegistry(path)
    entry = registry.ingest(
        vacancy_id='recent',
        post_link='https://t.me/jobs/recent',
        published_at=datetime.now(timezone.utc),
        raw_text='AI engineer builds LLM systems',
        decision=replace(decision(), prompt_version='older'),
    )
    monkeypatch.setattr(
        backfill,
        'analyze_universal_text',
        AsyncMock(return_value=replace(decision(), needs_review=True)),
    )
    with pytest.raises(RuntimeError, match='previous analysis retained'):
        asyncio.run(backfill.run_batch(path, 10))
    assert registry.get('recent').analysis_id == entry.analysis_id
    assert (
        backfill.candidates(path, 10, frozenset({backfill._review_key('recent')})) == []
    )


def test_bridge_reanalysis_cannot_apply_even_if_workers_are_stopped(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(backfill, 'AI_ENGINEERING_ENABLED', False)
    monkeypatch.setattr(backfill.config, 'DATA_DIR', str(tmp_path))
    (tmp_path / 'candidate-delivery.hold').touch()
    monkeypatch.setattr(
        'sys.argv', ['reanalyze', '--candidate-db', 'x', '--apply', '--workers-stopped']
    )
    with pytest.raises(SystemExit):
        backfill.main()
    with pytest.raises(RuntimeError, match='must be enabled'):
        asyncio.run(backfill.run_batch('x', 1))


@pytest.mark.parametrize(
    'text', ['Инженер ИСКУССТВЕННОГО ИНТЕЛЛЕКТА', 'Машинное обучение', 'RAG агент']
)
def test_multilingual_ai_evidence(text):
    assert backfill._ai_evidence(text)
