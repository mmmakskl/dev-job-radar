"""
Основной модуль системы агрегации вакансий из Telegram
Использует Telethon для мониторинга каналов и обработки новых сообщений
"""

import asyncio
import argparse
import hashlib
import hmac
import json
import logging
import os
import sys
import tempfile
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from telethon import TelegramClient, events, utils

from tg_vacancy_bot import config
from tg_vacancy_bot.admin.alerts import AlertDispatcher
from tg_vacancy_bot.admin.control import (
    claim_action,
    finish_action,
    recover_running_actions,
)
from tg_vacancy_bot.admin.settings import SettingsStore
from tg_vacancy_bot.channel_sync import fetch_folder_channels
from tg_vacancy_bot.admin.telemetry import TelemetryStore
from tg_vacancy_bot.llm.universal import (
    analyze_ingestion_text,
    go_projection_accepted,
    mistral_cooldown_remaining,
)
from tg_vacancy_bot.logging_config import configure_logging
from tg_vacancy_bot.pipeline.dedupe_state import JsonlDedupeState
from tg_vacancy_bot.pipeline.prefilter import contains_keywords, universal_prefilter
from tg_vacancy_bot.pipeline.processor import VacancyProcessor
from tg_vacancy_bot.pipeline.processor import ProcessingIncomplete
from tg_vacancy_bot.registry import VacancyRegistry
from tg_vacancy_bot.runtime import (
    install_shutdown_signal_handlers,
    wait_for_disconnect_or_shutdown,
)
from tg_vacancy_bot.storage.sheets import (
    export_to_google_sheet_once,
    get_existing_links,
)
from tg_vacancy_bot.storage.vacancy_groups import VacancyGroupStore
from tg_vacancy_bot.telegram.links import (
    get_event_channel_name,
    get_event_message_link,
    get_message_channel_name,
    get_message_link,
    build_vacancy_id,
)
from tg_vacancy_bot.telegram.candidate_notifier import (
    build_candidate_notifier,
)
from tg_vacancy_bot.telegram.delivery_gate import (
    collector_lease,
    recovery_session,
    set_delivery_hold,
)

# Настройка логирования
configure_logging(
    log_format='%(asctime)s [%(levelname)s] %(message)s',
    date_format='%Y-%m-%d %H:%M:%S',
    data_dir=config.DATA_DIR,
)

# Инициализация клиента
client = TelegramClient(config.SESSION_NAME, config.API_ID, config.API_HASH)

dedupe_state = JsonlDedupeState(
    path=config.STATE_FILE_PATH,
    ttl_days=config.TEXT_HASH_TTL_DAYS,
)


def build_live_notifier():
    """Creates the sole vacancy publication path: an interactive Bot API card."""
    return build_candidate_notifier()


processor = VacancyProcessor(
    keyword_filter=(
        (lambda text: contains_keywords(text, config.KEYWORD_FILTER))
        if config.LEGACY_GO_ANALYSIS
        else universal_prefilter
    ),
    analyze_text=analyze_ingestion_text,
    registry=VacancyRegistry(config.CANDIDATE_BOT_DB_PATH),
    append_to_sheet=export_to_google_sheet_once,
    dedupe_state=dedupe_state,
    notify_vacancy=build_live_notifier(),
    exclude_keywords=config.EXCLUDE_KEYWORDS,
    event_recorder=TelemetryStore(config.DATA_DIR),
    group_store=VacancyGroupStore(
        config.VACANCY_GROUPS_DB_PATH,
        config.VACANCY_GROUP_WINDOW_DAYS,
    ),
)

message_queue: asyncio.Queue["LiveMessageJob"] = asyncio.Queue(
    maxsize=config.LIVE_QUEUE_MAXSIZE,
)
QUEUE_WARNING_THRESHOLD = max(1, int(config.LIVE_QUEUE_MAXSIZE * 0.8))
SHUTDOWN_TIMEOUT_SECONDS = 30
received_messages = 0
accepting_messages = True
alert_dispatcher: AlertDispatcher | None = None
queue_overflow_event = asyncio.Event()
BACKFILL_REQUIRED_NAME = 'live-backfill-required'
LIVE_GUARD_NAME = 'live-active-guard'
REPLAY_MESSAGE_TIMEOUT_SECONDS = 30
REPLAY_TOTAL_DEADLINE_SECONDS = 21600
first_received_at = datetime.now(timezone.utc)
queue_dropped = 0
recovery_mode = False
recovery_failure_event = asyncio.Event()
inflight_links: set[str] = set()
source_targets: list[str | int] = []


def _backfill_marker() -> Path:
    return Path(config.DATA_DIR or 'data') / 'admin' / BACKFILL_REQUIRED_NAME


def _live_guard() -> Path:
    return Path(config.DATA_DIR or 'data') / 'admin' / LIVE_GUARD_NAME


