import asyncio
import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from tg_vacancy_bot.llm.schemas import validate_analysis_result
from tg_vacancy_bot.pipeline.dedupe_state import JsonlDedupeState
from tg_vacancy_bot.pipeline.processor import ProcessingIncomplete, VacancyProcessor
from tg_vacancy_bot.storage.vacancy_groups import VacancyGroupStore
from tests.test_llm_schemas import valid_payload
from tests.test_universal_analysis import _payload


class DedupeStateSpy:
    def __init__(self) -> None:
        self.marked: list[tuple[str, str, str | None]] = []

    def is_duplicate(
        self,
        post_link: str,
        text_hash: str,
        vacancy_id: str | None = None,
    ) -> bool:
        return False

    def mark_exported(
        self,
        post_link: str,
        text_hash: str,
        vacancy_id: str | None = None,
    ) -> None:
        self.marked.append((post_link, text_hash, vacancy_id))


class LateDuplicateState(DedupeStateSpy):
    def __init__(self) -> None:
        super().__init__()
        self.checks = 0
        self.released: list[str] = []

    def is_duplicate(
        self,
        post_link: str,
        text_hash: str,
        vacancy_id: str | None = None,
    ) -> bool:
        self.checks += 1
        return self.checks > 1

    def claim(
        self, post_link: str, text_hash: str, vacancy_id: str | None = None
    ) -> str:
        return 'worker-claim'

    def release(self, owner: str) -> None:
        self.released.append(owner)


class DurableDuplicateState(LateDuplicateState):
    def is_duplicate(
        self,
        post_link: str,
        text_hash: str,
        vacancy_id: str | None = None,
    ) -> bool:
        self.checks += 1
        return True


def test_replay_completes_low_confidence_review_without_publication(tmp_path):
    from tg_vacancy_bot.llm.universal import _validate
    from tg_vacancy_bot.registry import VacancyRegistry
    from tg_vacancy_bot.telegram.links import build_vacancy_id

    payload = _payload()
    payload['confidence'] = 80
    decision = _validate(payload)
    notify = AsyncMock()
    registry = VacancyRegistry(tmp_path / 'registry.sqlite3')
    processor = VacancyProcessor(
        keyword_filter=lambda _: True,
        analyze_text=AsyncMock(return_value=decision),
        append_to_sheet=AsyncMock(),
        notify_vacancy=notify,
        registry=registry,
    )
    link = 'https://t.me/jobs/1842'

    saved = asyncio.run(
        processor.process_message(
            'Backend vacancy',
            'Backend vacancy',
            link,
            datetime.now(timezone.utc),
            'jobs',
            require_complete=True,
            strict_delivery=True,
        )
    )

    assert saved is False
    assert registry.get(build_vacancy_id(link)).decision.confidence == 80
    notify.assert_not_awaited()


def test_replay_rejects_unfinished_competing_claim(tmp_path, monkeypatch):
    from tg_vacancy_bot.pipeline.processor import build_text_hash, build_vacancy_id

    monkeypatch.setattr('tg_vacancy_bot.pipeline.processor.CLAIM_WAIT_SECONDS', 0.15)
    link = 'https://t.me/jobs/1'
    state = JsonlDedupeState(tmp_path / 'state.jsonl', 30)
    owner = state.claim(link, build_text_hash('Go job'), build_vacancy_id(link))
    assert owner is not None
    processor = VacancyProcessor(
        keyword_filter=lambda _: True,
        analyze_text=AsyncMock(),
        append_to_sheet=AsyncMock(),
        dedupe_state=state,
    )
    try:
        with pytest.raises(ProcessingIncomplete, match='claim'):
            asyncio.run(
                processor.process_message(
                    'Go job', 'Go job', link, None, 'jobs', require_complete=True
                )
            )
    finally:
        state.release(owner)


def test_replay_waits_for_competing_claim_to_commit(tmp_path):
    from tg_vacancy_bot.pipeline.processor import build_text_hash, build_vacancy_id

    link = 'https://t.me/jobs/1'
    text_hash = build_text_hash('Go job')
    vacancy_id = build_vacancy_id(link)
    state = JsonlDedupeState(tmp_path / 'state.jsonl', 30)
    owner = state.claim(link, text_hash, vacancy_id)
    assert owner is not None
    processor = VacancyProcessor(
        keyword_filter=lambda _: True,
        analyze_text=AsyncMock(),
        append_to_sheet=AsyncMock(),
        dedupe_state=state,
    )

    async def run():
        task = asyncio.create_task(
            processor.process_message(
                'Go job', 'Go job', link, None, 'jobs', require_complete=True
            )
        )
        await asyncio.sleep(0.05)
        await asyncio.to_thread(state.mark_exported, link, text_hash, vacancy_id)
        await asyncio.sleep(0.15)
        assert (
            not task.done()
        ), 'durable duplicate is not proof the claim owner finished'
        await asyncio.to_thread(state.release, owner)
        return await task

    assert asyncio.run(run()) is False
    processor.analyze_text.assert_not_awaited()


