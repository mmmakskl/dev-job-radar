"""Offline contract tests for the optional Go Sheets projection."""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock
from types import SimpleNamespace

from tg_vacancy_bot import config
from tg_vacancy_bot.llm.schemas import validate_analysis_result
from tg_vacancy_bot.pipeline.processor import VacancyProcessor
from tg_vacancy_bot.pipeline.dedupe_state import JsonlDedupeState
from tg_vacancy_bot.registry import VacancyRegistry
from tg_vacancy_bot.storage import sheets
from tests.test_llm_schemas import valid_payload

POST = 'https://t.me/jobs/912'
WHEN = datetime(2026, 12, 11, tzinfo=timezone.utc)


def _processor(export, notify=None):
    async def analyze(_text):
        return validate_analysis_result(valid_payload())

    return VacancyProcessor(
        keyword_filter=lambda _text: True,
        analyze_text=analyze,
        append_to_sheet=export,
        notify_vacancy=notify,
    )


def test_sheet_failure_cannot_gate_publication_or_success():
    calls = []

    async def export(**_kwargs):
        calls.append('sheet')
        raise TimeoutError('ambiguous result')

    async def notify(**_kwargs):
        calls.append('publish')
        return True

    processor = _processor(export, notify)
    assert asyncio.run(
        processor.process_message('Go role', 'Go role', POST, WHEN, 'jobs')
    )
    assert calls == ['publish', 'sheet']
    assert processor.saved_matches == 1


def test_partial_sheet_result_keeps_registry_and_publication(tmp_path):
    registry = VacancyRegistry(tmp_path / 'registry.sqlite3')

    async def export(**_kwargs):
        return 'uncertain'

    processor = _processor(export, AsyncMock(return_value=True))
    processor.registry = registry
    assert asyncio.run(
        processor.process_message('Go role', 'Go role', POST, WHEN, 'jobs')
    )
    assert registry.get('jobs_912') is not None
    with registry._connect() as connection:
        state = connection.execute(
            "SELECT state FROM registry_projections WHERE vacancy_id=? AND projection=?",
            ('jobs_912', 'go_sheets'),
        ).fetchone()[0]
    assert state == 'uncertain'


def test_queue_full_records_failed_projection_without_retry():
    statuses = []

    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def export(**_kwargs):
            entered.set()
            await release.wait()
            return 'exported'

        processor = _processor(export)
        processor.registry = SimpleNamespace(
            get=lambda _vacancy_id: object(),
            set_projection=lambda vacancy_id, _target, status: statuses.append(
                (vacancy_id, status)
            ),
        )
        processor.start_sheet_projection(maxsize=1)
        processor.queue_sheet_export(vacancy_id='a')
        await entered.wait()
        processor.queue_sheet_export(vacancy_id='b')
        assert not processor.queue_sheet_export(vacancy_id='c')
        release.set()
        await processor.stop_sheet_projection()

    asyncio.run(scenario())
    assert ('c', 'failed') in statuses
    assert ('c', 'exported') not in statuses


def test_restart_does_not_retry_uncertain_sheet_export(tmp_path):
    path = tmp_path / 'dedupe.jsonl'
    first_export = AsyncMock(return_value='uncertain')
    first = _processor(first_export)
    first.dedupe_state = JsonlDedupeState(path, 30)
    assert asyncio.run(first.process_message('Go role', 'Go role', POST, WHEN, 'jobs'))
    second_export = AsyncMock(return_value='exported')
    restarted = _processor(second_export)
    restarted.dedupe_state = JsonlDedupeState(path, 30)
    asyncio.run(restarted.process_message('Go role', 'Go role', POST, WHEN, 'jobs'))
    first_export.assert_awaited_once()
    second_export.assert_not_awaited()


def test_projection_shutdown_deadline_marks_inflight_uncertain():
    statuses = []

    async def scenario():
        entered = asyncio.Event()

        async def export(**_kwargs):
            entered.set()
            await asyncio.Event().wait()

        processor = _processor(export)
        processor.registry = SimpleNamespace(
            get=lambda _vacancy_id: object(),
            set_projection=lambda vacancy_id, _target, status: statuses.append(
                (vacancy_id, status)
            ),
        )
        processor.start_sheet_projection(maxsize=1)
        assert processor.queue_sheet_export(vacancy_id='a')
        await entered.wait()
        await asyncio.wait_for(processor.stop_sheet_projection(timeout=0.01), 0.1)
        assert processor.sheet_queue_depth == 0

    asyncio.run(scenario())
    assert ('a', 'uncertain') in statuses


def test_uncertain_export_is_one_application_attempt(monkeypatch):
    attempts = []

    def export(**_kwargs):
        attempts.append(1)
        raise ConnectionError('response lost after write')

    monkeypatch.setattr(sheets, '_export_to_sheets_sync', export)
    monkeypatch.setattr(config, 'GOOGLE_SHEET_URL', 'https://example.invalid/sheet')
    result = asyncio.run(
        sheets.export_to_google_sheet_once(
            vacancy_id='jobs_912',
            post_link=POST,
            channel_name='jobs',
            data=validate_analysis_result(valid_payload()),
            raw_text='Go role',
            published_at=WHEN,
        )
    )
    assert result == 'uncertain'
    assert attempts == [1]


