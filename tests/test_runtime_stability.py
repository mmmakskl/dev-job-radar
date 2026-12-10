"""Offline failure-path checks for runtime supervision and collector overload."""

import asyncio
import importlib
import sys
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


def test_history_hold_waits_for_existing_delivery(tmp_path, monkeypatch):
    from scripts import parse_history as history
    from tg_vacancy_bot.telegram.delivery_gate import (
        RecoveryInProgress,
        delivery_permission,
        recovery_session,
    )

    monkeypatch.setattr(history.config, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(sys, 'argv', ['parse_history.py', '--hold-delivery'])
    monkeypatch.delenv('ADMIN_HISTORY_RESTART', raising=False)
    monkeypatch.delenv('ADMIN_ACTION_ID', raising=False)
    monkeypatch.setattr(history, 'client', None)

    async def check_lease(*args, **kwargs):
        with pytest.raises(RecoveryInProgress):
            with recovery_session(
                tmp_path / 'candidate-delivery.hold', exclusive=False
            ):
                pass
        return {}

    processed = AsyncMock(side_effect=check_lease)
    monkeypatch.setattr(history, 'parse_history', processed)

    async def scenario():
        hold = tmp_path / 'candidate-delivery.hold'
        async with delivery_permission(hold) as allowed:
            assert allowed
            task = asyncio.create_task(history.main())
            await asyncio.sleep(0.05)
            assert not task.done()
            processed.assert_not_awaited()
        await asyncio.wait_for(task, timeout=1)
        assert hold.exists()
        processed.assert_awaited_once()

    asyncio.run(scenario())


def test_history_repeated_cancellation_waits_for_hold_install(tmp_path, monkeypatch):
    from scripts import parse_history as history

    monkeypatch.setattr(history.config, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(sys, 'argv', ['parse_history.py', '--hold-delivery'])
    monkeypatch.delenv('ADMIN_HISTORY_RESTART', raising=False)
    monkeypatch.delenv('ADMIN_ACTION_ID', raising=False)
    entered, release = Event(), Event()

    def set_hold(path):
        entered.set()
        release.wait(timeout=2)
        path.touch()

    monkeypatch.setattr(history, 'set_delivery_hold', set_hold)

    async def scenario():
        task = asyncio.create_task(history.main())
        assert await asyncio.to_thread(entered.wait, 1)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0.01)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (tmp_path / 'candidate-delivery.hold').exists()

    asyncio.run(scenario())


def _live_module(tmp_path, monkeypatch):
    import telethon

    from tg_vacancy_bot import config

    monkeypatch.setattr(config, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(config, 'SESSION_NAME', str(tmp_path / 'test-session'))
    monkeypatch.setattr(config, 'STATE_FILE_PATH', str(tmp_path / 'state.jsonl'))
    monkeypatch.setattr(
        config, 'CANDIDATE_BOT_DB_PATH', str(tmp_path / 'candidate.sqlite3')
    )
    monkeypatch.setattr(
        config, 'VACANCY_GROUPS_DB_PATH', str(tmp_path / 'groups.sqlite3')
    )
    monkeypatch.setattr(telethon, 'TelegramClient', lambda *args, **kwargs: object())
    live = importlib.import_module('scripts.run_live')
    monkeypatch.setattr(live, 'queue_overflow_event', asyncio.Event())
    monkeypatch.setattr(live, 'recovery_failure_event', asyncio.Event())
    return live


def test_live_queue_overflow_fails_closed_without_processing_dropped_job(
    tmp_path, monkeypatch
) -> None:
    live = _live_module(tmp_path, monkeypatch)
    queue = asyncio.Queue(maxsize=1)
    metrics = []
    monkeypatch.setattr(live, 'message_queue', queue)
    monkeypatch.setattr(live, 'accepting_messages', True)
    monkeypatch.setattr(live, 'alert_dispatcher', None)
    monkeypatch.setattr(
        live, 'processor', SimpleNamespace(_metric=lambda *args: metrics.append(args))
    )
    monkeypatch.setattr(live, 'get_event_message_link', lambda event: event.link)
    monkeypatch.setattr(live, 'get_event_channel_name', lambda event: 'jobs')

    def event(link):
        return SimpleNamespace(
            link=link,
            message=SimpleNamespace(text='vacancy', date=datetime.now(timezone.utc)),
            raw_text='vacancy',
        )

    async def scenario():
        live.queue_overflow_event = asyncio.Event()
        await live.handle_new_message(event('https://t.me/jobs/1'))
        await live.handle_new_message(event('https://t.me/jobs/2'))
        await live.handle_new_message(event('https://t.me/jobs/3'))
        assert live.queue_overflow_event.is_set()
        assert live.accepting_messages is False
        assert queue.qsize() == 1
        assert queue.get_nowait().post_link == 'https://t.me/jobs/1'

    asyncio.run(scenario())
    assert any(item[-1] == 'live_queue_full' for item in metrics)
    marker = Path(tmp_path) / 'admin' / 'live-backfill-required'
    assert marker.exists()
    with pytest.raises(RuntimeError, match='backfill'):
        live.ensure_backfill_clear()


def test_repeated_cancel_waits_for_overflow_marker_before_signalling(
    tmp_path, monkeypatch
) -> None:
    live = _live_module(tmp_path, monkeypatch)
    queue = asyncio.Queue(maxsize=1)
    queue.put_nowait(SimpleNamespace(post_link='https://t.me/jobs/1'))
    monkeypatch.setattr(live, 'message_queue', queue)
    monkeypatch.setattr(live, 'accepting_messages', True)
    monkeypatch.setattr(live, 'inflight_links', set())
    monkeypatch.setattr(live, 'source_targets', ['jobs'])
    monkeypatch.setattr(live, 'get_event_message_link', lambda event: event.link)
    monkeypatch.setattr(live, 'get_event_channel_name', lambda event: 'jobs')
    entered, release = Event(), Event()

    def persist(*args, **kwargs):
        entered.set()
        release.wait(timeout=2)

    monkeypatch.setattr(live, 'mark_backfill_required', persist)
    event = SimpleNamespace(
        link='https://t.me/jobs/2',
        message=SimpleNamespace(text='vacancy', date=datetime.now(timezone.utc)),
        raw_text='vacancy',
    )

    async def scenario():
        task = asyncio.create_task(live.handle_new_message(event))
        assert await asyncio.to_thread(entered.wait, 1)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0.01)
        assert not task.done()
        assert not live.queue_overflow_event.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert live.queue_overflow_event.is_set()

    asyncio.run(scenario())


@pytest.mark.parametrize('failed_task', ['delivery', 'heartbeat'])
def test_candidate_critical_task_failure_stops_runtime_and_marks_unready(
    tmp_path, monkeypatch, failed_task
) -> None:
    from scripts import run_candidate_bot as runner

    monkeypatch.setattr(runner.config, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(
        runner.config, 'CANDIDATE_BOT_DB_PATH', str(tmp_path / 'candidate.sqlite3')
    )
    monkeypatch.setattr(runner.config, 'validate_candidate_bot_settings', lambda: None)
    monkeypatch.setattr(runner, 'install_shutdown_signal_handlers', lambda event: None)
    api = SimpleNamespace(delete_webhook=AsyncMock())
    monkeypatch.setattr(runner, 'TelegramBotApi', lambda token: api)
    monkeypatch.setattr(runner, 'CandidateStore', lambda path: object())
    monkeypatch.setattr(runner, 'VacancyRegistry', lambda path: object())
    monkeypatch.setattr(runner, 'PersonalDeliveryStore', lambda path: object())
    monkeypatch.setattr(runner, 'SearchStore', lambda path: object())
    monkeypatch.setattr(runner, 'CandidateSearch', lambda *args, **kwargs: object())
    monkeypatch.setattr(
        runner,
        'CandidateBot',
        lambda *args, **kwargs: SimpleNamespace(run=lambda event: event.wait()),
    )

    async def critical_task(event):
        if failed_task == 'delivery':
            raise RuntimeError('synthetic delivery failure')
        await event.wait()

    async def heartbeat(path, event):
        if failed_task == 'heartbeat':
            raise RuntimeError('synthetic heartbeat failure')
        await event.wait()

    monkeypatch.setattr(
        runner,
        'CandidateDeliveryWorker',
        lambda *args, **kwargs: SimpleNamespace(run=critical_task),
    )
    monkeypatch.setattr(runner, 'publish_heartbeat', heartbeat)
    monkeypatch.setattr(runner, 'run_retention', lambda event: event.wait())
    statuses = []
    monkeypatch.setattr(
        runner, 'write_heartbeat', lambda path, status: statuses.append(status)
    )

    with pytest.raises(RuntimeError, match=f'synthetic {failed_task} failure'):
        asyncio.run(asyncio.wait_for(runner.main(), timeout=0.2))
    assert statuses[-1] == 'stopped'


def test_sheets_startup_failure_continues_collector_degraded(
    tmp_path, monkeypatch
) -> None:
    live = _live_module(tmp_path, monkeypatch)
    monkeypatch.setattr(
        live,
        'get_existing_links',
        AsyncMock(side_effect=TimeoutError('synthetic timeout')),
    )
    state = SimpleNamespace(exported_links=set())
    statuses = []
    telemetry = SimpleNamespace(
        heartbeat=lambda **kwargs: statuses.append(kwargs),
        record=lambda *args, **kwargs: None,
    )

    asyncio.run(live.load_legacy_links_or_fail(state, telemetry))
    assert state.exported_links == set()
    assert statuses[-1]['status'] == 'degraded'


def test_incomplete_processing_stops_live_runtime_and_places_hold(
    tmp_path, monkeypatch
) -> None:
    live = _live_module(tmp_path, monkeypatch)
    monkeypatch.setattr(
        live, 'wait_for_disconnect_or_shutdown', lambda client, event: event.wait()
    )
    statuses = []
    telemetry = SimpleNamespace(heartbeat=lambda **kwargs: statuses.append(kwargs))

    async def scenario():
        live.queue_overflow_event = asyncio.Event()
        live.recovery_failure_event = asyncio.Event()
        live.recovery_failure_event.set()
        with pytest.raises(RuntimeError, match='backfill'):
            await asyncio.wait_for(
                live.wait_live_runtime(asyncio.Event(), [], telemetry), timeout=1
            )

    asyncio.run(scenario())
    assert live._delivery_hold().exists()
    assert statuses[-1]['status'] == 'degraded'


def test_live_worker_failure_stops_collector(tmp_path, monkeypatch) -> None:
    live = _live_module(tmp_path, monkeypatch)
    monkeypatch.setattr(
        live,
        'wait_for_disconnect_or_shutdown',
        lambda client, event: event.wait(),
    )
    statuses = []
    telemetry = SimpleNamespace(heartbeat=lambda **kwargs: statuses.append(kwargs))

    async def scenario():
        live.queue_overflow_event = asyncio.Event()

        async def broken_worker():
            raise RuntimeError('synthetic worker failure')

        task = asyncio.create_task(broken_worker(), name='live-worker-test')
        await live.wait_live_runtime(asyncio.Event(), [task], telemetry)

    with pytest.raises(RuntimeError, match='synthetic worker failure'):
        asyncio.run(asyncio.wait_for(scenario(), timeout=0.2))
    assert statuses[-1]['status'] == 'degraded'


def test_candidate_heartbeat_cancellation_waits_for_inflight_write(
    tmp_path, monkeypatch
) -> None:
    from scripts import run_candidate_bot as runner

    started = Event()
    release = Event()

    def slow_write(_path, _status):
        started.set()
        release.wait(timeout=2)

    monkeypatch.setattr(runner, 'write_heartbeat', slow_write)

    async def scenario():
        task = asyncio.create_task(
            runner.publish_heartbeat(tmp_path / 'heartbeat', asyncio.Event())
        )
        await asyncio.to_thread(started.wait, 1)
        task.cancel()
        try:
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