def test_replay_wait_budget_covers_slow_competing_analysis(tmp_path, monkeypatch):
    from tg_vacancy_bot.pipeline.processor import build_text_hash, build_vacancy_id

    link = 'https://t.me/jobs/1'
    text_hash = build_text_hash('Go job')
    vacancy_id = build_vacancy_id(link)
    state = JsonlDedupeState(tmp_path / 'state.jsonl', 30)
    owner = state.claim(link, text_hash, vacancy_id)
    assert owner is not None
    processor = VacancyProcessor(
        keyword_filter=lambda _: True,
        analyze_text=AsyncMock(),
        append_to_sheet=AsyncMock(),
        dedupe_state=state,
    )
    fake_clock = iter((0.0, 10.0, 20.0, 30.0, 40.0, 50.0, 60.0))
    monkeypatch.setattr(
        'tg_vacancy_bot.pipeline.processor._claim_now', lambda: next(fake_clock)
    )

    async def run():
        task = asyncio.create_task(
            processor.process_message(
                'Go job', 'Go job', link, None, 'jobs', require_complete=True
            )
        )
        await asyncio.sleep(0.25)
        await asyncio.to_thread(state.mark_exported, link, text_hash, vacancy_id)
        await asyncio.to_thread(state.release, owner)
        return await task

    assert asyncio.run(run()) is False


def test_replay_retries_processing_when_claim_owner_fails(tmp_path):
    from tg_vacancy_bot.pipeline.processor import build_text_hash, build_vacancy_id

    link = 'https://t.me/jobs/1'
    state = JsonlDedupeState(tmp_path / 'state.jsonl', 30)
    owner = state.claim(link, build_text_hash('Go job'), build_vacancy_id(link))
    assert owner is not None
    processor = VacancyProcessor(
        keyword_filter=lambda _: True,
        analyze_text=AsyncMock(),
        append_to_sheet=AsyncMock(),
        dedupe_state=state,
    )
    processor._process_claimed = AsyncMock(return_value=True)

    async def run():
        task = asyncio.create_task(
            processor.process_message(
                'Go job', 'Go job', link, None, 'jobs', require_complete=True
            )
        )
        await asyncio.sleep(0.05)
        await asyncio.to_thread(state.release, owner)
        return await task

    assert asyncio.run(run()) is True
    processor._process_claimed.assert_awaited_once()


def test_dedupe_io_does_not_block_event_loop():
    class SlowState(DedupeStateSpy):
        def is_duplicate(self, post_link, text_hash, vacancy_id=None):
            time.sleep(0.05)
            return True

    async def run():
        processor = VacancyProcessor(
            keyword_filter=lambda _: True,
            analyze_text=AsyncMock(),
            append_to_sheet=AsyncMock(),
            dedupe_state=SlowState(),
        )
        task = asyncio.create_task(
            processor.process_message(
                'Go job', 'Go job', 'https://t.me/jobs/1', None, 'jobs'
            )
        )
        await asyncio.sleep(0.01)
        responsive = not task.done()
        await task
        return responsive

    assert asyncio.run(run())


def test_invalid_mistral_roles_never_reach_export(monkeypatch) -> None:
    from tg_vacancy_bot.llm import mistral, universal

    payload = _payload()
    payload['analysis']['primary_roles'] = [{'role_id': 'backend_developer'}]
    create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))
            ]
        )
    )
    configured = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    monkeypatch.setattr(
        mistral,
        '_get_client',
        lambda: SimpleNamespace(with_options=Mock(return_value=configured)),
    )
    monkeypatch.setattr(universal, '_claim_daily_call', lambda _limit: True)

    async def no_delay(_seconds: float) -> None:
        return None

    async def must_not_export(**_kwargs) -> bool:
        raise AssertionError('invalid response reached Sheets')

    monkeypatch.setattr('tg_vacancy_bot.pipeline.processor.asyncio.sleep', no_delay)
    state = DedupeStateSpy()
    processor = VacancyProcessor(
        keyword_filter=lambda _text: True,
        analyze_text=universal.analyze_universal_text,
        append_to_sheet=must_not_export,
        dedupe_state=state,
    )

    saved = asyncio.run(
        processor.process_message(
            'Hiring Go backend developer',
            'Hiring Go backend developer',
            'https://t.me/jobs/42',
            datetime(2026, 7, 22, tzinfo=timezone.utc),
            'jobs',
        )
    )

    assert not saved
    assert create.await_count == 1
    assert state.marked == []