def test_projection_queue_is_bounded_ordered_and_drained():
    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()
        sent = []

        async def export(**kwargs):
            sent.append(kwargs['vacancy_id'])
            entered.set()
            await release.wait()
            return 'exported'

        processor = _processor(export)
        processor.start_sheet_projection(maxsize=1)
        assert processor.queue_sheet_export(vacancy_id='a')
        await entered.wait()
        assert processor.queue_sheet_export(vacancy_id='b')
        assert not processor.queue_sheet_export(vacancy_id='c')
        release.set()
        await processor.stop_sheet_projection()
        assert sent == ['a', 'b']
        assert processor.sheet_queue_depth == 0

    asyncio.run(scenario())


def test_queued_sheet_latency_is_below_synthetic_inline_export():
    async def scenario():
        release = asyncio.Event()

        async def export(**_kwargs):
            await release.wait()
            return 'exported'

        processor = _processor(export, AsyncMock(return_value=True))
        processor.start_sheet_projection(maxsize=2)
        done = await asyncio.wait_for(
            processor.process_message('Go role', 'Go role', POST, WHEN, 'jobs'),
            timeout=0.25,
        )
        assert done
        assert processor.sheet_queue_depth <= 1
        release.set()
        await processor.stop_sheet_projection()

    asyncio.run(scenario())


def test_history_continues_processing_while_sheet_export_is_stalled(
    tmp_path, monkeypatch
):
    import importlib

    monkeypatch.setattr(config, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(config, 'STATE_FILE_PATH', str(tmp_path / 'state.jsonl'))
    monkeypatch.setattr(
        config, 'CANDIDATE_BOT_DB_PATH', str(tmp_path / 'registry.sqlite')
    )
    monkeypatch.setattr(
        config, 'VACANCY_GROUPS_DB_PATH', str(tmp_path / 'groups.sqlite')
    )
    monkeypatch.setattr(config, 'TARGET_CHANNELS', ['jobs'])
    monkeypatch.setattr(config, 'validate_required_settings', lambda **kwargs: None)
    history = importlib.import_module('scripts.parse_history')
    release = None
    entered = None
    second_analyzed = None
    seen = []

    class Client:
        start = AsyncMock()
        get_dialogs = AsyncMock()
        get_me = AsyncMock()

        async def iter_messages(self, *_args, **_kwargs):
            for number in (1, 2):
                yield SimpleNamespace(id=number, text=f'Go role {number}', date=WHEN)

    async def stalled_export(**_kwargs):
        entered.set()
        await release.wait()
        return True

    async def analyze(text):
        seen.append(text)
        if len(seen) == 2:
            second_analyzed.set()
            release.set()
        return validate_analysis_result(valid_payload())

    monkeypatch.setattr(history, 'get_client', lambda: Client())
    monkeypatch.setattr(history, 'get_existing_links', AsyncMock(return_value=set()))
    monkeypatch.setattr(history, 'append_to_google_sheet', stalled_export)
    monkeypatch.setattr(history, 'analyze_ingestion_text', analyze)
    monkeypatch.setattr(history, 'universal_prefilter', lambda _text: True)
    monkeypatch.setattr(history, 'build_candidate_notifier', lambda: None)
    monkeypatch.setattr(
        history, 'get_message_link', lambda message: f'https://t.me/jobs/{message.id}'
    )
    monkeypatch.setattr(history, 'get_message_channel_name', lambda message: 'jobs')

    async def scenario():
        nonlocal release, entered, second_analyzed
        release = asyncio.Event()
        entered = asyncio.Event()
        second_analyzed = asyncio.Event()
        task = asyncio.create_task(history.parse_history(since=WHEN))
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            try:
                await asyncio.wait_for(second_analyzed.wait(), timeout=1)
            except asyncio.TimeoutError:
                pass
            processed = list(seen)
        finally:
            release.set()
        return processed, await asyncio.wait_for(task, timeout=2)

    processed, result = asyncio.run(scenario())
    assert processed == ['Go role 1', 'Go role 2']
    assert result['received'] == 2


def test_history_continues_when_legacy_sheets_read_fails(tmp_path, monkeypatch):
    import importlib

    monkeypatch.setattr(config, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(config, 'STATE_FILE_PATH', str(tmp_path / 'state.jsonl'))
    monkeypatch.setattr(
        config, 'CANDIDATE_BOT_DB_PATH', str(tmp_path / 'registry.sqlite')
    )
    monkeypatch.setattr(
        config, 'VACANCY_GROUPS_DB_PATH', str(tmp_path / 'groups.sqlite')
    )
    monkeypatch.setattr(config, 'validate_required_settings', lambda **kwargs: None)
    history = importlib.import_module('scripts.parse_history')
    telegram = SimpleNamespace(start=AsyncMock())
    monkeypatch.setattr(history, 'get_client', lambda: telegram)
    monkeypatch.setattr(
        history, 'get_existing_links', AsyncMock(side_effect=TimeoutError())
    )
    monkeypatch.setattr(history, 'build_candidate_notifier', lambda: None)
    collected = []

    async def collect(_telegram, _processor, _since, _until):
        collected.append('processed')
        return {'received': 1}

    monkeypatch.setattr(history, '_parse_history_messages', collect)
    assert asyncio.run(history.parse_history()) == {'received': 1}
    assert collected == ['processed']
