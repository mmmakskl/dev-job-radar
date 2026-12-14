"""Offline contracts for a bounded, same-session overflow replay."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from tg_vacancy_bot.llm.universal import AnalysisUnavailable
from tg_vacancy_bot.pipeline.dedupe_state import JsonlDedupeState
from tg_vacancy_bot.pipeline.processor import ProcessingIncomplete, VacancyProcessor
from tests.test_llm_schemas import valid_payload
from tg_vacancy_bot.llm.schemas import validate_analysis_result
from tests.test_runtime_stability import _live_module


def test_mistral_cooldown_wait_can_be_interrupted(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)

    async def scenario():
        shutdown = asyncio.Event()
        waiting = asyncio.create_task(live._wait_for_mistral_cooldown(shutdown, 60))
        await asyncio.sleep(0)
        shutdown.set()
        assert await waiting is True
        assert await live._wait_for_mistral_cooldown(asyncio.Event(), 0.001) is False

    asyncio.run(scenario())


def test_main_lease_blocks_delivery_after_cancel(tmp_path, monkeypatch):
    from tg_vacancy_bot.telegram.delivery_gate import delivery_permission

    live = _live_module(tmp_path, monkeypatch)
    monkeypatch.setattr(live.config, 'MONITORING_ENABLED', True)
    live.arm_live_guard(datetime.now(timezone.utc), ['jobs'])
    entered = asyncio.Event()

    async def run_until_cancelled(**_kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(live, '_run_main', run_until_cancelled)

    async def scenario():
        running = asyncio.create_task(live.main())
        await entered.wait()
        assert live._delivery_hold().exists()
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        live._delivery_hold().unlink()
        async with delivery_permission(live._delivery_hold()) as allowed:
            assert not allowed

    asyncio.run(scenario())


def _message(number: int, date: datetime):
    return SimpleNamespace(id=number, text=f'Go vacancy {number}', date=date)


class HistoryClient:
    def __init__(self, messages):
        self.messages = messages
        self.scanned = []

    async def iter_messages(self, source, **kwargs):
        self.scanned.append(source)
        for message in self.messages:
            yield message


def test_guard_adds_new_source_durably_without_forgetting_old(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    at = datetime(2026, 12, 10, tzinfo=timezone.utc)
    live.arm_live_guard(at, ['old'])
    live.arm_live_guard(at + timedelta(days=1), ['old', 'new'])
    guard = json.loads(live._live_guard().read_text())
    assert set(guard['sources']) == {live._replay_key('old'), live._replay_key('new')}
    assert datetime.fromisoformat(guard['since']) == at
    with pytest.raises(Exception, match='source_set_changed'):
        live.arm_live_guard(at, ['new'])


def test_overflow_marker_records_bounded_replay_start_without_post_text(
    tmp_path, monkeypatch
) -> None:
    live = _live_module(tmp_path, monkeypatch)
    published = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    live.mark_backfill_required(published)
    marker = json.loads((tmp_path / 'admin' / 'live-backfill-required').read_text())
    assert datetime.fromisoformat(marker['since']) <= published
    assert 'Go vacancy' not in str(marker)
    with pytest.raises(RuntimeError, match='backfill'):
        live.ensure_backfill_clear()


def test_replay_waits_for_mistral_cooldown_and_rechecks_full_interval(
    tmp_path, monkeypatch
):
    live = _live_module(tmp_path, monkeypatch)
    replay_times = []

    async def replay(*args, **kwargs):
        replay_times.append(args[3])
        if len(replay_times) == 1:
            raise ProcessingIncomplete('api_RateLimitError', retry_after_seconds=60)
        return {'scanned': 1, 'processed': 1, 'sources': 1}

    telegram = SimpleNamespace(add_event_handler=Mock())
    telemetry = SimpleNamespace(heartbeat=Mock())
    monkeypatch.setattr(live, 'replay_overflow_history', replay)
    wait = AsyncMock(return_value=False)
    monkeypatch.setattr(live, '_wait_for_mistral_retry', wait)

    report = asyncio.run(
        live.attach_listener_and_replay(
            telegram,
            ['jobs'],
            datetime(2026, 12, 10, 12, tzinfo=timezone.utc),
            SimpleNamespace(),
            max_messages=10,
            deadline_seconds=10,
            telemetry=telemetry,
            shutdown_event=asyncio.Event(),
        )
    )

    assert report == {'scanned': 1, 'processed': 1, 'sources': 1}
    assert len(replay_times) == 2
    assert replay_times[1] >= replay_times[0]
    telegram.add_event_handler.assert_called_once()
    wait.assert_awaited_once()


def test_transient_replay_resumes_within_same_session_without_repeating_completed_posts(
    tmp_path, monkeypatch
):
    live = _live_module(tmp_path, monkeypatch)
    at = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    posts = {
        'one': [
            SimpleNamespace(id=n, text='synthetic', date=at, source='one')
            for n in (6, 5)
        ],
        'two': [
            SimpleNamespace(id=n, text='synthetic', date=at, source='two')
            for n in (4, 3)
        ],
    }

    class AttachedClient:
        def __init__(self):
            self.scans = []

        def add_event_handler(self, _handler, _event):
            pass

        async def iter_messages(self, source, **kwargs):
            offset = kwargs.get('offset_id', 0)
            self.scans.append((source, offset))
            for post in posts[source]:
                if not offset or post.id < offset:
                    yield post

    client = AttachedClient()
    live.mark_backfill_required(
        at - timedelta(seconds=1),
        pending_links=['https://t.me/two/4'],
        sources=['one', 'two'],
    )
    monkeypatch.setattr(
        live,
        'get_message_link',
        lambda message: f'https://t.me/{message.source}/{message.id}',
    )
    monkeypatch.setattr(
        live, 'get_message_channel_name', lambda message: message.source
    )
    calls = []
    failed_once = False

    async def process(_text, _raw, link, *_args, **_kwargs):
        nonlocal failed_once
        calls.append(link)
        if link.endswith('/3') and not failed_once:
            failed_once = True
            raise ProcessingIncomplete('provider_transient', retry_after_seconds=1)
        return True

    monkeypatch.setattr(live, '_wait_for_mistral_retry', AsyncMock(return_value=False))
    report = asyncio.run(
        live.attach_listener_and_replay(
            client,
            ['one', 'two'],
            at - timedelta(seconds=1),
            SimpleNamespace(process_message=process),
            max_messages=4,
            deadline_seconds=10,
            telemetry=SimpleNamespace(),
            shutdown_event=asyncio.Event(),
        )
    )

    assert report == {'scanned': 4, 'processed': 4, 'sources': 2}
    assert calls == [
        'https://t.me/one/6',
        'https://t.me/one/5',
        'https://t.me/two/4',
        'https://t.me/two/3',
        'https://t.me/two/3',
    ]
    assert client.scans == [('one', 0), ('two', 0), ('two', 4)]


def test_attached_replay_activates_guarded_heartbeat_before_history(
    tmp_path, monkeypatch
):
    live = _live_module(tmp_path, monkeypatch)
    telegram = SimpleNamespace(add_event_handler=Mock())
    active = asyncio.Event()

    async def replay(*_args, **_kwargs):
        telegram.add_event_handler.assert_called_once()
        assert active.is_set()
        return {'scanned': 0, 'processed': 0, 'sources': 1}

    monkeypatch.setattr(live, 'replay_overflow_history', replay)
    report = asyncio.run(
        live.attach_listener_and_replay(
            telegram,
            ['jobs'],
            datetime(2026, 12, 10, tzinfo=timezone.utc),
            SimpleNamespace(),
            max_messages=10,
            recovery_heartbeat_active=active,
        )
    )
    assert report['sources'] == 1


def test_live_worker_retries_same_unconfirmed_message_after_rate_limit(
    tmp_path, monkeypatch
):
    live = _live_module(tmp_path, monkeypatch)
    at = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    job = live.LiveMessageJob(
        'Go vacancy',
        'Go vacancy',
        'https://t.me/jobs/1',
        at,
        'jobs',
        0.0,
    )
    queue = asyncio.Queue()
    telemetry = SimpleNamespace(record=Mock(), heartbeat=Mock())
    shutdown_event = asyncio.Event()
    processor = SimpleNamespace(
        process_message=AsyncMock(
            side_effect=[
                ProcessingIncomplete('api_RateLimitError', retry_after_seconds=60),
                None,
            ]
        ),
        _metric=Mock(),
    )
    monkeypatch.setattr(live, 'message_queue', queue)
    monkeypatch.setattr(live, 'processor', processor)
    monkeypatch.setattr(live, 'TelemetryStore', lambda _data_dir: telemetry)
    monkeypatch.setattr(live, 'mistral_cooldown_remaining', lambda: 0)
    monkeypatch.setattr(live, 'recovery_mode', False)
    monkeypatch.setattr(live, 'inflight_links', set())
    monkeypatch.setattr(live, 'recovery_failure_event', asyncio.Event())
    retry_wait = AsyncMock(return_value=False)
    monkeypatch.setattr(live, '_wait_for_mistral_retry', retry_wait)

    async def run_worker():
        await queue.put(job)
        worker = asyncio.create_task(
            live.live_worker(1, telemetry, shutdown_event, asyncio.Lock())
        )
        await asyncio.wait_for(queue.join(), timeout=1)
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker

    asyncio.run(run_worker())

    assert processor.process_message.await_count == 2
    assert processor.process_message.await_args_list[0] == (
        processor.process_message.await_args_list[1]
    )
    retry_wait.assert_awaited_once_with(
        telemetry,
        shutdown_event,
        60,
        report_degraded=False,
        recovery_heartbeat_active=None,
    )
    assert not live.recovery_failure_event.is_set()


def test_replay_is_idempotent_and_never_sends_duplicate_card(
    tmp_path, monkeypatch
) -> None:
    live = _live_module(tmp_path, monkeypatch)
    at = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    messages = [_message(2, at), _message(1, at - timedelta(seconds=1))]
    client = HistoryClient(messages)
    monkeypatch.setattr(
        live,
        'get_message_link',
        lambda message: f'https://t.me/jobs/{message.id}',
        raising=False,
    )
    monkeypatch.setattr(
        live, 'get_message_channel_name', lambda message: 'jobs', raising=False
    )
    sent = []

    async def send(**kwargs):
        sent.append(kwargs['post_link'])
        return True

    processor = VacancyProcessor(
        keyword_filter=lambda text: True,
        analyze_text=AsyncMock(return_value=validate_analysis_result(valid_payload())),
        append_to_sheet=AsyncMock(return_value=True),
        dedupe_state=JsonlDedupeState(tmp_path / 'state.jsonl', 30),
        notify_vacancy=send,
    )

    async def scenario():
        for _ in range(2):
            await live.replay_overflow_history(
                client,
                ['jobs'],
                at - timedelta(minutes=1),
                at + timedelta(seconds=1),
                processor,
                max_messages=10,
            )

    asyncio.run(scenario())
    assert sorted(sent) == ['https://t.me/jobs/1', 'https://t.me/jobs/2']


def test_replay_quota_failure_keeps_hold_and_does_not_report_complete(
    tmp_path, monkeypatch
) -> None:
    live = _live_module(tmp_path, monkeypatch)
    at = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    live.mark_backfill_required(at)
    monkeypatch.setattr(
        live, 'get_message_link', lambda message: 'https://t.me/jobs/1', raising=False
    )
    monkeypatch.setattr(
        live, 'get_message_channel_name', lambda message: 'jobs', raising=False
    )
    processor = VacancyProcessor(
        keyword_filter=lambda text: True,
        analyze_text=AsyncMock(side_effect=AnalysisUnavailable('daily_limit')),
        append_to_sheet=AsyncMock(),
        dedupe_state=JsonlDedupeState(tmp_path / 'state.jsonl', 30),
    )

    async def scenario():
        await live.replay_overflow_history(
            HistoryClient([_message(1, at)]),
            ['jobs'],
            at - timedelta(seconds=1),
            at + timedelta(seconds=1),
            processor,
            max_messages=10,
        )

    with pytest.raises(Exception, match='daily_limit|incomplete'):
        asyncio.run(scenario())
    assert (tmp_path / 'admin' / 'live-backfill-required').exists()


def test_replay_cap_keeps_hold_for_operator_retry(tmp_path, monkeypatch) -> None:
    live = _live_module(tmp_path, monkeypatch)
    at = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    live.mark_backfill_required(at)
    monkeypatch.setattr(
        live,
        'get_message_link',
        lambda message: f'https://t.me/jobs/{message.id}',
        raising=False,
    )
    monkeypatch.setattr(
        live, 'get_message_channel_name', lambda message: 'jobs', raising=False
    )
    processor = SimpleNamespace(process_message=AsyncMock(return_value=False))

    async def scenario():
        await live.replay_overflow_history(
            HistoryClient([_message(2, at), _message(1, at)]),
            ['jobs'],
            at - timedelta(seconds=1),
            at + timedelta(seconds=1),
            processor,
            max_messages=1,
        )

    with pytest.raises(Exception, match='limit|incomplete'):
        asyncio.run(scenario())
    assert (tmp_path / 'admin' / 'live-backfill-required').exists()


def test_listener_attaches_before_recovery_scan(tmp_path, monkeypatch) -> None:
    live = _live_module(tmp_path, monkeypatch)
    at = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    order = []

    class AttachedClient(HistoryClient):
        def add_event_handler(self, handler, event):
            order.append('attach')

        async def iter_messages(self, source, **kwargs):
            order.append('scan')
            if False:
                yield None

    async def scenario():
        await live.attach_listener_and_replay(
            AttachedClient([]), ['jobs'], at, SimpleNamespace(), max_messages=10
        )

    asyncio.run(scenario())
    assert order == ['attach', 'scan']


def test_reconciliation_clears_live_hold_after_queue_drain_only(
    tmp_path, monkeypatch
) -> None:
    live = _live_module(tmp_path, monkeypatch)
    live.mark_backfill_required(datetime(2026, 12, 10, tzinfo=timezone.utc))
    queue = asyncio.Queue()
    queue.put_nowait('pending')

    async def scenario():
        task = asyncio.create_task(live.finish_overflow_recovery(queue, timeout=0.2))
        await asyncio.sleep(0)
        assert live._backfill_marker().exists()
        queue.get_nowait()
        queue.task_done()
        await task

    asyncio.run(scenario())
    live.ensure_backfill_clear()
    assert (tmp_path / 'candidate-delivery.hold').exists()


@pytest.mark.parametrize(
    ('analysis', 'exported', 'notified', 'reason'),
    [
        (AnalysisUnavailable('daily_limit'), True, True, 'daily_limit'),
        (None, True, False, 'delivery'),
    ],
)
def test_recovery_processor_reports_unresolved_outcome(
    tmp_path, analysis, exported, notified, reason
) -> None:
    async def analyze(_text):
        if analysis is not None:
            raise analysis
        return validate_analysis_result(valid_payload())

    processor = VacancyProcessor(
        keyword_filter=lambda text: True,
        analyze_text=analyze,
        append_to_sheet=AsyncMock(return_value=exported),
        dedupe_state=JsonlDedupeState(tmp_path / 'state.jsonl', 30),
        notify_vacancy=AsyncMock(return_value=notified),
    )
    with pytest.raises(Exception, match=reason):
        asyncio.run(
            processor.process_message(
                'Go vacancy',
                'Go vacancy',
                'https://t.me/jobs/1',
                datetime(2026, 12, 10, tzinfo=timezone.utc),
                'jobs',
                require_complete=True,
                strict_delivery=True,
            )
        )


def test_recovery_ignores_optional_sheet_failure(tmp_path) -> None:
    async def analyze(_text):
        return validate_analysis_result(valid_payload())

    processor = VacancyProcessor(
        keyword_filter=lambda text: True,
        analyze_text=analyze,
        append_to_sheet=AsyncMock(return_value=False),
        dedupe_state=JsonlDedupeState(tmp_path / 'state.jsonl', 30),
        notify_vacancy=AsyncMock(return_value=True),
    )
    assert asyncio.run(
        processor.process_message(
            'Go vacancy',
            'Go vacancy',
            'https://t.me/jobs/1',
            datetime(2026, 12, 10, tzinfo=timezone.utc),
            'jobs',
            require_complete=True,
            strict_delivery=True,
        )
    )


def _prepare_recovery_main(live, tmp_path, monkeypatch, *, fail=False):
    from tg_vacancy_bot.premium_search import settings as premium_settings
    from tg_vacancy_bot.search import service as search_service
    from tg_vacancy_bot.search import store as search_store

    order = []
    statuses = []
    at = datetime.now(timezone.utc) - timedelta(seconds=2)

    class Client(HistoryClient):
        start = AsyncMock()
        get_dialogs = AsyncMock()
        get_me = AsyncMock()

        def add_event_handler(self, handler, event):
            order.append('attach')

        async def iter_messages(self, source, **kwargs):
            order.append('scan')
            yield _message(1, at)

        def is_connected(self):
            return False

    class Settings:
        retention = SimpleNamespace(
            logs_days=1, errors_days=1, operations_days=1, metrics_days=1
        )
        telegram = SimpleNamespace(folder_name='jobs')

    class Store:
        def __init__(self, path):
            pass

        def load(self):
            return Settings()

        def active_targets(self):
            return ['jobs']

        def sync_folder(self, channels):
            pass

    class Telemetry:
        def __init__(self, path):
            pass

        def cleanup(self, **kwargs):
            return {}

        def record(self, event, **kwargs):
            pass

        def heartbeat(self, **kwargs):
            statuses.append(kwargs['status'])

    async def process(*args, **kwargs):
        if fail:
            raise RuntimeError('synthetic incomplete')
        return True

    async def wait_for_shutdown(event, *args):
        await event.wait()

    monkeypatch.setattr(live, 'client', Client([]))
    monkeypatch.setattr(live, 'SettingsStore', Store)
    monkeypatch.setattr(live, 'TelemetryStore', Telemetry)
    monkeypatch.setattr(live, 'recover_running_actions', lambda path: None)
    monkeypatch.setattr(
        live, 'AlertDispatcher', lambda **kwargs: SimpleNamespace(check=AsyncMock())
    )
    monkeypatch.setattr(live, 'install_shutdown_signal_handlers', lambda event: None)
    monkeypatch.setattr(live, 'fetch_folder_channels', AsyncMock(return_value=[]))
    monkeypatch.setattr(live, 'get_existing_links', AsyncMock(return_value=set()))
    monkeypatch.setattr(
        live, 'get_message_link', lambda message: f'https://t.me/jobs/{message.id}'
    )
    monkeypatch.setattr(live, 'get_message_channel_name', lambda message: 'jobs')
    monkeypatch.setattr(
        live,
        'processor',
        SimpleNamespace(
            process_message=process,
            keyword_matches=0,
            saved_matches=0,
            start_sheet_projection=lambda **kwargs: asyncio.create_task(
                asyncio.Event().wait()
            ),
            stop_sheet_projection=AsyncMock(),
        ),
    )
    monkeypatch.setattr(live, 'dedupe_state', SimpleNamespace(exported_links=set()))
    monkeypatch.setattr(live, 'monitor_admin_control', wait_for_shutdown)
    monkeypatch.setattr(live, 'publish_heartbeat', wait_for_shutdown)
    monkeypatch.setattr(
        live, 'live_worker', lambda worker_id, *_args, **_kwargs: asyncio.Event().wait()
    )
    monkeypatch.setattr(live, 'wait_live_runtime', AsyncMock(return_value=True))
    monkeypatch.setattr(live, 'message_queue', asyncio.Queue(maxsize=10))
    monkeypatch.setattr(live.config, 'MONITORING_ENABLED', True)
    monkeypatch.setattr(live.config, 'LIVE_WORKERS', 1)
    monkeypatch.setattr(
        live.config, 'validate_required_settings', lambda **kwargs: None
    )
    monkeypatch.setattr(premium_settings, 'enabled', lambda: False)
    monkeypatch.setattr(search_store, 'SearchStore', lambda path: object())
    monkeypatch.setattr(
        search_service,
        'SearchService',
        lambda *args, **kwargs: SimpleNamespace(serve=wait_for_shutdown),
    )
    return at, order, statuses


def test_recovery_main_attaches_scans_and_resumes_healthy(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    at, order, statuses = _prepare_recovery_main(live, tmp_path, monkeypatch)
    live.mark_backfill_required(at - timedelta(seconds=1))
    asyncio.run(asyncio.wait_for(live.main(recover_overflow=True), timeout=1))
    assert order == ['attach', 'scan']
    assert 'running' in statuses
    assert not live._backfill_marker().exists()
    assert live._live_guard().exists()
    assert (tmp_path / 'candidate-delivery.hold').exists()


def test_recovery_main_keeps_hold_on_incomplete_scan(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    at, order, statuses = _prepare_recovery_main(live, tmp_path, monkeypatch, fail=True)
    live.mark_backfill_required(at - timedelta(seconds=1))
    with pytest.raises(RuntimeError, match='replay_source_error'):
        asyncio.run(asyncio.wait_for(live.main(recover_overflow=True), timeout=1))
    assert order == ['attach', 'scan']
    assert live._backfill_marker().exists()


def test_replayed_duplicate_with_uncertain_channel_delivery_keeps_hold(
    tmp_path, monkeypatch
):
    live = _live_module(tmp_path, monkeypatch)
    candidates = SimpleNamespace(channel_delivery_state=lambda vacancy_id: 'sending')
    replay_processor = SimpleNamespace(registry=SimpleNamespace(candidates=candidates))
    with pytest.raises(Exception, match='delivery_incomplete'):
        asyncio.run(
            live.ensure_delivery_complete(replay_processor, 'https://t.me/jobs/1')
        )


def test_skipped_post_pending_delivery_does_not_block_recovery(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    candidates = SimpleNamespace(channel_delivery_state=lambda vacancy_id: 'pending')
    replay_processor = SimpleNamespace(registry=SimpleNamespace(candidates=candidates))
    asyncio.run(
        live.ensure_delivery_complete(
            replay_processor,
            'https://t.me/jobs/1',
            publication_expected=False,
        )
    )


def test_saved_non_go_post_with_pending_channel_state_does_not_block_replay(
    tmp_path, monkeypatch
):
    live = _live_module(tmp_path, monkeypatch)
    candidates = SimpleNamespace(channel_delivery_state=lambda vacancy_id: 'pending')
    registry = SimpleNamespace(
        candidates=candidates,
        get=lambda vacancy_id: SimpleNamespace(decision=object()),
    )
    replay_processor = SimpleNamespace(registry=registry)
    monkeypatch.setattr(
        live, 'go_projection_accepted', lambda decision: False, raising=False
    )
    asyncio.run(
        live.ensure_delivery_complete(
            replay_processor, 'https://t.me/jobs/1', publication_expected=True
        )
    )


def test_saved_go_post_with_pending_channel_state_still_blocks_replay(
    tmp_path, monkeypatch
):
    live = _live_module(tmp_path, monkeypatch)
    candidates = SimpleNamespace(channel_delivery_state=lambda vacancy_id: 'pending')
    registry = SimpleNamespace(
        candidates=candidates,
        get=lambda vacancy_id: SimpleNamespace(decision=object()),
    )
    replay_processor = SimpleNamespace(registry=registry)
    monkeypatch.setattr(live, 'go_projection_accepted', lambda decision: True)
    with pytest.raises(Exception, match='delivery_incomplete'):
        asyncio.run(
            live.ensure_delivery_complete(
                replay_processor, 'https://t.me/jobs/1', publication_expected=True
            )
        )


def test_confirmed_pending_delivery_keeps_hold(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    candidates = SimpleNamespace(channel_delivery_state=lambda vacancy_id: 'pending')
    replay_processor = SimpleNamespace(registry=SimpleNamespace(candidates=candidates))
    with pytest.raises(Exception, match='delivery_incomplete'):
        asyncio.run(
            live.ensure_delivery_complete(replay_processor, 'https://t.me/jobs/1')
        )


def test_recovery_keeps_hold_if_known_dropped_post_is_missing(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    at = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    live.mark_backfill_required(
        at - timedelta(seconds=1),
        pending_links=['https://t.me/jobs/9'],
        sources=['jobs'],
    )
    marker_text = live._backfill_marker().read_text()
    assert 'https://t.me/jobs/9' not in marker_text
    monkeypatch.setattr(
        live, 'get_message_link', lambda message: f'https://t.me/jobs/{message.id}'
    )
    monkeypatch.setattr(live, 'get_message_channel_name', lambda message: 'jobs')
    processor = SimpleNamespace(process_message=AsyncMock(return_value=False))

    async def scenario():
        await live.replay_overflow_history(
            HistoryClient([_message(1, at)]),
            ['jobs'],
            at - timedelta(seconds=1),
            at + timedelta(seconds=1),
            processor,
            max_messages=10,
        )

    with pytest.raises(Exception, match='missing|incomplete'):
        asyncio.run(scenario())
    assert live._backfill_marker().exists()


def test_replay_finds_all_known_posts_among_unrelated_posts(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    at = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    live.mark_backfill_required(
        at - timedelta(seconds=1),
        pending_links=['https://t.me/jobs/2', 'https://t.me/jobs/4'],
        sources=['jobs'],
    )
    monkeypatch.setattr(
        live, 'get_message_link', lambda message: f'https://t.me/jobs/{message.id}'
    )
    monkeypatch.setattr(live, 'get_message_channel_name', lambda message: 'jobs')
    processor = SimpleNamespace(process_message=AsyncMock(return_value=False))
    report = asyncio.run(
        live.replay_overflow_history(
            HistoryClient([_message(i, at) for i in (5, 4, 3, 2, 1)]),
            ['jobs'],
            at - timedelta(seconds=1),
            at + timedelta(seconds=1),
            processor,
            max_messages=10,
        )
    )
    assert report['scanned'] == 5
    assert processor.process_message.await_count == 5


def test_recovery_rejects_changed_source_set(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    at = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    live.mark_backfill_required(at, sources=['old_source'])
    client = SimpleNamespace(
        iter_messages=lambda *a, **kw: pytest.fail('unexpected scan')
    )
    with pytest.raises(Exception, match='source|incomplete'):
        asyncio.run(
            live.replay_overflow_history(
                client,
                ['new_source'],
                at - timedelta(seconds=1),
                at + timedelta(seconds=1),
                SimpleNamespace(),
                max_messages=10,
            )
        )
    assert live._delivery_hold().exists()


def test_recovery_main_uses_configured_deadline_for_intake_drain(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    at, _order, _statuses = _prepare_recovery_main(live, tmp_path, monkeypatch)
    live.mark_backfill_required(at - timedelta(seconds=1))
    original = live.finish_overflow_recovery
    timeouts = []

    async def capture(queue, *, timeout=60):
        timeouts.append(timeout)
        await original(queue, timeout=timeout)

    monkeypatch.setattr(live, 'finish_overflow_recovery', capture)
    asyncio.run(
        asyncio.wait_for(
            live.main(recover_overflow=True, replay_deadline_seconds=1800), timeout=1
        )
    )
    assert timeouts == [1800]


def test_recovery_intake_timeout_keeps_marker_and_hold(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    live.mark_backfill_required(datetime(2026, 12, 10, tzinfo=timezone.utc))
    queue = asyncio.Queue()
    queue.put_nowait('unprocessed')
    with pytest.raises(live.ProcessingIncomplete, match='replay_queue_drain_timeout'):
        asyncio.run(live.finish_overflow_recovery(queue, timeout=0.01))
    assert live._backfill_marker().exists()
    assert live._delivery_hold().exists()
    assert live._backfill_marker().exists()


def test_release_cannot_pass_between_hold_and_overflow_marker(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    from threading import Event

    from tg_vacancy_bot.telegram.delivery_gate import (
        hold_generation,
        release_delivery_hold,
    )

    live = _live_module(tmp_path, monkeypatch)
    entered, resume = Event(), Event()
    original_replace = live.os.replace

    def delayed_replace(source, destination):
        if destination == live._backfill_marker():
            entered.set()
            assert resume.wait(2)
        return original_replace(source, destination)

    monkeypatch.setattr(live.os, 'replace', delayed_replace)
    with ThreadPoolExecutor(max_workers=2) as pool:
        marker = pool.submit(live.mark_backfill_required)
        try:
            assert entered.wait(1)
            generation = hold_generation(live._delivery_hold())
            release = pool.submit(
                release_delivery_hold,
                live._delivery_hold(),
                generation,
                blocked_path=live._backfill_marker(),
            )
            with pytest.raises(TimeoutError):
                release.result(timeout=0.05)
        finally:
            resume.set()
        marker.result(timeout=1)
        assert not release.result(timeout=1)
    assert live._backfill_marker().exists()
    assert live._delivery_hold().exists()


def test_managed_restart_recovery_flag_applies_only_while_hold_exists(
    tmp_path, monkeypatch
):
    live = _live_module(tmp_path, monkeypatch)
    monkeypatch.setenv('LIVE_RECOVER_OVERFLOW', '1')
    live.mark_backfill_required(datetime(2026, 12, 10, tzinfo=timezone.utc))
    assert live.recovery_requested(False)
    live._backfill_marker().unlink()
    assert not live.recovery_requested(False)


def test_replay_includes_same_second_as_listener_attachment(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    at = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)

    class SecondGranularityClient:
        async def iter_messages(self, source, *, offset_date, reverse):
            # Telegram's history offset is rounded to whole seconds.
            if at < offset_date.replace(microsecond=0):
                yield _message(1, at)

    monkeypatch.setattr(live, 'get_message_link', lambda message: 'https://t.me/jobs/1')
    monkeypatch.setattr(live, 'get_message_channel_name', lambda message: 'jobs')
    processor = SimpleNamespace(process_message=AsyncMock(return_value=True))
    counts = asyncio.run(
        live.replay_overflow_history(
            SecondGranularityClient(),
            ['jobs'],
            at - timedelta(seconds=1),
            at + timedelta(microseconds=500000),
            processor,
            max_messages=10,
        )
    )
    assert counts['scanned'] == 1


def test_recovery_rejects_naive_operator_boundary(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    live.mark_backfill_required(datetime(2026, 12, 10, tzinfo=timezone.utc))
    with pytest.raises(RuntimeError, match='UTC offset'):
        live.backfill_since(datetime(2026, 12, 9))


def test_overflow_does_not_replace_unreadable_prior_hold(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    marker = tmp_path / 'admin' / 'live-backfill-required'
    marker.parent.mkdir(parents=True)
    marker.write_text('{')
    with pytest.raises(RuntimeError, match='marker'):
        live.mark_backfill_required(datetime(2026, 12, 10, tzinfo=timezone.utc))
    assert marker.read_text() == '{'


def test_legacy_empty_hold_replays_only_with_reviewed_boundary(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    marker = tmp_path / 'admin' / 'live-backfill-required'
    marker.parent.mkdir(parents=True)
    marker.touch()
    at = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    with pytest.raises(RuntimeError, match='--since'):
        live.backfill_since()
    assert live.backfill_since(at - timedelta(seconds=1)) == at - timedelta(seconds=1)
    monkeypatch.setattr(live, 'get_message_link', lambda message: 'https://t.me/jobs/1')
    monkeypatch.setattr(live, 'get_message_channel_name', lambda message: 'jobs')
    counts = asyncio.run(
        live.replay_overflow_history(
            HistoryClient([_message(1, at)]),
            ['jobs'],
            at - timedelta(seconds=1),
            at + timedelta(seconds=1),
            SimpleNamespace(process_message=AsyncMock(return_value=True)),
            max_messages=10,
            allow_legacy_marker=True,
        )
    )
    assert counts['scanned'] == 1


def test_overflow_cancellation_waits_for_persistent_hold(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    started = Event()
    release = Event()
    monkeypatch.setattr(live, 'message_queue', asyncio.Queue(maxsize=1))
    monkeypatch.setattr(live, 'accepting_messages', True)
    monkeypatch.setattr(live, 'alert_dispatcher', None)
    monkeypatch.setattr(live, 'processor', SimpleNamespace(_metric=lambda *args: None))
    monkeypatch.setattr(live, 'get_event_message_link', lambda event: event.link)
    monkeypatch.setattr(live, 'get_event_channel_name', lambda event: 'jobs')

    def slow_mark(*args, **kwargs):
        started.set()
        release.wait(timeout=2)

    monkeypatch.setattr(live, 'mark_backfill_required', slow_mark)
    at = datetime.now(timezone.utc)

    def event(number):
        return SimpleNamespace(
            link=f'https://t.me/jobs/{number}',
            message=SimpleNamespace(text='Go vacancy', date=at),
            raw_text='Go vacancy',
        )

    async def scenario():
        await live.handle_new_message(event(1))
        task = asyncio.create_task(live.handle_new_message(event(2)))
        await asyncio.to_thread(started.wait, 1)
        task.cancel()
        try:
            await asyncio.sleep(0)
            assert not live.queue_overflow_event.is_set()
        finally:
            release.set()
        await asyncio.gather(task, return_exceptions=True)
        assert live.queue_overflow_event.is_set()

    asyncio.run(scenario())


def test_replay_total_deadline_keeps_hold(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    monkeypatch.setattr(live, 'REPLAY_TOTAL_DEADLINE_SECONDS', 0.01, raising=False)
    at = datetime(2026, 12, 10, tzinfo=timezone.utc)
    live.mark_backfill_required(at - timedelta(seconds=1))
    monkeypatch.setattr(live, 'get_message_link', lambda message: 'https://t.me/jobs/1')
    monkeypatch.setattr(live, 'get_message_channel_name', lambda message: 'jobs')

    async def stalled_process(*args, **kwargs):
        await asyncio.Event().wait()

    class AttachedClient(HistoryClient):
        def add_event_handler(self, handler, event):
            pass

    async def scenario():
        await live.attach_listener_and_replay(
            AttachedClient([_message(1, at)]),
            ['jobs'],
            at - timedelta(seconds=1),
            SimpleNamespace(process_message=stalled_process),
            max_messages=10,
        )

    with pytest.raises(Exception, match='replay_deadline'):
        asyncio.run(asyncio.wait_for(scenario(), timeout=0.1))
    assert live._backfill_marker().exists()


def test_recovery_error_hides_source_text_and_identifier(tmp_path, monkeypatch, caplog):
    live = _live_module(tmp_path, monkeypatch)
    at = datetime(2026, 12, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(live, 'get_message_link', lambda message: 'https://t.me/jobs/1')
    monkeypatch.setattr(live, 'get_message_channel_name', lambda message: 'jobs')

    async def broken(*args, **kwargs):
        raise ValueError('sensitive-post-text private-chat-id')

    with pytest.raises(Exception, match='replay_source_error') as caught:
        asyncio.run(
            live.replay_overflow_history(
                HistoryClient([_message(1, at)]),
                ['private-chat-id'],
                at - timedelta(seconds=1),
                at + timedelta(seconds=1),
                SimpleNamespace(process_message=broken),
                max_messages=10,
            )
        )
    assert 'sensitive-post-text' not in str(caught.value)
    assert 'private-chat-id' not in caplog.text


def test_overflow_persistence_failure_must_prevent_unreconciled_restart(
    tmp_path, monkeypatch
):
    live = _live_module(tmp_path, monkeypatch)
    monkeypatch.setattr(live, 'message_queue', asyncio.Queue(maxsize=1))
    monkeypatch.setattr(live, 'accepting_messages', True)
    monkeypatch.setattr(live, 'alert_dispatcher', None)
    monkeypatch.setattr(live, 'processor', SimpleNamespace(_metric=lambda *args: None))
    monkeypatch.setattr(live, 'get_event_message_link', lambda event: event.link)
    monkeypatch.setattr(live, 'get_event_channel_name', lambda event: 'jobs')

    def unavailable(*_args, **_kwargs):
        raise OSError('storage unavailable')

    live.arm_live_guard(datetime.now(timezone.utc), ['jobs'])
    monkeypatch.setattr(live, 'mark_backfill_required', unavailable)
    event = SimpleNamespace(
        link='https://t.me/jobs/1',
        message=SimpleNamespace(text='role', date=datetime.now(timezone.utc)),
        raw_text='role',
    )

    async def scenario():
        await live.handle_new_message(event)
        await live.handle_new_message(event)

    asyncio.run(scenario())
    with pytest.raises(RuntimeError, match='backfill'):
        live.ensure_backfill_clear()


def test_guard_blocks_restart_and_supplies_replay_boundary(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    boundary = datetime(2026, 12, 10, tzinfo=timezone.utc)
    live.arm_live_guard(boundary, ['jobs'])
    assert live.backfill_since() == boundary
    with pytest.raises(RuntimeError, match='backfill'):
        live.ensure_backfill_clear()
    monkeypatch.setenv('LIVE_RECOVER_OVERFLOW', '1')
    assert live.recovery_requested(False)


def test_guard_remains_after_unexpected_runtime_exit(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    _prepare_recovery_main(live, tmp_path, monkeypatch)
    monkeypatch.setattr(
        live, 'wait_live_runtime', AsyncMock(side_effect=RuntimeError('crash'))
    )
    with pytest.raises(RuntimeError, match='crash'):
        asyncio.run(live.main())
    with pytest.raises(RuntimeError, match='backfill'):
        live.ensure_backfill_clear()


def test_guard_covers_interval_after_clean_drained_shutdown(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    _prepare_recovery_main(live, tmp_path, monkeypatch)
    asyncio.run(live.main())
    assert live._live_guard().exists()


def test_guard_stays_when_shutdown_queue_cannot_drain(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    _prepare_recovery_main(live, tmp_path, monkeypatch)
    monkeypatch.setattr(live, 'SHUTDOWN_TIMEOUT_SECONDS', 0.01)
    live.message_queue.put_nowait(object())
    asyncio.run(live.main())
    with pytest.raises(RuntimeError, match='backfill'):
        live.ensure_backfill_clear()


def test_guard_recovery_scans_before_clean_shutdown(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    at, order, statuses = _prepare_recovery_main(live, tmp_path, monkeypatch)
    live.arm_live_guard(at - timedelta(seconds=1), ['jobs'])
    asyncio.run(asyncio.wait_for(live.main(recover_overflow=True), timeout=1))
    assert order == ['attach', 'scan']
    assert 'running' in statuses
    assert live._delivery_hold().exists()
    assert live._live_guard().exists()


def test_recovery_creates_hold_before_connecting_to_telegram(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    at, _order, _statuses = _prepare_recovery_main(live, tmp_path, monkeypatch)
    live.arm_live_guard(at - timedelta(seconds=1), ['jobs'])

    async def start():
        assert live._delivery_hold().exists()

    live.client.start = start
    asyncio.run(live.main(recover_overflow=True))


def test_recovery_keeps_reconciliation_lease_during_replay(tmp_path, monkeypatch):
    from tg_vacancy_bot.telegram.delivery_gate import (
        RecoveryInProgress,
        recovery_session,
    )

    live = _live_module(tmp_path, monkeypatch)
    at, _order, _statuses = _prepare_recovery_main(live, tmp_path, monkeypatch)
    live.arm_live_guard(at - timedelta(seconds=1), ['jobs'])

    async def start():
        with pytest.raises(RecoveryInProgress):
            with recovery_session(live._delivery_hold(), exclusive=False):
                pass

    live.client.start = start
    asyncio.run(live.main(recover_overflow=True))
    with recovery_session(live._delivery_hold(), exclusive=False):
        pass


def test_reconciliation_lease_released_while_collector_keeps_running(
    tmp_path, monkeypatch
):
    from tg_vacancy_bot.telegram.delivery_gate import recovery_session

    live = _live_module(tmp_path, monkeypatch)
    at, _order, _statuses = _prepare_recovery_main(live, tmp_path, monkeypatch)
    live.arm_live_guard(at - timedelta(seconds=1), ['jobs'])

    async def scenario():
        running, stop = asyncio.Event(), asyncio.Event()

        async def wait_runtime(*args, **kwargs):
            running.set()
            await stop.wait()
            return True

        monkeypatch.setattr(live, 'wait_live_runtime', wait_runtime)
        task = asyncio.create_task(live.main(recover_overflow=True))
        try:
            await asyncio.wait_for(running.wait(), timeout=1)
            assert not task.done()
            with recovery_session(live._delivery_hold(), exclusive=True):
                assert live._delivery_hold().exists()
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=1)

    asyncio.run(scenario())


def test_guard_creation_failure_prevents_listener_attachment(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    _at, order, _statuses = _prepare_recovery_main(live, tmp_path, monkeypatch)

    def fail_guard(*_args):
        raise OSError('storage unavailable')

    monkeypatch.setattr(live, 'arm_live_guard', fail_guard)
    with pytest.raises(OSError, match='storage unavailable'):
        asyncio.run(live.main())
    assert 'attach' not in order


def test_live_analysis_incomplete_keeps_guard_on_shutdown(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    monkeypatch.setattr(live, 'message_queue', asyncio.Queue(maxsize=1))
    monkeypatch.setattr(live, 'recovery_mode', False)
    monkeypatch.setattr(live, 'inflight_links', set())

    async def process(*_args, require_complete=False, **_kwargs):
        if require_complete:
            raise RuntimeError('analysis unavailable')
        return False

    monkeypatch.setattr(
        live,
        'processor',
        SimpleNamespace(process_message=process, _metric=lambda *args: None),
    )
    job = live.LiveMessageJob(
        'role', 'role', 'https://t.me/jobs/1', datetime.now(timezone.utc), 'jobs', 0.0
    )

    async def scenario():
        live.message_queue.put_nowait(job)
        task = asyncio.create_task(live.live_worker(1))
        await live.message_queue.join()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert live.recovery_failure_event.is_set()
        assert live._delivery_hold().exists()

    asyncio.run(scenario())
    assert live._backfill_marker().exists()
    payload = json.loads(live._backfill_marker().read_text())
    assert live._replay_key(job.post_link) in payload['pending']


def test_live_processing_marker_failure_keeps_hold_and_stops_worker(
    tmp_path, monkeypatch
):
    from tg_vacancy_bot.telegram.delivery_gate import (
        delivery_permission,
        hold_generation,
        release_delivery_hold,
        set_delivery_hold,
    )

    live = _live_module(tmp_path, monkeypatch)
    monkeypatch.setattr(live, 'message_queue', asyncio.Queue(maxsize=1))
    monkeypatch.setattr(live, 'inflight_links', set())
    monkeypatch.setattr(
        live,
        'processor',
        SimpleNamespace(process_message=AsyncMock(side_effect=RuntimeError('failed'))),
    )

    def fail_marker(*args, **kwargs):
        raise OSError('marker storage failed')

    monkeypatch.setattr(live, '_write_backfill_marker', fail_marker)
    job = live.LiveMessageJob(
        'role', 'role', 'https://t.me/jobs/1', datetime.now(timezone.utc), 'jobs', 0.0
    )

    async def scenario():
        live.message_queue.put_nowait(job)
        task = asyncio.create_task(live.live_worker(1))
        with pytest.raises(OSError, match='marker storage failed'):
            await task
        assert live.recovery_failure_event.is_set()
        assert live._delivery_hold().exists()
        generation = hold_generation(live._delivery_hold())
        assert not release_delivery_hold(live._delivery_hold(), generation)
        set_delivery_hold(live._delivery_hold())
        generation = hold_generation(live._delivery_hold())
        assert generation.startswith('replay-unknown:')
        assert not release_delivery_hold(live._delivery_hold(), generation)
        async with delivery_permission(
            live._delivery_hold(), generation=generation
        ) as allowed:
            assert not allowed

    asyncio.run(scenario())


def test_shutdown_message_requires_replay_after_restart(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    _prepare_recovery_main(live, tmp_path, monkeypatch)
    original_stop = live.stop_workers
    event = SimpleNamespace(
        link='https://t.me/jobs/987',
        message=SimpleNamespace(text='role', date=datetime.now(timezone.utc)),
        raw_text='role',
    )
    monkeypatch.setattr(live, 'get_event_message_link', lambda event: event.link)
    monkeypatch.setattr(live, 'get_event_channel_name', lambda event: 'jobs')

    async def stop_during_message(tasks):
        event.message.date = datetime.now(timezone.utc)
        await live.handle_new_message(event)
        return await original_stop(tasks)

    monkeypatch.setattr(live, 'stop_workers', stop_during_message)
    asyncio.run(live.main())
    with pytest.raises(RuntimeError, match='backfill'):
        live.ensure_backfill_clear()
    seen = []

    async def process(_text, _raw, link, *_args, **_kwargs):
        seen.append(link)
        return True

    message = _message(987, event.message.date)
    monkeypatch.setattr(
        live, 'get_message_link', lambda message: f'https://t.me/jobs/{message.id}'
    )
    monkeypatch.setattr(live, 'get_message_channel_name', lambda message: 'jobs')
    asyncio.run(
        live.replay_overflow_history(
            HistoryClient([message]),
            ['jobs'],
            live.backfill_since(),
            datetime.now(timezone.utc) + timedelta(seconds=1),
            SimpleNamespace(process_message=process),
            max_messages=10,
        )
    )
    assert seen == ['https://t.me/jobs/987']


def test_paused_monitoring_never_attaches_or_arms_guard(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    _at, order, statuses = _prepare_recovery_main(live, tmp_path, monkeypatch)
    monkeypatch.setattr(live.config, 'MONITORING_ENABLED', False)

    async def request_stop(event, *_args):
        event.set()

    monkeypatch.setattr(live, 'monitor_admin_control', request_stop)
    asyncio.run(live.main())
    assert 'paused' in statuses
    assert 'attach' not in order
    live.ensure_backfill_clear()


def test_paused_restart_preserves_existing_guard_without_attempting_recovery(
    tmp_path, monkeypatch
):
    live = _live_module(tmp_path, monkeypatch)
    at, order, statuses = _prepare_recovery_main(live, tmp_path, monkeypatch)
    live.arm_live_guard(at, ['jobs'])
    monkeypatch.setattr(live.config, 'MONITORING_ENABLED', False)

    async def request_stop(event, *_args):
        event.set()

    monkeypatch.setattr(live, 'monitor_admin_control', request_stop)
    asyncio.run(live.main(recover_overflow=True))
    assert 'paused' in statuses
    assert 'attach' not in order
    assert live._live_guard().exists()


def test_cancelled_runtime_retains_guard_for_recovery(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    _prepare_recovery_main(live, tmp_path, monkeypatch)

    async def scenario():
        entered = asyncio.Event()

        async def block_runtime(*_args, **_kwargs):
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(live, 'wait_live_runtime', block_runtime)
        task = asyncio.create_task(live.main())
        await asyncio.wait_for(entered.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert live._live_guard().exists()

    asyncio.run(scenario())


def test_guard_replay_boundary_includes_same_second_posts(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    boundary = datetime(2026, 12, 10, 12, 0, 0, 900000, tzinfo=timezone.utc)
    live.arm_live_guard(boundary, ['jobs'])
    at = boundary.replace(microsecond=0)
    seen = []
    monkeypatch.setattr(
        live, 'get_message_link', lambda message: f'https://t.me/jobs/{message.id}'
    )
    monkeypatch.setattr(live, 'get_message_channel_name', lambda message: 'jobs')

    async def process(_text, _raw, link, *_args, **_kwargs):
        seen.append(link)
        return True

    asyncio.run(
        live.replay_overflow_history(
            HistoryClient([_message(2, at), _message(1, at)]),
            ['jobs'],
            live.backfill_since(),
            at + timedelta(seconds=1),
            SimpleNamespace(process_message=process),
            max_messages=10,
        )
    )
    assert seen == ['https://t.me/jobs/2', 'https://t.me/jobs/1']


def test_clean_guard_triggers_recovery_without_environment_flag(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    monkeypatch.delenv('LIVE_RECOVER_OVERFLOW', raising=False)
    live.arm_live_guard(datetime(2026, 12, 10, tzinfo=timezone.utc), ['jobs'])
    assert live.recovery_requested(False)


def test_managed_restart_replays_guard_and_keeps_delivery_hold(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    at, order, _statuses = _prepare_recovery_main(live, tmp_path, monkeypatch)
    monkeypatch.delenv('LIVE_RECOVER_OVERFLOW', raising=False)
    live.arm_live_guard(at - timedelta(seconds=1), ['jobs'])
    asyncio.run(live.main(recover_overflow=live.recovery_requested(False)))
    assert order == ['attach', 'scan']
    assert live._delivery_hold().exists()
    assert live._live_guard().exists()


@pytest.mark.xfail(
    strict=True, reason='safe bounded checkpoint requires source progress proof'
)
def test_repeated_recovery_advances_old_guard_boundary(tmp_path, monkeypatch):
    live = _live_module(tmp_path, monkeypatch)
    at, _order, _statuses = _prepare_recovery_main(live, tmp_path, monkeypatch)
    old = at - timedelta(days=5)
    live.arm_live_guard(old, ['jobs'])
    asyncio.run(live.main(recover_overflow=True))
    assert live.backfill_since() > old


def test_same_second_replay_deduplicates_distinct_posts_on_repeat(
    tmp_path, monkeypatch
):
    live = _live_module(tmp_path, monkeypatch)
    at = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    client = HistoryClient([_message(2, at), _message(1, at)])
    monkeypatch.setattr(
        live, 'get_message_link', lambda message: f'https://t.me/jobs/{message.id}'
    )
    monkeypatch.setattr(live, 'get_message_channel_name', lambda message: 'jobs')
    sent = []

    async def publish(**kwargs):
        sent.append(kwargs['post_link'])
        return True

    processor = VacancyProcessor(
        keyword_filter=lambda _text: True,
        analyze_text=AsyncMock(return_value=validate_analysis_result(valid_payload())),
        append_to_sheet=AsyncMock(return_value=True),
        dedupe_state=JsonlDedupeState(tmp_path / 'state.jsonl', 30),
        notify_vacancy=publish,
    )

    async def scenario():
        for _ in range(2):
            await live.replay_overflow_history(
                client,
                ['jobs'],
                at + timedelta(microseconds=900000),
                at + timedelta(seconds=1),
                processor,
                max_messages=10,
            )

    asyncio.run(scenario())
    assert sorted(sent) == ['https://t.me/jobs/1', 'https://t.me/jobs/2']