def test_failed_sheet_export_still_marks_registry_dedupe(monkeypatch, tmp_path) -> None:
    async def no_delay(_seconds: float) -> None:
        return None

    async def analyze_text(_text: str):
        return validate_analysis_result(valid_payload())

    async def failed_export(**_kwargs) -> bool:
        return False

    monkeypatch.setattr("tg_vacancy_bot.pipeline.processor.asyncio.sleep", no_delay)
    state = DedupeStateSpy()
    processor = VacancyProcessor(
        keyword_filter=lambda _text: True,
        analyze_text=analyze_text,
        append_to_sheet=failed_export,
        dedupe_state=state,
        group_store=VacancyGroupStore(str(tmp_path / 'groups.sqlite3'), 14),
    )

    saved = asyncio.run(
        processor.process_message(
            "Go vacancy",
            "Go vacancy",
            "https://t.me/jobs/42",
            datetime(2026, 7, 22, tzinfo=timezone.utc),
            "jobs",
        )
    )

    assert saved
    assert len(state.marked) == 1
    assert len(processor.group_store.list_groups()) == 1


def test_processor_rechecks_durable_duplicate_after_claim() -> None:
    async def must_not_analyze(_text: str):
        raise AssertionError('late duplicate must not reach the LLM')

    async def must_not_export(**_kwargs) -> bool:
        raise AssertionError('late duplicate must not be exported')

    state = LateDuplicateState()
    processor = VacancyProcessor(
        keyword_filter=lambda _text: True,
        analyze_text=must_not_analyze,
        append_to_sheet=must_not_export,
        dedupe_state=state,
    )

    saved = asyncio.run(
        processor.process_message(
            'Go vacancy',
            'Go vacancy',
            'https://t.me/jobs/42',
            datetime(2026, 7, 22, tzinfo=timezone.utc),
            'jobs',
        )
    )

    assert not saved
    assert state.checks == 2
    assert state.released == ['worker-claim']


def test_replay_retries_pending_delivery_for_durable_duplicate() -> None:
    state = DurableDuplicateState()
    registry = SimpleNamespace(
        candidates=SimpleNamespace(channel_delivery_state=lambda _vacancy_id: 'pending')
    )
    processor = VacancyProcessor(
        keyword_filter=lambda _text: True,
        analyze_text=AsyncMock(),
        append_to_sheet=AsyncMock(),
        dedupe_state=state,
        registry=registry,
        notify_vacancy=AsyncMock(),
    )
    processor._process_claimed = AsyncMock(return_value=True)

    saved = asyncio.run(
        processor.process_message(
            'Go vacancy',
            'Go vacancy',
            'https://t.me/jobs/42',
            datetime(2026, 7, 22, tzinfo=timezone.utc),
            'jobs',
            require_complete=True,
            strict_delivery=True,
        )
    )

    assert saved
    processor._process_claimed.assert_awaited_once()
    assert state.released == ['worker-claim']


def test_processor_passes_metadata_and_marks_stable_id(monkeypatch) -> None:
    async def no_delay(_seconds: float) -> None:
        return None

    async def analyze_text(_text: str):
        return validate_analysis_result(valid_payload())

    received = {}

    async def successful_export(**kwargs) -> bool:
        received.update(kwargs)
        return True

    monkeypatch.setattr("tg_vacancy_bot.pipeline.processor.asyncio.sleep", no_delay)
    state = DedupeStateSpy()
    published_at = datetime(2026, 7, 22, 15, 30, tzinfo=timezone.utc)
    processor = VacancyProcessor(
        keyword_filter=lambda _text: True,
        analyze_text=analyze_text,
        append_to_sheet=successful_export,
        dedupe_state=state,
    )

    saved = asyncio.run(
        processor.process_message(
            "Go vacancy",
            "Raw Go vacancy",
            "https://t.me/RemoteGeekJob/40909",
            published_at,
            "RemoteGeekJob",
        )
    )

    assert saved
    assert received["vacancy_id"] == "remotegeekjob_40909"
    assert received["published_at"] is published_at
    assert received["channel_name"] == "RemoteGeekJob"
    assert state.marked[0][2] == "remotegeekjob_40909"


