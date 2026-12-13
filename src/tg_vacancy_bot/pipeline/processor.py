"""Единая бизнес-логика обработки live и исторических сообщений."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from tg_vacancy_bot.llm.universal import (
    AnalysisUnavailable,
    UniversalDecision,
    go_projection_accepted,
)
from tg_vacancy_bot.models import VacancyAnalysis
from tg_vacancy_bot.registry import VacancyRegistry
from tg_vacancy_bot.pipeline.fingerprints import build_text_hash
from tg_vacancy_bot.pipeline.prefilter import candidate_profile_reasons
from tg_vacancy_bot.storage.vacancy_groups import VacancyGroupStore
from tg_vacancy_bot.telegram.links import build_vacancy_id

KeywordFilter = Callable[[str], bool]
AnalyzeText = Callable[[str], Awaitable[VacancyAnalysis | UniversalDecision | None]]
AppendToSheet = Callable[..., Awaitable[bool | str]]
NotifyVacancy = Callable[..., Awaitable[bool]]
# The OpenAI SDK defaults to a ten-minute request timeout; two attempts can
# therefore exceed twenty minutes. Stay below the two-hour claim expiry.
CLAIM_WAIT_SECONDS = 1800.0
CLAIM_POLL_SECONDS = 1.0


def _claim_now() -> float:
    return asyncio.get_running_loop().time()


def _safe_analysis_failure_reason(reason: str | None) -> str:
    if reason == 'daily_limit':
        return 'llm_quota'
    if reason == 'invalid_response' or (reason or '').startswith('invalid_schema'):
        return 'llm_invalid'
    if (reason or '').startswith('api_'):
        return 'llm_api'
    return 'llm_error'


class EventRecorder(Protocol):
    """Minimal observability interface; it never receives post text."""

    def record_metric(
        self,
        event: str,
        component: str = 'pipeline',
        reason: str | None = None,
    ) -> None: ...


class DedupeState(Protocol):
    """Интерфейс состояния дедупликации для pipeline."""

    def is_duplicate(
        self,
        post_link: str,
        text_hash: str,
        vacancy_id: str | None = None,
    ) -> bool: ...

    def mark_exported(
        self,
        post_link: str,
        text_hash: str,
        vacancy_id: str | None = None,
    ) -> None: ...


@dataclass(frozen=True)
class PersistenceOutcome:
    outcome: str
    saved: bool
    vacancy_id: str
    group_id: str | None = None


class ProcessingIncomplete(RuntimeError):
    """A replayed post could not be conclusively processed or delivered."""

    def __init__(
        self, reason: str, *, retry_after_seconds: float | None = None
    ) -> None:
        super().__init__(reason)
        self.retry_after_seconds = retry_after_seconds


class VacancyProcessor:
    """Фильтрует, анализирует и сохраняет подходящие вакансии."""

    def __init__(
        self,
        keyword_filter: KeywordFilter,
        analyze_text: AnalyzeText,
        append_to_sheet: AppendToSheet,
        dedupe_state: DedupeState | None = None,
        notify_vacancy: NotifyVacancy | None = None,
        exclude_keywords: list[str] | None = None,
        event_recorder: EventRecorder | None = None,
        group_store: VacancyGroupStore | None = None,
        registry: VacancyRegistry | None = None,
    ) -> None:
        self.keyword_filter = keyword_filter
        self.analyze_text = analyze_text
        self.append_to_sheet = append_to_sheet
        self.dedupe_state = dedupe_state
        self.notify_vacancy = notify_vacancy
        self.exclude_keywords = [item.casefold() for item in (exclude_keywords or [])]
        self.event_recorder = event_recorder
        self.group_store = group_store
        self.registry = registry
        self.keyword_matches = 0
        self.analysis_calls = 0
        self.saved_matches = 0
        self._persistence_lock = asyncio.Lock()
        self._sheet_queue: asyncio.Queue[dict] | None = None
        self._sheet_worker_task: asyncio.Task | None = None
        self._sheet_inflight_id: str | None = None

    @property
    def sheet_queue_depth(self) -> int:
        return self._sheet_queue.qsize() if self._sheet_queue is not None else 0

    def start_sheet_projection(self, *, maxsize: int) -> asyncio.Task:
        """Start one ordered, bounded worker for optional Sheets exports."""
        if maxsize <= 0 or self._sheet_worker_task is not None:
            raise ValueError('invalid Sheets projection queue start')
        self._sheet_queue = asyncio.Queue(maxsize=maxsize)
        self._sheet_worker_task = asyncio.create_task(
            self._run_sheet_projection(), name='go-sheets-projection'
        )
        return self._sheet_worker_task

    def queue_sheet_export(self, **kwargs) -> bool:
        queue = self._sheet_queue
        if queue is None:
            raise RuntimeError('Sheets projection worker is not started')
        try:
            queue.put_nowait(kwargs)
        except asyncio.QueueFull:
            self._record_sheet_status(kwargs['vacancy_id'], 'failed', 'queue_full')
            return False
        self._record_sheet_status(kwargs['vacancy_id'], 'pending')
        return True

    async def _run_sheet_projection(self) -> None:
        queue = self._sheet_queue
        assert queue is not None
        while True:
            kwargs = await queue.get()
            self._sheet_inflight_id = kwargs['vacancy_id']
            try:
                await self._export_sheet(kwargs)
            finally:
                self._sheet_inflight_id = None
                queue.task_done()

    async def stop_sheet_projection(self, *, timeout: float = 30) -> None:
        queue = self._sheet_queue
        task = self._sheet_worker_task
        if queue is None or task is None:
            return
        try:
            await asyncio.wait_for(queue.join(), timeout=timeout)
        except asyncio.TimeoutError:
            if self._sheet_inflight_id is not None:
                self._record_sheet_status(
                    self._sheet_inflight_id, 'uncertain', 'shutdown'
                )
            while not queue.empty():
                kwargs = queue.get_nowait()
                self._record_sheet_status(kwargs['vacancy_id'], 'uncertain', 'shutdown')
                queue.task_done()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._sheet_queue = None
            self._sheet_worker_task = None

    def _record_sheet_status(
        self, vacancy_id: str, status: str, reason: str | None = None
    ) -> None:
        try:
            if self.registry is not None and self.registry.get(vacancy_id) is not None:
                self.registry.set_projection(vacancy_id, 'go_sheets', status)
        except Exception as error:
            logging.error('Sheets status update failed: %s', type(error).__name__)
        try:
            if status == 'exported':
                self._metric('vacancy_saved', 'google_sheets')
            elif status in {'failed', 'uncertain'}:
                self._metric('processing_error', 'google_sheets', 'export_error')
        except Exception as error:
            logging.error('Sheets metric update failed: %s', type(error).__name__)
        if status in {'failed', 'uncertain'}:
            logging.warning(
                'Google Sheets projection %s (%s)', status, reason or 'export'
            )

    async def _export_sheet(self, kwargs: dict) -> None:
        try:
            result = await self.append_to_sheet(**kwargs)
        except Exception as error:
            logging.error(
                'Google Sheets projection uncertain: %s', type(error).__name__
            )
            result = 'uncertain'
        status = (
            result if isinstance(result, str) else 'exported' if result else 'uncertain'
        )
        if status not in {'exported', 'failed', 'uncertain'}:
            status = 'uncertain'
        self._record_sheet_status(kwargs['vacancy_id'], status)

    async def process_message(
        self,
        text: str,
        raw_text: str,
        post_link: str,
        published_at: datetime | None,
        channel_name: str,
        *,
        require_complete: bool = False,
        strict_delivery: bool = False,
    ) -> bool:
        """Обрабатывает сообщение и возвращает True после успешной записи."""
        self._metric('post_processed')
        if not text:
            self._metric('skipped_invalid', reason='empty_text')
            return False

        text_hash = build_text_hash(raw_text)
        vacancy_id = build_vacancy_id(post_link)
        claim = getattr(self.dedupe_state, 'claim', None)
        if self.dedupe_state is not None and not (require_complete and callable(claim)):
            duplicate = await asyncio.to_thread(
                self.dedupe_state.is_duplicate, post_link, text_hash, vacancy_id
            )
            if duplicate and not await self._can_retry_pending_delivery(
                vacancy_id, require_complete, strict_delivery
            ):
                return self._skip_duplicate(
                    post_link, text_hash, vacancy_id, channel_name, published_at
                )

        claim_owner: str | None = None
        if callable(claim):
            deadline = _claim_now() + CLAIM_WAIT_SECONDS
            while True:
                claim_task = asyncio.create_task(
                    asyncio.to_thread(claim, post_link, text_hash, vacancy_id)
                )
                try:
                    claim_owner = await asyncio.shield(claim_task)
                except asyncio.CancelledError:
                    while not claim_task.done():
                        try:
                            await asyncio.shield(claim_task)
                        except asyncio.CancelledError:
                            continue
                    completed_owner = claim_task.result()
                    release = getattr(self.dedupe_state, 'release', None)
                    if completed_owner is not None and callable(release):
                        await asyncio.to_thread(release, completed_owner)
                    raise
                if claim_owner is not None:
                    break
                if not require_complete:
                    self._metric('skipped_duplicate', reason='duplicate_fingerprint')
                    return False
                if _claim_now() >= deadline:
                    raise ProcessingIncomplete('dedupe_claim_inflight')
                await asyncio.sleep(CLAIM_POLL_SECONDS)

        try:
            # A competing worker may have finished and released its claim after
            # our first check but before this claim was acquired. Re-read the
            # append-only authority while we own the claim.
            if claim_owner is not None and await asyncio.to_thread(
                self.dedupe_state.is_duplicate, post_link, text_hash, vacancy_id
            ):
                if not await self._can_retry_pending_delivery(
                    vacancy_id, require_complete, strict_delivery
                ):
                    return self._skip_duplicate(
                        post_link, text_hash, vacancy_id, channel_name, published_at
                    )
            return await self._process_claimed(
                text,
                raw_text,
                post_link,
                published_at,
                channel_name,
                text_hash,
                vacancy_id,
                require_complete,
                strict_delivery,
            )
        finally:
            release = getattr(self.dedupe_state, 'release', None)
            if claim_owner is not None and callable(release):
                await asyncio.to_thread(release, claim_owner)

    async def _can_retry_pending_delivery(
        self, vacancy_id: str, require_complete: bool, strict_delivery: bool
    ) -> bool:
        if (
            not require_complete
            or not strict_delivery
            or self.notify_vacancy is None
            or self.registry is None
        ):
            return False
        candidates = getattr(self.registry, 'candidates', None)
        state_getter = getattr(candidates, 'channel_delivery_state', None)
        if not callable(state_getter):
            return False
        state = await asyncio.to_thread(state_getter, vacancy_id)
        return state == 'pending'

    def _skip_duplicate(
        self,
        post_link: str,
        text_hash: str,
        vacancy_id: str,
        channel_name: str,
        published_at: datetime | None,
    ) -> bool:
        logging.info("Пропуск: дубликат вакансии")
        reason_getter = getattr(self.dedupe_state, 'duplicate_reason', None)
        duplicate_reason = (
            reason_getter(post_link, text_hash, vacancy_id)
            if callable(reason_getter)
            else None
        ) or 'duplicate_fingerprint'
        self._metric('skipped_duplicate', reason=duplicate_reason)
        self._metric('exact_duplicate')
        if self.group_store is not None and published_at is not None:
            self.group_store.record_exact_repost(
                vacancy_id=vacancy_id,
                post_link=post_link,
                channel_name=channel_name,
                published_at=published_at,
                text_hash=text_hash,
            )
            canonical_id = self.group_store.canonical_vacancy_id(vacancy_id)
            if (
                self.registry is not None
                and canonical_id
                and canonical_id != vacancy_id
            ):
                canonical = self.registry.get(canonical_id)
                if canonical is not None:
                    self.registry.ingest(
                        vacancy_id=canonical_id,
                        proven_canonical_id=canonical_id,
                        external_id=vacancy_id,
                        post_link=post_link,
                        decision=canonical.decision,
                        source_type='telegram',
                        published_at=published_at,
                        channel_name=channel_name,
                        unavailable_reason='legacy_no_analysis',
                    )
        return False

    async def _process_claimed(
        self,
        text: str,
        raw_text: str,
        post_link: str,
        published_at: datetime | None,
        channel_name: str,
        text_hash: str,
        vacancy_id: str,
        require_complete: bool = False,
        strict_delivery: bool = False,
    ) -> bool:
        if not self.keyword_filter(text):
            self._metric('skipped_not_relevant', reason='include_prefilter')
            return False

        if any(keyword in text.casefold() for keyword in self.exclude_keywords):
            logging.info("Пропуск: исключающее ключевое слово")
            self._metric('skipped_not_relevant', reason='exclude_keywords')
            return False

        self.keyword_matches += 1
        logging.info("Найдено сообщение с ключевыми словами")

        profile_reasons = candidate_profile_reasons(text)
        if profile_reasons:
            logging.info(
                "Пропуск: сообщение похоже на резюме кандидата. Признаки: %s",
                ", ".join(profile_reasons),
            )
            self._metric('skipped_not_relevant', reason='candidate_resume')
            return False

        logging.info("Отправляем на анализ в Mistral...")

        # Saved universal analyses are reusable across restarts/non-Go retries.
        existing = (
            self.registry.reusable_decision(vacancy_id, raw_text)
            if self.registry
            else None
        )
        unavailable_reason = None
        retry_after_seconds = None
        try:
            if existing is None:
                self.analysis_calls += 1
                analyzed = await self.analyze_text(text)
            else:
                analyzed = existing
        except AnalysisUnavailable as exc:
            analyzed = None
            unavailable_reason = str(exc)
            retry_after_seconds = exc.retry_after_seconds
        decision = analyzed if isinstance(analyzed, UniversalDecision) else None
        analysis_result = decision.analysis if decision else analyzed
        if self.registry is not None and (
            analysis_result is None or not analysis_result.is_match
        ):
            self.registry.ingest(
                vacancy_id=vacancy_id,
                post_link=post_link,
                decision=decision,
                raw_text=raw_text,
                channel_name=channel_name,
                published_at=published_at,
                unavailable_reason=unavailable_reason
                or (
                    'legacy_no_analysis' if analysis_result else 'analysis_unavailable'
                ),
            )
        if analysis_result is None:
            safe_reason = _safe_analysis_failure_reason(unavailable_reason)
            logging.error(
                "[LLM] Не удалось проанализировать вакансию (%s)", safe_reason
            )
            self._metric('processing_error', 'llm', safe_reason)
            if require_complete:
                raise ProcessingIncomplete(
                    unavailable_reason or 'analysis_unavailable',
                    retry_after_seconds=retry_after_seconds,
                )
            return False

        if analysis_result.is_match is not True:
            logging.info("Вакансия не подходит по критериям")
            self._metric('skipped_not_relevant', reason='llm_not_match')
            return False

        outcome = await self.persist_analyzed_message(
            raw_text=raw_text,
            post_link=post_link,
            published_at=published_at,
            channel_name=channel_name,
            analysis_result=analysis_result,
            universal_decision=decision,
            publish=self.notify_vacancy is not None,
            strict_delivery=strict_delivery,
        )
        if require_complete and (
            (not outcome.saved and outcome.outcome != 'review')
            or outcome.outcome in {'delivery_uncertain', 'publish_failed'}
        ):
            raise ProcessingIncomplete(
                'export_incomplete' if not outcome.saved else 'delivery_incomplete'
            )
        return outcome.saved

    async def persist_analyzed_message(
        self,
        *,
        raw_text: str,
        post_link: str,
        published_at: datetime | None,
        channel_name: str,
        analysis_result: VacancyAnalysis,
        publish: bool = False,
        strict_delivery: bool = False,
        vacancy_id: str | None = None,
        universal_decision: UniversalDecision | None = None,
        source_type: str = 'telegram',
    ) -> PersistenceOutcome:
        """Persist the registry and publish independently of optional Sheets."""
        vacancy_id = vacancy_id or build_vacancy_id(post_link)
        text_hash = build_text_hash(raw_text)
        async with self._persistence_lock:
            if self.registry is not None:
                group = (
                    self.group_store.preview_publication(
                        vacancy_id=vacancy_id,
                        data=analysis_result,
                        published_at=published_at,
                        fuzzy=strict_delivery,
                    )
                    if self.group_store is not None and published_at is not None
                    else None
                )
                registry_id = group.canonical_vacancy_id if group else vacancy_id
                canonical = (
                    self.registry.get(registry_id)
                    if registry_id != vacancy_id
                    else None
                )
                self.registry.ingest(
                    vacancy_id=registry_id,
                    proven_canonical_id=(
                        registry_id if registry_id != vacancy_id else None
                    ),
                    external_id=vacancy_id,
                    post_link=post_link,
                    decision=(
                        canonical.decision
                        if canonical and canonical.decision
                        else universal_decision
                    ),
                    source_type=source_type,
                    raw_text=raw_text,
                    channel_name=channel_name,
                    published_at=published_at,
                    unavailable_reason=(
                        'legacy_no_analysis' if universal_decision is None else None
                    ),
                )
            if universal_decision is not None and not go_projection_accepted(
                universal_decision
            ):
                accepted = (
                    universal_decision.is_vacancy
                    and not universal_decision.needs_review
                    and universal_decision.confidence >= 90
                )
                return PersistenceOutcome(
                    'saved' if accepted else 'review', accepted, vacancy_id
                )
            if publish and self.notify_vacancy is None:
                raise ValueError('publisher_not_configured')
            if self.dedupe_state is not None and await asyncio.to_thread(
                self.dedupe_state.is_duplicate, post_link, text_hash, vacancy_id
            ):
                self._skip_duplicate(
                    post_link, text_hash, vacancy_id, channel_name, published_at
                )
                # Only the exact saved canonical post can be published by a later action.
                group = (
                    self.group_store.preview_publication(
                        vacancy_id=vacancy_id,
                        data=analysis_result,
                        published_at=published_at,
                    )
                    if self.group_store and published_at is not None
                    else None
                )
                exact = post_link in getattr(
                    self.dedupe_state, 'exported_links', set()
                ) and (group is None or group.is_canonical)
                if publish and exact:
                    outcome = await self._publish(
                        vacancy_id,
                        post_link,
                        channel_name,
                        analysis_result,
                        published_at,
                        strict_delivery,
                    )
                    return PersistenceOutcome(
                        outcome, True, vacancy_id, group.group_id if group else None
                    )
                return PersistenceOutcome(
                    'saved' if exact else 'duplicate',
                    exact,
                    vacancy_id,
                    group.group_id if group else None,
                )
            return await self._finish_persistence(
                raw_text,
                post_link,
                published_at,
                channel_name,
                analysis_result,
                publish,
                strict_delivery,
                vacancy_id,
            )

    async def persist_registry_only(
        self,
        *,
        raw_text: str,
        post_link: str,
        published_at: datetime | None,
        channel_name: str,
        universal_decision: UniversalDecision,
        vacancy_id: str | None = None,
        source_type: str = 'premium',
    ) -> PersistenceOutcome:
        """Add a confirmed source to the shared registry without Sheets or delivery."""
        if self.registry is None:
            return PersistenceOutcome('save_failed', False, vacancy_id or '')
        vacancy_id = vacancy_id or build_vacancy_id(post_link)
        async with self._persistence_lock:
            stored = self.registry.ingest(
                vacancy_id=vacancy_id,
                external_id=vacancy_id,
                post_link=post_link,
                decision=universal_decision,
                source_type=source_type,
                raw_text=raw_text,
                channel_name=channel_name,
                published_at=published_at,
            )
        return PersistenceOutcome('saved', True, stored.vacancy_id)

    async def _finish_persistence(self, *args) -> PersistenceOutcome:
        # A cancelled to_thread await does not stop the Sheets SDK thread. Keep
        # the shared lock until that write finishes before another job can save.
        task = asyncio.create_task(self._persist_unlocked(*args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise

    async def _publish(
        self, vacancy_id, post_link, channel_name, data, published_at, strict_delivery
    ) -> str:
        try:
            kwargs = dict(
                vacancy_id=vacancy_id,
                post_link=post_link,
                channel_name=channel_name,
                data=data,
                published_at=published_at,
            )
            if strict_delivery:
                kwargs['strict_delivery'] = True
            notified = await self.notify_vacancy(**kwargs)
            if notified:
                if (
                    self.registry is not None
                    and self.registry.get(vacancy_id) is not None
                ):
                    self.registry.set_projection(vacancy_id, 'go_channel', 'published')
                return 'published'
        except Exception:
            pass
        self._metric('processing_error', 'telegram', 'notification_error')
        return 'delivery_uncertain' if strict_delivery else 'publish_failed'

    async def _persist_unlocked(
        self,
        raw_text,
        post_link,
        published_at,
        channel_name,
        analysis_result,
        publish,
        strict_delivery,
        vacancy_id=None,
    ):
        vacancy_id = vacancy_id or build_vacancy_id(post_link)
        text_hash = build_text_hash(raw_text)
        group_decision = None
        if self.group_store is not None and published_at is not None:
            group_decision = self.group_store.preview_publication(
                vacancy_id=vacancy_id,
                data=analysis_result,
                published_at=published_at,
                fuzzy=strict_delivery,
            )
            if group_decision.left_separate_candidate:
                self._metric('group_candidate_separate')
            if not group_decision.is_canonical:
                self.group_store.register_publication(
                    vacancy_id=vacancy_id,
                    post_link=post_link,
                    channel_name=channel_name,
                    data=analysis_result,
                    published_at=published_at,
                    text_hash=text_hash,
                    fuzzy=strict_delivery,
                )
                if self.dedupe_state is not None:
                    await asyncio.to_thread(
                        self.dedupe_state.mark_exported,
                        post_link,
                        text_hash,
                        vacancy_id,
                    )
                self._metric('grouped_repost')
                logging.info(
                    'Репост объединён с группой %s: %s',
                    group_decision.group_id,
                    group_decision.merge_reason,
                )
                return PersistenceOutcome(
                    'duplicate', True, vacancy_id, group_decision.group_id
                )

        if self.group_store is not None and published_at is not None:
            self.group_store.register_publication(
                vacancy_id=vacancy_id,
                post_link=post_link,
                channel_name=channel_name,
                data=analysis_result,
                published_at=published_at,
                text_hash=text_hash,
            )
        if self.dedupe_state is not None:
            await asyncio.to_thread(
                self.dedupe_state.mark_exported, post_link, text_hash, vacancy_id
            )
        if self.registry is not None:
            self.registry.candidates.register_vacancy(
                vacancy_id=vacancy_id,
                title=analysis_result.title,
                company=analysis_result.company,
                summary=analysis_result.summary,
                post_link=post_link,
                apply_link=analysis_result.apply_link,
                published_at=published_at.isoformat() if published_at else None,
                go_visible=True,
            )
        self.saved_matches += 1
        self._metric('vacancy_saved', 'pipeline')

        outcome = 'saved'
        if publish and self.notify_vacancy is not None:
            outcome = await self._publish(
                vacancy_id,
                post_link,
                channel_name,
                analysis_result,
                published_at,
                strict_delivery,
            )
        sheet_kwargs = dict(
            vacancy_id=vacancy_id,
            post_link=post_link,
            channel_name=channel_name,
            data=analysis_result,
            raw_text=raw_text,
            published_at=published_at,
        )
        if self._sheet_queue is None:
            await self._export_sheet(sheet_kwargs)
        else:
            self.queue_sheet_export(**sheet_kwargs)
        return PersistenceOutcome(
            outcome,
            True,
            vacancy_id,
            group_decision.group_id if group_decision else None,
        )

    def _metric(
        self,
        event: str,
        component: str = 'pipeline',
        reason: str | None = None,
    ) -> None:
        if self.event_recorder is not None:
            if reason is None:
                self.event_recorder.record_metric(event, component)
            else:
                self.event_recorder.record_metric(event, component, reason)