def arm_live_guard(since: datetime, sources: list[str | int]) -> None:
    """Durably protect the complete listener interval before accepting events."""
    guard = _live_guard()
    new_keys = {_replay_key(s) for s in sources}
    if guard.exists():
        try:
            existing = json.loads(guard.read_text(encoding='utf-8'))
            old_keys = set(existing['sources'])
            since = datetime.fromisoformat(existing['since'])
        except (ValueError, KeyError, TypeError) as error:
            raise ProcessingIncomplete('replay_marker_invalid') from error
        if not old_keys <= new_keys:
            raise ProcessingIncomplete('replay_source_set_changed')
        if old_keys == new_keys:
            return
    guard.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=guard.parent, prefix='.live-guard-')
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            json.dump(
                {
                    'since': since.replace(microsecond=0).isoformat(),
                    'sources': sorted(new_keys),
                },
                stream,
            )
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, guard)
        directory = os.open(guard.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _delivery_hold() -> Path:
    return Path(config.DATA_DIR or 'data') / 'candidate-delivery.hold'


async def hold_delivery() -> None:
    """Wait for any already-started delivery before placing the hold."""
    task = asyncio.create_task(asyncio.to_thread(set_delivery_hold, _delivery_hold()))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        task.result()
        raise


def _replay_key(value: str | int) -> str:
    return hmac.new(
        config.API_HASH.encode(), str(value).encode(), hashlib.sha256
    ).hexdigest()


def mark_backfill_required(
    since: datetime | None = None,
    *,
    pending_links: list[str] | None = None,
    sources: list[str | int] | None = None,
) -> None:
    """Persist an overflow replay boundary without storing message content."""
    marker = _backfill_marker()
    marker.parent.mkdir(parents=True, exist_ok=True)
    set_delivery_hold(
        _delivery_hold(),
        protected_action=lambda: _write_backfill_marker(
            marker, since, pending_links=pending_links, sources=sources
        ),
    )


def _write_backfill_marker(
    marker: Path,
    since: datetime | None,
    *,
    pending_links: list[str] | None,
    sources: list[str | int] | None,
) -> None:
    """Write the marker while the hold gate excludes delivery and release."""
    boundary = (since or first_received_at).replace(microsecond=0)
    pending = {_replay_key(link) for link in (pending_links or [])}
    source_keys = {_replay_key(source) for source in (sources or [])}
    if marker.exists():
        try:
            previous = json.loads(marker.read_text(encoding='utf-8'))
            boundary = min(boundary, datetime.fromisoformat(previous['since']))
            pending.update(previous.get('pending', []))
            source_keys.update(previous.get('sources', []))
        except (ValueError, KeyError, TypeError) as error:
            raise RuntimeError('prior backfill marker invalid') from error
    descriptor, temporary_name = tempfile.mkstemp(
        dir=marker.parent, prefix='.backfill-'
    )
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            json.dump(
                {
                    'since': boundary.isoformat(),
                    'pending': sorted(pending),
                    'sources': sorted(source_keys),
                },
                stream,
            )
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_name, marker)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)
    directory = os.open(marker.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def backfill_since(override: datetime | None = None) -> datetime:
    """Read the persisted boundary; old empty markers need an explicit boundary."""
    markers = [path for path in (_backfill_marker(), _live_guard()) if path.exists()]
    if not markers:
        raise RuntimeError('No live backfill marker exists')
    if override is not None and override.tzinfo is None:
        raise RuntimeError('Backfill boundary must include UTC offset')
    boundaries = []
    for marker in markers:
        try:
            payload = json.loads(marker.read_text(encoding='utf-8'))
            boundary = datetime.fromisoformat(payload['since'])
        except (ValueError, KeyError, TypeError):
            if override is None or marker == _live_guard():
                raise RuntimeError('Legacy backfill marker requires --since') from None
            boundary = override
        if boundary.tzinfo is None:
            raise RuntimeError('Backfill boundary must include UTC offset')
        boundaries.append(boundary)
    if override is not None:
        boundaries.append(override)
    return min(boundaries).replace(microsecond=0)


def ensure_backfill_clear() -> None:
    """Require manual reconciliation before resuming after queue loss."""
    if _backfill_marker().exists() or _live_guard().exists():
        raise RuntimeError('Live backfill required before resuming collection')


def recovery_requested(cli_flag: bool) -> bool:
    """Replay a persisted guard before managed-service collection resumes."""
    return cli_flag or _backfill_marker().exists() or _live_guard().exists()


@dataclass
class ReplayProgress:
    """Volatile offset for a retry in the same attached Telegram session."""

    source_index: int = 0
    offset_id: int = 0
    pending_keys: set[str] | None = None
    counts: dict[str, int] = field(
        default_factory=lambda: {'scanned': 0, 'processed': 0, 'sources': 0}
    )


async def replay_overflow_history(
    telegram: TelegramClient,
    sources: list[str | int],
    since: datetime,
    until: datetime,
    replay_processor: VacancyProcessor,
    *,
    max_messages: int,
    allow_legacy_marker: bool = False,
    progress: ReplayProgress | None = None,
) -> dict[str, int]:
    """Replay a bounded Telegram window through the existing idempotent pipeline."""
    since = since.replace(microsecond=0)
    if max_messages < 1 or since >= until:
        raise ValueError('Invalid replay window or message limit')
    progress = progress or ReplayProgress()
    marker_pending: set[str] = set()
    for marker_path in (_backfill_marker(), _live_guard()):
        if not marker_path.exists():
            continue
        marker_text = marker_path.read_text(encoding='utf-8')
        try:
            marker = json.loads(marker_text)
        except (ValueError, TypeError) as error:
            if (
                allow_legacy_marker
                and marker_path == _backfill_marker()
                and not marker_text.strip()
            ):
                marker = {}
            else:
                raise ProcessingIncomplete('replay_marker_invalid') from error
        source_keys = set(marker.get('sources', []))
        if source_keys and not source_keys <= {
            _replay_key(source) for source in sources
        }:
            raise ProcessingIncomplete('replay_source_set_changed')
        marker_pending.update(marker.get('pending', []))
    if progress.pending_keys is None:
        progress.pending_keys = marker_pending
    counts = progress.counts
    for source_index in range(progress.source_index, len(sources)):
        source = sources[source_index]
        # Telegram history offsets have second-level granularity. Overlap the
        # attachment second; durable dedupe absorbs any event seen twice.
        try:
            history_options = {
                'offset_date': until + timedelta(seconds=2),
                'reverse': False,
            }
            if progress.offset_id:
                history_options['offset_id'] = progress.offset_id
            messages = telegram.iter_messages(
                source,
                **history_options,
            )
        except Exception as error:
            logging.error(
                'Replay source could not be opened (%s)', type(error).__name__
            )
            raise ProcessingIncomplete('replay_source_error') from None
        while True:
            if queue_overflow_event.is_set():
                raise ProcessingIncomplete('replay_queue_overflow')
            try:
                message = await asyncio.wait_for(
                    anext(messages), timeout=REPLAY_MESSAGE_TIMEOUT_SECONDS
                )
            except StopAsyncIteration:
                break
            except asyncio.TimeoutError as error:
                raise ProcessingIncomplete('replay_source_timeout') from error
            except Exception as error:
                logging.error('Replay source read failed (%s)', type(error).__name__)
                raise ProcessingIncomplete('replay_source_error') from None
            published = message.date
            if published.tzinfo is None:
                published = published.replace(tzinfo=timezone.utc)
            if published < since:
                break
            if published >= until:
                continue
            if counts['scanned'] >= max_messages:
                raise ProcessingIncomplete('replay_message_limit')
            try:
                link = get_message_link(message)
                saved = await replay_processor.process_message(
                    message.text or '',
                    message.text or '',
                    link,
                    published,
                    get_message_channel_name(message),
                    require_complete=True,
                    strict_delivery=True,
                )
                await ensure_delivery_complete(
                    replay_processor, link, publication_expected=saved
                )
                progress.pending_keys.discard(_replay_key(link))
                counts['scanned'] += 1
                counts['processed'] += int(saved)
                progress.offset_id = message.id if isinstance(message.id, int) else 0
            except ProcessingIncomplete:
                raise
            except Exception as error:
                logging.error('Replay post failed (%s)', type(error).__name__)
                raise ProcessingIncomplete('replay_source_error') from None
        counts['sources'] += 1
        progress.source_index = source_index + 1
        progress.offset_id = 0
        if counts['sources'] % 10 == 0 or counts['sources'] == len(sources):
            logging.info(
                'Replay progress: sources=%d/%d scanned=%d processed=%d',
                counts['sources'],
                len(sources),
                counts['scanned'],
                counts['processed'],
            )
    if progress.pending_keys:
        raise ProcessingIncomplete('replay_known_posts_missing')
    return counts


async def ensure_delivery_complete(
    replay_processor: VacancyProcessor,
    post_link: str,
    *,
    publication_expected: bool = True,
) -> None:
    """Do not treat an uncertain channel send as a completed replay."""
    registry = getattr(replay_processor, 'registry', None)
    if registry is None:
        return
    vacancy_id = build_vacancy_id(post_link)
    state = await asyncio.to_thread(
        registry.candidates.channel_delivery_state,
        vacancy_id,
    )
    if state == 'sending':
        raise ProcessingIncomplete('delivery_incomplete')
    if state == 'pending' and publication_expected:
        lookup = getattr(registry, 'get', None)
        if callable(lookup):
            stored = await asyncio.to_thread(lookup, vacancy_id)
            if (
                stored is not None
                and stored.decision is not None
                and not go_projection_accepted(stored.decision)
            ):
                return
        raise ProcessingIncomplete('delivery_incomplete')


async def _wait_for_mistral_cooldown(
    shutdown_event: asyncio.Event, cooldown_seconds: float
) -> bool:
    """Wait for cooldown expiry or return early when shutdown is requested."""
    try:
        await asyncio.wait_for(
            shutdown_event.wait(), timeout=max(0.0, cooldown_seconds)
        )
    except asyncio.TimeoutError:
        return False
    return True


async def _wait_for_mistral_retry(
    telemetry: TelemetryStore,
    shutdown_event: asyncio.Event,
    retry_after_seconds: float,
    *,
    report_degraded: bool = True,
    recovery_heartbeat_active: asyncio.Event | None = None,
) -> bool:
    """Wait for a provider cooldown while keeping recovery health observable."""
    cooldown = max(retry_after_seconds, mistral_cooldown_remaining())
    deadline = asyncio.get_running_loop().time() + cooldown
    while True:
        if report_degraded:
            if recovery_heartbeat_active is not None:
                recovery_heartbeat_active.set()
            await asyncio.to_thread(
                telemetry.heartbeat,
                status='degraded',
                degraded_reason='mistral_quota_recovery',
                settings_revision=config.SETTINGS_REVISION,
            )
        remaining = max(
            deadline - asyncio.get_running_loop().time(),
            mistral_cooldown_remaining(),
        )
        if remaining <= 0:
            return False
        if await _wait_for_mistral_cooldown(shutdown_event, min(remaining, 60)):
            return True


async def _publish_recovery_heartbeat(
    telemetry: TelemetryStore,
    recovery_active: asyncio.Event,
    recovery_complete: asyncio.Event,
    shutdown_event: asyncio.Event,
) -> None:
    while not recovery_complete.is_set() and not shutdown_event.is_set():
        if not recovery_active.is_set():
            active_wait = asyncio.create_task(recovery_active.wait())
            complete_wait = asyncio.create_task(recovery_complete.wait())
            shutdown_wait = asyncio.create_task(shutdown_event.wait())
            waiters = (active_wait, complete_wait, shutdown_wait)
            done, pending = await asyncio.wait(
                waiters, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if active_wait not in done:
                return
        if recovery_complete.is_set() or shutdown_event.is_set():
            return
        await asyncio.to_thread(
            telemetry.heartbeat,
            status='degraded',
            degraded_reason='live_backfill_recovery',
            settings_revision=config.SETTINGS_REVISION,
        )
        try:
            await asyncio.wait_for(recovery_complete.wait(), timeout=30)
        except asyncio.TimeoutError:
            continue


async def attach_listener_and_replay(
    telegram: TelegramClient,
    sources: list[str | int],
    since: datetime,
    replay_processor: VacancyProcessor,
    *,
    max_messages: int,
    allow_legacy_marker: bool = False,
    deadline_seconds: float | None = None,
    telemetry: TelemetryStore | None = None,
    shutdown_event: asyncio.Event | None = None,
    recovery_heartbeat_active: asyncio.Event | None = None,
) -> dict[str, int] | None:
    """Attach intake first so Telegram posts arriving during replay enter the queue."""
    telegram.add_event_handler(handle_new_message, events.NewMessage(chats=sources))
    if recovery_heartbeat_active is not None:
        recovery_heartbeat_active.set()
    progress = ReplayProgress()
    while True:
        attached_at = datetime.now(timezone.utc)
        try:
            return await asyncio.wait_for(
                replay_overflow_history(
                    telegram,
                    sources,
                    since,
                    attached_at,
                    replay_processor,
                    max_messages=max_messages,
                    allow_legacy_marker=allow_legacy_marker,
                    progress=progress,
                ),
                timeout=(
                    deadline_seconds
                    if deadline_seconds is not None
                    else REPLAY_TOTAL_DEADLINE_SECONDS
                ),
            )
        except ProcessingIncomplete as error:
            if (
                error.retry_after_seconds is None
                or telemetry is None
                or shutdown_event is None
            ):
                raise
            logging.warning(
                'AI request paused history replay; resuming from the last completed message in this session.'
            )
            if await _wait_for_mistral_retry(
                telemetry,
                shutdown_event,
                error.retry_after_seconds,
                recovery_heartbeat_active=recovery_heartbeat_active,
            ):
                return None
        except asyncio.TimeoutError as error:
            raise ProcessingIncomplete('replay_deadline') from error


async def finish_overflow_recovery(
    queue: asyncio.Queue, *, timeout: float = 60
) -> None:
    """Release the live hold only after replay and queued intake finish cleanly."""
    try:
        await asyncio.wait_for(queue.join(), timeout=timeout)
    except asyncio.TimeoutError as error:
        raise ProcessingIncomplete('replay_queue_drain_timeout') from error
    if queue_overflow_event.is_set() or recovery_failure_event.is_set():
        raise ProcessingIncomplete('replay_live_intake_incomplete')
    if _backfill_marker().exists():
        await asyncio.to_thread(_backfill_marker().unlink)


@dataclass(frozen=True)
class LiveMessageJob:
    """Данные Telegram-сообщения, необходимые общему processor."""

    text: str
    raw_text: str
    post_link: str
    published_at: datetime
    channel_name: str
    received_monotonic: float


async def handle_new_message(event):
    """Быстро ставит новое Telegram-сообщение в очередь."""
    global received_messages, accepting_messages, first_received_at, queue_dropped
    if not accepting_messages:
        logging.info("Не принимаем новое Telegram-сообщение: выполняется остановка")
        return
    received_messages += 1
    message = event.message
    published_at = message.date
    if published_at.tzinfo is None:
        published_at = published_at.replace(tzinfo=timezone.utc)
    first_received_at = min(first_received_at, published_at)
    text = message.text or ''
    post_link = get_event_message_link(event)
    raw_text = event.raw_text or text
    job = LiveMessageJob(
        text=text,
        raw_text=raw_text,
        post_link=post_link,
        published_at=published_at,
        channel_name=get_event_channel_name(event),
        received_monotonic=time.monotonic(),
    )

    try:
        message_queue.put_nowait(job)
    except asyncio.QueueFull:
        accepting_messages = False
        queue_dropped += 1
        try:
            pending_links = [item.post_link for item in message_queue._queue]
            pending_links.extend(inflight_links)
            pending_links.append(job.post_link)
            persist_task = asyncio.create_task(
                asyncio.to_thread(
                    mark_backfill_required,
                    first_received_at,
                    pending_links=pending_links,
                    sources=source_targets,
                )
            )
            try:
                await asyncio.shield(persist_task)
            except asyncio.CancelledError:
                while not persist_task.done():
                    try:
                        await asyncio.shield(persist_task)
                    except asyncio.CancelledError:
                        continue
                persist_task.result()
                raise
        except (OSError, RuntimeError):
            logging.exception('Не удалось записать маркер обязательного backfill')
        finally:
            queue_overflow_event.set()
        logging.error(
            "Live-очередь заполнена (%d/%d), сборщик останавливается; необходим backfill",
            message_queue.qsize(),
            message_queue.maxsize,
        )
        processor._metric('skipped_invalid', 'telegram', 'live_queue_full')
        processor._metric('live_queue_dropped', 'telegram')
        if alert_dispatcher is not None:
            await alert_dispatcher.check(
                monitoring_enabled=config.MONITORING_ENABLED,
                queue_size=message_queue.qsize(),
                queue_maxsize=message_queue.maxsize,
                queue_warning_percent=config.ALERT_QUEUE_WARNING_PERCENT,
                error_streak_threshold=config.ALERT_ERROR_STREAK_THRESHOLD,
                error_window_seconds=config.ALERT_ERROR_WINDOW_SECONDS,
                no_export_seconds=config.ALERT_NO_EXPORT_SECONDS,
                heartbeat_stale_seconds=config.ALERT_HEARTBEAT_STALE_SECONDS,
            )
        return

    queue_size = message_queue.qsize()
    logging.info(
        "Сообщение поставлено в live-очередь (размер: %d)",
        queue_size,
    )
    if queue_size >= QUEUE_WARNING_THRESHOLD:
        logging.warning(
            "Live-очередь заполнена на 80%% или более: %d/%d",
            queue_size,
            message_queue.maxsize,
        )


async def live_worker(
    worker_id: int,
    telemetry: TelemetryStore | None = None,
    shutdown_event: asyncio.Event | None = None,
    mistral_retry_lock: asyncio.Lock | None = None,
    recovery_heartbeat_active: asyncio.Event | None = None,
) -> None:
    """Последовательно обрабатывает сообщения из live-очереди."""
    telemetry = telemetry or TelemetryStore(config.DATA_DIR)
    shutdown_event = shutdown_event or asyncio.Event()
    mistral_retry_lock = mistral_retry_lock or asyncio.Lock()
    logging.info("Live worker %d запущен", worker_id)
    while True:
        job = await message_queue.get()
        inflight_links.add(job.post_link)
        try:
            logging.info(
                "Live worker %d обрабатывает сообщение",
                worker_id,
            )

            async def process_job() -> None:
                await processor.process_message(
                    job.text,
                    job.raw_text,
                    job.post_link,
                    job.published_at,
                    job.channel_name,
                    require_complete=True,
                    strict_delivery=recovery_mode,
                )
                if recovery_mode:
                    await ensure_delivery_complete(processor, job.post_link)

            try:
                await process_job()
            except ProcessingIncomplete as error:
                if error.retry_after_seconds is None:
                    raise
                async with mistral_retry_lock:
                    retry_error = error
                    while True:
                        cooldown = max(
                            retry_error.retry_after_seconds or 0,
                            mistral_cooldown_remaining(),
                        )
                        if cooldown > 0 and await _wait_for_mistral_retry(
                            telemetry,
                            shutdown_event,
                            cooldown,
                            report_degraded=recovery_mode,
                            recovery_heartbeat_active=recovery_heartbeat_active,
                        ):
                            raise ProcessingIncomplete('mistral_retry_interrupted')
                        try:
                            await process_job()
                            break
                        except ProcessingIncomplete as retry_failure:
                            if retry_failure.retry_after_seconds is None:
                                raise
                            retry_error = retry_failure
        except Exception:
            persist_task = asyncio.create_task(
                asyncio.to_thread(
                    mark_backfill_required,
                    first_received_at,
                    pending_links=[job.post_link],
                    sources=source_targets,
                )
            )
            try:
                await asyncio.shield(persist_task)
            except asyncio.CancelledError:
                while not persist_task.done():
                    try:
                        await asyncio.shield(persist_task)
                    except asyncio.CancelledError:
                        continue
                persist_task.result()
                raise
            except Exception:
                logging.error(
                    'Backfill marker could not be saved; the recovery boundary '
                    'is unknown and delivery must remain held for investigation.'
                )
                raise
            finally:
                recovery_failure_event.set()
            processor._metric('processing_error', 'telegram')
            logging.exception(
                "Ошибка live worker %d при обработке сообщения",
                worker_id,
            )
        finally:
            inflight_links.discard(job.post_link)
            try:
                TelemetryStore(config.DATA_DIR).record(
                    'live_processing_latency',
                    duration_ms=max(
                        0, round((time.monotonic() - job.received_monotonic) * 1000)
                    ),
                )
            except Exception:
                logging.exception('Не удалось записать метрику задержки live-обработки')
            message_queue.task_done()


async def stop_workers(worker_tasks: list[asyncio.Task]) -> bool:
    """Даёт очереди завершиться и затем корректно отменяет workers."""
    if not worker_tasks:
        return message_queue.empty()

    drained = False
    logging.info(
        "Ожидаем завершения live-очереди (%d сообщений)...",
        message_queue.qsize(),
    )
    try:
        await asyncio.wait_for(
            message_queue.join(),
            timeout=SHUTDOWN_TIMEOUT_SECONDS,
        )
        drained = True
    except asyncio.TimeoutError:
        logging.warning(
            "Таймаут остановки: в live-очереди осталось %d сообщений",
            message_queue.qsize(),
        )
    finally:
        for task in worker_tasks:
            task.cancel()
        await asyncio.gather(*worker_tasks, return_exceptions=True)
        logging.info("Live workers остановлены")
    return drained


async def monitor_admin_control(
    shutdown_event: asyncio.Event,
    telemetry: TelemetryStore,
    store: SettingsStore,
) -> str | None:
    """Execute Telegram actions through the bot-owned Telethon session."""
    while not shutdown_event.is_set():
        requested = claim_action(config.DATA_DIR)
        if requested:
            action = requested['action']
            try:
                counts: dict[str, int] = {}
                if action == 'history':
                    shutdown_event.set()
                    return f"history:{requested['id']}"
                if action == 'sync_channels':
                    folder = store.load().telegram.folder_name
                    channels = await fetch_folder_channels(client, folder)
                    counts = store.sync_folder(channels)
                elif action == 'verify_source':
                    source = store.get_source(requested['target_id'])
                    target = source['username'] or int(source['telegram_id'])
                    entity = await client.get_entity(target)
                    store.mark_source_verified(
                        source['id'],
                        telegram_id=utils.get_peer_id(entity),
                        username=getattr(entity, 'username', None),
                        title=getattr(entity, 'title', None),
                        chat_type=(
                            'group'
                            if getattr(entity, 'megagroup', False)
                            else 'channel'
                        ),
                    )
                    counts = {'received': 1, 'updated': 1}
                finish_action(
                    requested['id'],
                    succeeded=True,
                    data_dir=config.DATA_DIR,
                    counts=counts,
                )
                telemetry.record('action_succeeded', action=action)
                logging.info('Команда админ-панели завершена: %s', action)
                shutdown_event.set()
                return action
            except Exception:
                if action == 'verify_source' and requested.get('target_id'):
                    store.mark_source_invalid(requested['target_id'])
                finish_action(
                    requested['id'],
                    succeeded=False,
                    data_dir=config.DATA_DIR,
                    error='Операция не выполнена; проверьте подключение Telegram и повторите.',
                    counts={'failed': 1},
                )
                telemetry.record('action_failed', action=action)
                logging.exception('Команда админ-панели не выполнена: %s', action)
        await asyncio.sleep(2)
    return None


async def publish_heartbeat(
    telemetry: TelemetryStore,
    shutdown_event: asyncio.Event,
) -> None:
    """Publish aggregate counters only; Telegram text never reaches the panel."""
    while not shutdown_event.is_set():
        telemetry.heartbeat(
            status='running',
            settings_revision=config.SETTINGS_REVISION,
            channel_count=len(config.TARGET_CHANNELS),
            queue_size=message_queue.qsize(),
            received_messages=received_messages,
            keyword_matches=processor.keyword_matches,
            saved_matches=processor.saved_matches,
            queue_dropped=queue_dropped,
            queue_oldest_age_ms=(
                max(
                    0,
                    round(
                        (time.monotonic() - message_queue._queue[0].received_monotonic)
                        * 1000
                    ),
                )
                if message_queue.qsize()
                else 0
            ),
        )
        if alert_dispatcher is not None:
            await alert_dispatcher.check(
                monitoring_enabled=config.MONITORING_ENABLED,
                queue_size=message_queue.qsize(),
                queue_maxsize=message_queue.maxsize,
                queue_warning_percent=config.ALERT_QUEUE_WARNING_PERCENT,
                error_streak_threshold=config.ALERT_ERROR_STREAK_THRESHOLD,
                error_window_seconds=config.ALERT_ERROR_WINDOW_SECONDS,
                no_export_seconds=config.ALERT_NO_EXPORT_SECONDS,
                heartbeat_stale_seconds=config.ALERT_HEARTBEAT_STALE_SECONDS,
            )
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=15)
        except asyncio.TimeoutError:
            continue


async def load_legacy_links_or_fail(
    state: JsonlDedupeState, telemetry: TelemetryStore
) -> None:
    """Use the bounded legacy snapshot when available; registry remains authoritative."""
    try:
        state.exported_links.update(await get_existing_links())
    except Exception:
        logging.warning(
            'Legacy Google Sheets snapshot unavailable; continuing degraded'
        )
        try:
            await asyncio.to_thread(
                telemetry.heartbeat,
                status='degraded',
                settings_revision=config.SETTINGS_REVISION,
            )
            telemetry.record('sheets_legacy_read_failed', component='google_sheets')
        except Exception as error:
            logging.error('Sheets startup telemetry failed: %s', type(error).__name__)


async def wait_live_runtime(
    shutdown_event: asyncio.Event,
    critical_tasks: list[asyncio.Task],
    telemetry: TelemetryStore,
    *,
    control_task: asyncio.Task | None = None,
) -> bool:
    """Exit when the connection or any essential background task stops."""
    disconnect_task = asyncio.create_task(
        wait_for_disconnect_or_shutdown(client, shutdown_event),
        name='live-disconnect-or-shutdown',
    )
    overflow_task = asyncio.create_task(
        queue_overflow_event.wait(), name='live-queue-overflow'
    )
    failure_task = asyncio.create_task(
        recovery_failure_event.wait(), name='live-processing-failure'
    )
    try:
        completed, _ = await asyncio.wait(
            [disconnect_task, overflow_task, failure_task, *critical_tasks],
            return_when=asyncio.FIRST_COMPLETED,
        )
        if overflow_task in completed:
            await asyncio.to_thread(
                telemetry.heartbeat,
                status='degraded',
                settings_revision=config.SETTINGS_REVISION,
            )
            raise RuntimeError('Live-очередь переполнена; требуется backfill')
        if failure_task in completed:
            await hold_delivery()
            await asyncio.to_thread(
                telemetry.heartbeat,
                status='degraded',
                settings_revision=config.SETTINGS_REVISION,
            )
            raise RuntimeError('Live-обработка не завершена; требуется backfill')
        if disconnect_task not in completed:
            for critical_task in critical_tasks:
                if critical_task in completed:
                    if critical_task is control_task and shutdown_event.is_set():
                        break
                    await asyncio.to_thread(
                        telemetry.heartbeat,
                        status='degraded',
                        settings_revision=config.SETTINGS_REVISION,
                    )
                    await critical_task
                    raise RuntimeError(
                        f'{critical_task.get_name()} завершился неожиданно'
                    )
        return (
            await disconnect_task if disconnect_task.done() else shutdown_event.is_set()
        )
    finally:
        for task in (disconnect_task, overflow_task, failure_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(
            disconnect_task, overflow_task, failure_task, return_exceptions=True
        )


async def main(
    *,
    recover_overflow: bool = False,
    recovery_since: datetime | None = None,
    max_replay_messages: int = 10000,
    replay_deadline_seconds: int = REPLAY_TOTAL_DEADLINE_SECONDS,
):
    if not config.MONITORING_ENABLED:
        return await _run_main(
            recover_overflow=recover_overflow,
            recovery_since=recovery_since,
            max_replay_messages=max_replay_messages,
            replay_deadline_seconds=replay_deadline_seconds,
        )
    stack = ExitStack()
    task = asyncio.create_task(
        asyncio.to_thread(stack.enter_context, collector_lease(_delivery_hold()))
    )
    try:
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
            task.result()
            raise
        return await _run_main(
            recover_overflow=recover_overflow,
            recovery_since=recovery_since,
            max_replay_messages=max_replay_messages,
            replay_deadline_seconds=replay_deadline_seconds,
        )
    finally:
        stack.close()


async def _run_main(
    *,
    recover_overflow: bool = False,
    recovery_since: datetime | None = None,
    max_replay_messages: int = 10000,
    replay_deadline_seconds: int = REPLAY_TOTAL_DEADLINE_SECONDS,
):
    """Основная функция запуска бота"""
    global accepting_messages, alert_dispatcher, queue_overflow_event
    global first_received_at, queue_dropped, recovery_mode, recovery_failure_event
    global source_targets, inflight_links
    config.validate_required_settings(require_sources=False)
    since = None
    if config.MONITORING_ENABLED:
        if recover_overflow:
            since = backfill_since(recovery_since)
        else:
            ensure_backfill_clear()
    accepting_messages = True
    queue_overflow_event = asyncio.Event()
    recovery_failure_event = asyncio.Event()
    recovery_mode = recover_overflow
    queue_dropped = 0
    first_received_at = datetime.now(timezone.utc)
    inflight_links = set()
    shutdown_event = asyncio.Event()
    telemetry = TelemetryStore(config.DATA_DIR)
    settings = SettingsStore(config.DATA_DIR).load()
    store = SettingsStore(config.DATA_DIR)
    recover_running_actions(config.DATA_DIR)
    removed = telemetry.cleanup(
        logs_days=settings.retention.logs_days,
        errors_days=settings.retention.errors_days,
        operations_days=settings.retention.operations_days,
        metrics_days=settings.retention.metrics_days,
    )
    if any(removed.values()):
        telemetry.record('retention_cleanup', **removed)

    async def send_alert(message: str) -> bool:
        if not config.TELEGRAM_NOTIFY_ENABLED:
            return False
        try:
            await client.send_message(
                config.TELEGRAM_NOTIFY_TARGET,
                f'⚠️ Go Radar: {message}',
                link_preview=False,
            )
        except Exception:
            logging.exception('Не удалось отправить эксплуатационный Telegram-алерт')
            return False
        return True

    alert_dispatcher = AlertDispatcher(
        telemetry=telemetry,
        send=send_alert,
        enabled=(config.ALERTS_ENABLED and config.TELEGRAM_NOTIFY_ENABLED),
        cooldown_seconds=config.ALERT_COOLDOWN_SECONDS,
        data_dir=config.DATA_DIR,
    )
    install_shutdown_signal_handlers(shutdown_event)
    if config.LIVE_QUEUE_MAXSIZE <= 0:
        raise RuntimeError("LIVE_QUEUE_MAXSIZE должен быть больше нуля")
    if config.LIVE_WORKERS <= 0:
        raise RuntimeError("LIVE_WORKERS должен быть больше нуля")

    logging.info("=" * 60)
    logging.info("Система агрегации вакансий из Telegram")
    logging.info("=" * 60)
    logging.info("Отслеживаемых каналов: %d", len(store.active_targets()))
    logging.info(
        "Режим анализа: %s",
        (
            "legacy Go/Golang"
            if config.LEGACY_GO_ANALYSIS
            else "универсальный каталог IT-ролей"
        ),
    )
    if config.TELEGRAM_NOTIFY_ENABLED:
        logging.info(
            "Telegram notifications: enabled (target: %s)",
            '[configured]',
        )
    else:
        logging.info("Telegram notifications: disabled")
    logging.info(
        'Candidate Bot API cards: %s',
        'enabled' if config.CANDIDATE_BOT_ENABLED else 'disabled',
    )
    logging.info(
        "Live-очередь: maxsize=%d, workers=%d",
        config.LIVE_QUEUE_MAXSIZE,
        config.LIVE_WORKERS,
    )
    logging.info("=" * 60)

    worker_tasks: list[asyncio.Task] = []
    control_task: asyncio.Task[str | None] | None = None
    heartbeat_task: asyncio.Task[None] | None = None
    sheet_task: asyncio.Task | None = None
    requested_action: str | None = None
    premium_task: asyncio.Task | None = None
    search_task: asyncio.Task | None = None
    recovery_heartbeat_task: asyncio.Task | None = None
    recovery_complete = asyncio.Event()
    recovery_heartbeat_active = asyncio.Event()
    shutdown_requested = False
    recovery_locks = ExitStack()
    asyncio.current_task().add_done_callback(lambda _: recovery_locks.close())
    try:
        if recover_overflow and config.MONITORING_ENABLED:
            recovery_locks.enter_context(
                recovery_session(_delivery_hold(), exclusive=True)
            )
            await hold_delivery()
        if recover_overflow:
            recovery_heartbeat_task = asyncio.create_task(
                _publish_recovery_heartbeat(
                    telemetry,
                    recovery_heartbeat_active,
                    recovery_complete,
                    shutdown_event,
                ),
                name='recovery-heartbeat',
            )
        if config.MONITORING_ENABLED:
            cooldown = mistral_cooldown_remaining()
            if cooldown > 0:
                await asyncio.to_thread(
                    telemetry.heartbeat,
                    status='degraded',
                    degraded_reason='mistral_quota_recovery',
                    settings_revision=config.SETTINGS_REVISION,
                )
                logging.warning(
                    'Mistral quota cooldown active; recovery will resume in %.0f seconds.',
                    cooldown,
                )
                cooldown_deadline = asyncio.get_running_loop().time() + cooldown
                while True:
                    remaining = cooldown_deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    if await _wait_for_mistral_cooldown(
                        shutdown_event, min(remaining, 60)
                    ):
                        return
                    if cooldown_deadline > asyncio.get_running_loop().time():
                        await asyncio.to_thread(
                            telemetry.heartbeat,
                            status='degraded',
                            degraded_reason='mistral_quota_recovery',
                            settings_revision=config.SETTINGS_REVISION,
                        )
        await client.start()
        await client.get_dialogs()
        try:
            channels = await asyncio.wait_for(
                fetch_folder_channels(client, settings.telegram.folder_name), timeout=30
            )
            store.sync_folder(channels)
        except Exception:
            logging.warning(
                'Стартовая синхронизация папки не выполнена; используются последние сохранённые источники.'
            )
        active_targets = store.active_targets()
        source_targets = list(active_targets)
        if not active_targets:
            raise RuntimeError('Нет включённых Telegram-источников')
        control_task = asyncio.create_task(
            monitor_admin_control(shutdown_event, telemetry, store),
            name='admin-control-monitor',
        )
        if not config.MONITORING_ENABLED:
            telemetry.heartbeat(
                status='paused', settings_revision=config.SETTINGS_REVISION
            )
            logging.info('Live-мониторинг приостановлен через админ-панель.')
            await shutdown_event.wait()
            return
        await asyncio.to_thread(
            arm_live_guard, since or first_received_at, active_targets
        )
        if not recover_overflow:
            client.add_event_handler(
                handle_new_message, events.NewMessage(chats=active_targets)
            )
        # Google Таблица читается только один раз за время работы процесса.
        await load_legacy_links_or_fail(dedupe_state, telemetry)
        sheet_task = processor.start_sheet_projection(maxsize=config.LIVE_QUEUE_MAXSIZE)
        if recover_overflow:
            report = await attach_listener_and_replay(
                client,
                active_targets,
                since,
                processor,
                max_messages=max_replay_messages,
                allow_legacy_marker=recovery_since is not None,
                deadline_seconds=replay_deadline_seconds,
                telemetry=telemetry,
                shutdown_event=shutdown_event,
                recovery_heartbeat_active=recovery_heartbeat_active,
            )
            if report is None:
                return
            telemetry.record('live_backfill_scanned', **report)
        mistral_retry_lock = asyncio.Lock()
        worker_tasks = [
            asyncio.create_task(
                live_worker(
                    worker_id,
                    telemetry,
                    shutdown_event,
                    mistral_retry_lock,
                    recovery_heartbeat_active,
                ),
                name=f"live-worker-{worker_id}",
            )
            for worker_id in range(1, config.LIVE_WORKERS + 1)
        ]
        if recover_overflow:
            await finish_overflow_recovery(
                message_queue, timeout=replay_deadline_seconds
            )
            recovery_locks.close()
            recovery_mode = False
            telemetry.record('live_backfill_complete', **report)
            recovery_complete.set()
            if recovery_heartbeat_task:
                await recovery_heartbeat_task
                recovery_heartbeat_task = None

        from tg_vacancy_bot.premium_search.settings import database_path, enabled

        premium_store = None
        if enabled():
            from tg_vacancy_bot.premium_search.service import PremiumSearchService
            from tg_vacancy_bot.premium_search.store import PremiumSearchStore

            premium_store = PremiumSearchStore(database_path(config.DATA_DIR))
            premium = PremiumSearchService(
                client,
                premium_store,
                processor,
                telemetry,
                live_queue=message_queue,
                settings_store=store,
            )
            premium_task = asyncio.create_task(
                premium.serve(shutdown_event), name='premium-search'
            )

        from tg_vacancy_bot.search.service import SearchService
        from tg_vacancy_bot.search.settings import search_database_path
        from tg_vacancy_bot.search.store import SearchStore

        search = SearchService(
            SearchStore(search_database_path(config.DATA_DIR)),
            processor,
            candidate_path=config.CANDIDATE_BOT_DB_PATH,
            settings=config.THREADS_SETTINGS,
            premium_store=premium_store,
        )
        search_task = asyncio.create_task(
            search.serve(shutdown_event), name='source-search'
        )

        await client.get_me()
        logging.info("Telegram-сессия авторизована")
        logging.info("Бот запущен. Ожидаю новые сообщения...")

        await alert_dispatcher.check(
            monitoring_enabled=config.MONITORING_ENABLED,
            queue_size=message_queue.qsize(),
            queue_maxsize=message_queue.maxsize,
            queue_warning_percent=config.ALERT_QUEUE_WARNING_PERCENT,
            error_streak_threshold=config.ALERT_ERROR_STREAK_THRESHOLD,
            error_window_seconds=config.ALERT_ERROR_WINDOW_SECONDS,
            no_export_seconds=config.ALERT_NO_EXPORT_SECONDS,
            heartbeat_stale_seconds=config.ALERT_HEARTBEAT_STALE_SECONDS,
        )

        telemetry.heartbeat(
            status='running',
            settings_revision=config.SETTINGS_REVISION,
            channel_count=len(config.TARGET_CHANNELS),
            queue_size=message_queue.qsize(),
        )
        heartbeat_task = asyncio.create_task(
            publish_heartbeat(telemetry, shutdown_event),
            name='admin-heartbeat',
        )

        critical_tasks = [
            *worker_tasks,
            sheet_task,
            heartbeat_task,
            control_task,
            search_task,
            *([premium_task] if premium_task else []),
        ]
        shutdown_requested = await wait_live_runtime(
            shutdown_event, critical_tasks, telemetry, control_task=control_task
        )
        if shutdown_requested:
            accepting_messages = False
    finally:
        accepting_messages = False
        if search_task:
            search_task.cancel()
            await asyncio.gather(search_task, return_exceptions=True)
        if premium_task:
            premium_task.cancel()
            await asyncio.gather(premium_task, return_exceptions=True)
        await stop_workers(worker_tasks)
        await processor.stop_sheet_projection()
        if client.is_connected():
            logging.info("Очередь завершена, отключаем Telegram...")
            await client.disconnect()
        if control_task:
            if not control_task.done():
                control_task.cancel()
            result = await asyncio.gather(control_task, return_exceptions=True)
            if result and isinstance(result[0], str):
                requested_action = result[0]
        if heartbeat_task:
            heartbeat_task.cancel()
            await asyncio.gather(heartbeat_task, return_exceptions=True)
        if recovery_heartbeat_task:
            recovery_heartbeat_task.cancel()
            await asyncio.gather(recovery_heartbeat_task, return_exceptions=True)
        telemetry.heartbeat(
            status='stopped', settings_revision=config.SETTINGS_REVISION
        )
        if requested_action and requested_action.startswith('history:'):
            telemetry.record('history_started')
            os.environ['ADMIN_HISTORY_RESTART'] = '1'
            os.environ['ADMIN_ACTION_ID'] = requested_action.split(':', 1)[1]
            os.execv(sys.executable, [sys.executable, 'scripts/parse_history.py'])
        if requested_action in {'sync_channels', 'verify_source', 'restart'}:
            os.execv(sys.executable, [sys.executable, 'scripts/run_live.py'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Live Telegram collector')
    parser.add_argument(
        '--recover-overflow',
        action='store_true',
        help='Replay an overflow hold before resuming live intake',
    )
    parser.add_argument(
        '--since',
        default=os.getenv('LIVE_REPLAY_SINCE'),
        help='Earlier inclusive UTC boundary, required for legacy empty holds',
    )
    parser.add_argument(
        '--max-replay-messages',
        type=int,
        default=int(os.getenv('LIVE_REPLAY_MAX_MESSAGES', '10000')),
    )
    parser.add_argument(
        '--replay-deadline-seconds',
        type=int,
        default=int(
            os.getenv(
                'LIVE_REPLAY_DEADLINE_SECONDS', str(REPLAY_TOTAL_DEADLINE_SECONDS)
            )
        ),
    )
    arguments = parser.parse_args()
    recover = recovery_requested(arguments.recover_overflow)
    if arguments.since and not recover:
        parser.error('--since requires --recover-overflow')
    if not 1 <= arguments.max_replay_messages <= 100000:
        parser.error('--max-replay-messages must be between 1 and 100000')
    if not 1 <= arguments.replay_deadline_seconds <= 21600:
        parser.error('--replay-deadline-seconds must be between 1 and 21600')
    boundary = (
        datetime.fromisoformat(arguments.since.replace('Z', '+00:00'))
        if arguments.since
        else None
    )
    try:
        asyncio.run(
            main(
                recover_overflow=recover,
                recovery_since=boundary,
                max_replay_messages=arguments.max_replay_messages,
                replay_deadline_seconds=arguments.replay_deadline_seconds,
            )
        )
    except KeyboardInterrupt:
        logging.info("Остановка бота...")