def test_processor_skips_candidate_profile_before_llm(monkeypatch) -> None:
    async def no_delay(_seconds: float) -> None:
        return None

    async def analyze_text(_text: str):
        raise AssertionError("candidate profile should not be sent to LLM")

    async def successful_export(**_kwargs) -> bool:
        raise AssertionError("candidate profile should not be exported")

    monkeypatch.setattr("tg_vacancy_bot.pipeline.processor.asyncio.sleep", no_delay)
    state = DedupeStateSpy()
    processor = VacancyProcessor(
        keyword_filter=lambda _text: True,
        analyze_text=analyze_text,
        append_to_sheet=successful_export,
        dedupe_state=state,
    )

    saved = asyncio.run(
        processor.process_message(
            "Senior Golang Developer\nОпыт работы: 8 лет\nМой стек: Go, Kafka",
            "Senior Golang Developer\nОпыт работы: 8 лет\nМой стек: Go, Kafka",
            "https://t.me/myjobit/125461",
            datetime(2026, 7, 22, tzinfo=timezone.utc),
            "myjobit",
        )
    )

    assert not saved
    assert state.marked == []
    assert processor.keyword_matches == 1
    assert processor.saved_matches == 0


def test_processor_notifies_before_successful_sheet_export(monkeypatch) -> None:
    async def no_delay(_seconds: float) -> None:
        return None

    async def analyze_text(_text: str):
        return validate_analysis_result(valid_payload())

    calls = []

    async def successful_export(**_kwargs) -> bool:
        calls.append("sheet")
        return True

    async def notify_vacancy(**kwargs) -> bool:
        calls.append("notify")
        assert kwargs["vacancy_id"] == "jobs_42"
        return True

    monkeypatch.setattr("tg_vacancy_bot.pipeline.processor.asyncio.sleep", no_delay)
    processor = VacancyProcessor(
        keyword_filter=lambda _text: True,
        analyze_text=analyze_text,
        append_to_sheet=successful_export,
        notify_vacancy=notify_vacancy,
    )

    assert asyncio.run(
        processor.process_message(
            "Go vacancy",
            "Go vacancy",
            "https://t.me/jobs/42",
            datetime(2026, 7, 22, tzinfo=timezone.utc),
            "jobs",
        )
    )
    assert calls == ["notify", "sheet"]


def test_processor_notifies_when_sheet_export_fails(monkeypatch) -> None:
    async def no_delay(_seconds: float) -> None:
        return None

    async def analyze_text(_text: str):
        return validate_analysis_result(valid_payload())

    async def failed_export(**_kwargs) -> bool:
        return False

    notified = []

    async def notify_vacancy(**_kwargs) -> bool:
        notified.append(True)
        return True

    monkeypatch.setattr("tg_vacancy_bot.pipeline.processor.asyncio.sleep", no_delay)
    processor = VacancyProcessor(
        keyword_filter=lambda _text: True,
        analyze_text=analyze_text,
        append_to_sheet=failed_export,
        notify_vacancy=notify_vacancy,
    )

    assert asyncio.run(
        processor.process_message(
            "Go vacancy",
            "Go vacancy",
            "https://t.me/jobs/42",
            datetime(2026, 7, 22, tzinfo=timezone.utc),
            "jobs",
        )
    )
    assert notified == [True]


def test_processor_marks_export_when_notifier_fails(monkeypatch) -> None:
    async def no_delay(_seconds: float) -> None:
        return None

    async def analyze_text(_text: str):
        return validate_analysis_result(valid_payload())

    async def successful_export(**_kwargs) -> bool:
        return True

    async def failing_notifier(**_kwargs) -> bool:
        raise RuntimeError("notification failed")

    class Recorder:
        def __init__(self) -> None:
            self.events = []

        def record_metric(self, event, component='pipeline', reason=None) -> None:
            self.events.append((event, component, reason))

    monkeypatch.setattr("tg_vacancy_bot.pipeline.processor.asyncio.sleep", no_delay)
    state = DedupeStateSpy()
    recorder = Recorder()
    processor = VacancyProcessor(
        keyword_filter=lambda _text: True,
        analyze_text=analyze_text,
        append_to_sheet=successful_export,
        dedupe_state=state,
        notify_vacancy=failing_notifier,
        event_recorder=recorder,
    )

    assert asyncio.run(
        processor.process_message(
            "Go vacancy",
            "Go vacancy",
            "https://t.me/jobs/42",
            datetime(2026, 7, 22, tzinfo=timezone.utc),
            "jobs",
        )
    )
    assert len(state.marked) == 1
    assert ('processing_error', 'telegram', 'notification_error') in recorder.events


def test_processor_succeeds_when_notifier_returns_false(monkeypatch) -> None:
    async def no_delay(_seconds: float) -> None:
        return None

    async def analyze_text(_text: str):
        return validate_analysis_result(valid_payload())

    async def successful_export(**_kwargs) -> bool:
        return True

    async def unsuccessful_notifier(**_kwargs) -> bool:
        return False

    class Recorder:
        def __init__(self) -> None:
            self.events = []

        def record_metric(self, event, component='pipeline', reason=None) -> None:
            self.events.append((event, component, reason))

    monkeypatch.setattr("tg_vacancy_bot.pipeline.processor.asyncio.sleep", no_delay)
    recorder = Recorder()
    processor = VacancyProcessor(
        keyword_filter=lambda _text: True,
        analyze_text=analyze_text,
        append_to_sheet=successful_export,
        notify_vacancy=unsuccessful_notifier,
        event_recorder=recorder,
    )

    assert asyncio.run(
        processor.process_message(
            "Go vacancy",
            "Go vacancy",
            "https://t.me/jobs/42",
            datetime(2026, 7, 22, tzinfo=timezone.utc),
            "jobs",
        )
    )
    assert ('processing_error', 'telegram', 'notification_error') in recorder.events


def test_grouped_repost_skips_second_sheet_row_and_notification(
    monkeypatch, tmp_path
) -> None:
    async def no_delay(_seconds: float) -> None:
        return None

    async def analyze_text(_text: str):
        return validate_analysis_result(valid_payload())

    exports = []
    notifications = []

    async def export(**kwargs) -> bool:
        exports.append(kwargs['vacancy_id'])
        return True

    async def notify(**kwargs) -> bool:
        notifications.append(kwargs['vacancy_id'])
        return True

    monkeypatch.setattr("tg_vacancy_bot.pipeline.processor.asyncio.sleep", no_delay)
    processor = VacancyProcessor(
        keyword_filter=lambda _text: True,
        analyze_text=analyze_text,
        append_to_sheet=export,
        notify_vacancy=notify,
        group_store=VacancyGroupStore(str(tmp_path / 'groups.sqlite3'), 14),
    )
    published = datetime(2026, 7, 22, tzinfo=timezone.utc)

    assert asyncio.run(
        processor.process_message(
            'Go vacancy one',
            'Go vacancy one',
            'https://t.me/jobs_one/1',
            published,
            'jobs_one',
        )
    )
    assert asyncio.run(
        processor.process_message(
            'Go vacancy two',
            'Go vacancy two',
            'https://t.me/jobs_two/2',
            published,
            'jobs_two',
        )
    )
    assert exports == ['jobs_one_1']
    assert notifications == ['jobs_one_1']


def test_exact_dedupe_still_blocks_llm_and_records_second_source(
    monkeypatch, tmp_path
) -> None:
    async def no_delay(_seconds: float) -> None:
        return None

    analyzed = 0
    exports = []

    async def analyze_text(_text: str):
        nonlocal analyzed
        analyzed += 1
        return validate_analysis_result(valid_payload())

    async def export(**kwargs) -> bool:
        exports.append(kwargs['vacancy_id'])
        return True

    monkeypatch.setattr("tg_vacancy_bot.pipeline.processor.asyncio.sleep", no_delay)
    groups = VacancyGroupStore(str(tmp_path / 'groups.sqlite3'), 14)
    processor = VacancyProcessor(
        keyword_filter=lambda _text: True,
        analyze_text=analyze_text,
        append_to_sheet=export,
        dedupe_state=JsonlDedupeState(tmp_path / 'state.jsonl', 30),
        group_store=groups,
    )
    published = datetime(2026, 7, 22, tzinfo=timezone.utc)

    assert asyncio.run(
        processor.process_message(
            'same Go vacancy',
            'same Go vacancy',
            'https://t.me/jobs_one/1',
            published,
            'jobs_one',
        )
    )
    assert not asyncio.run(
        processor.process_message(
            'same Go vacancy',
            'same Go vacancy',
            'https://t.me/jobs_two/2',
            published,
            'jobs_two',
        )
    )
    assert analyzed == 1
    assert exports == ['jobs_one_1']
    group = groups.list_groups()[0]
    assert len(groups.get_group(group['group_id'])['publications']) == 2
