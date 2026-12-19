"""Durable personal delivery on the existing Bot API worker and Candidate SQLite."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from zoneinfo import ZoneInfo

from tg_vacancy_bot.telegram.bot_api import BotApiRejected
from tg_vacancy_bot.telegram.delivery_gate import delivery_permission
from tg_vacancy_bot.telegram.candidate_card_formatter import (
    CardInput,
    MatchedProfile,
    RenderedMessage,
    format_card,
    format_hourly_digest,
)
from tg_vacancy_bot.telegram.candidate_delivery import (
    DeliveryItem,
    delivery_key,
    plan_deliveries,
)


def personal_card(match) -> CardInput:
    return CardInput(
        match.vacancy_id,
        match.analysis,
        match.published_at,
        match.post_link,
        tuple(MatchedProfile(p.profile_id, p.name) for p in match.matched_profiles),
        match.raw_text,
    )


def determining_profile(match):
    """Manual neither initiates nor blocks delivery; ties use stable profile ID."""
    automatic = [
        p
        for p in match.matched_profiles
        if p.is_active and p.preferences.get('delivery_mode') in {'immediate', 'hourly'}
    ]
    return min(
        automatic,
        key=lambda p: (p.preferences['delivery_mode'] != 'immediate', p.profile_id),
        default=None,
    )


class PersonalDeliveryStore:
    """One durable reservation per owner/vacancy, independent of profile and mode."""

    def __init__(self, path: str):
        self.path = path
        with self.connect() as connection:
            connection.execute('PRAGMA journal_mode=WAL')
            connection.execute(
                '''CREATE TABLE IF NOT EXISTS candidate_personal_deliveries (
                telegram_user_id INTEGER NOT NULL, vacancy_id TEXT NOT NULL,
                state TEXT NOT NULL, token TEXT, updated_at TEXT NOT NULL,
                message_id INTEGER,
                PRIMARY KEY(telegram_user_id, vacancy_id)
            )'''
            )
            connection.execute(
                '''CREATE INDEX IF NOT EXISTS candidate_personal_delivery_lookup
                ON candidate_personal_deliveries(telegram_user_id,state,vacancy_id)'''
            )

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA foreign_keys=ON')
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def excluded_keys(self, user_id: int, now: datetime) -> set[str]:
        with self.connect() as connection:
            # A reservation has no network side effect. Sending/unknown never expire.
            connection.execute(
                "UPDATE candidate_personal_deliveries SET state='pending',token=NULL "
                "WHERE state='reserved' AND updated_at<?",
                ((now - timedelta(minutes=5)).isoformat(),),
            )
            excluded = {
                row['vacancy_id']
                for row in connection.execute(
                    'SELECT vacancy_id FROM candidate_personal_deliveries '
                    "WHERE telegram_user_id=? AND state!='pending'",
                    (user_id,),
                )
            }
            if self._has_aliases(connection):
                for row in connection.execute('SELECT * FROM registry_aliases'):
                    if row['alias_vacancy_id'] in excluded:
                        excluded.add(row['canonical_vacancy_id'])
            return {delivery_key(user_id, vacancy_id) for vacancy_id in excluded}

    def has_reservations(self, user_id: int) -> bool:
        with self.connect() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM candidate_personal_deliveries WHERE telegram_user_id=? AND state='reserved' LIMIT 1",
                    (user_id,),
                ).fetchone()
                is not None
            )

    @staticmethod
    def _has_aliases(connection) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='registry_aliases'"
            ).fetchone()
            is not None
        )

    def reserve(
        self,
        user_id: int,
        ids: tuple[str, ...],
        now: datetime,
        *,
        expected_profiles: dict | None = None,
    ) -> tuple[str, tuple[str, ...]]:
        from tg_vacancy_bot.registry import MATCHER_VERSION

        token, claimed = uuid.uuid4().hex, []
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            for vacancy_id in ids:
                if self._has_aliases(connection):
                    if connection.execute(
                        'SELECT 1 FROM registry_aliases WHERE alias_vacancy_id=?',
                        (vacancy_id,),
                    ).fetchone():
                        continue
                    if connection.execute(
                        """SELECT 1 FROM candidate_personal_deliveries d
                        JOIN registry_aliases a ON a.alias_vacancy_id=d.vacancy_id
                        WHERE a.canonical_vacancy_id=? AND d.telegram_user_id=? AND d.state!='pending'""",
                        (vacancy_id, user_id),
                    ).fetchone():
                        continue
                if expected_profiles is not None:
                    profiles = expected_profiles.get(vacancy_id, ())
                    current = all(
                        connection.execute(
                            'SELECT 1 FROM candidate_profiles p '
                            'JOIN registry_profile_matches m ON m.profile_id=p.profile_id AND m.profile_version=p.current_version '
                            'JOIN registry_vacancies v ON v.latest_analysis_id=m.analysis_id '
                            "WHERE p.telegram_user_id=? AND p.profile_id=? AND p.current_version=? AND p.is_active=1 "
                            "AND v.vacancy_id=? AND v.eligible_at IS NOT NULL AND m.status='match' AND m.matcher_version=?",
                            (
                                user_id,
                                profile.profile_id,
                                profile.version,
                                vacancy_id,
                                MATCHER_VERSION,
                            ),
                        ).fetchone()
                        is not None
                        for profile in profiles
                    )
                    if not profiles or not current:
                        continue
                connection.execute(
                    'INSERT OR IGNORE INTO candidate_personal_deliveries '
                    '(telegram_user_id,vacancy_id,state,updated_at) VALUES(?,?,?,?)',
                    (user_id, vacancy_id, 'pending', now.isoformat()),
                )
                if connection.execute(
                    "UPDATE candidate_personal_deliveries SET state='reserved',token=?,updated_at=? "
                    "WHERE telegram_user_id=? AND vacancy_id=? AND state='pending'",
                    (token, now.isoformat(), user_id, vacancy_id),
                ).rowcount:
                    claimed.append(vacancy_id)
        return token, tuple(claimed)

    def transition(
        self, token: str, before: str, after: str, *, message_id: int | None = None
    ) -> bool:
        with self.connect() as connection:
            return bool(
                connection.execute(
                    'UPDATE candidate_personal_deliveries SET state=?,message_id=?,updated_at=? '
                    'WHERE token=? AND state=?',
                    (
                        after,
                        message_id,
                        datetime.now(timezone.utc).isoformat(),
                        token,
                        before,
                    ),
                ).rowcount
            )


class CandidateDeliveryWorker:
    """Revalidate current local matches immediately before every page reservation."""

    def __init__(
        self,
        api,
        registry,
        store: PersonalDeliveryStore,
        *,
        allowed_user_ids: set[int],
        enabled: bool = False,
        matching_enabled: bool | None = None,
        hold_path: str | None = None,
    ):
        self.api, self.registry, self.store = api, registry, store
        self.allowed_user_ids, self.enabled = allowed_user_ids, enabled
        self.matching_enabled = (
            enabled if matching_enabled is None else matching_enabled
        )
        self.hold_path = hold_path
        self._revision_connection = None
        self._revision_lock = Lock()
        self._hourly_scans = {}

    def _database_revision(self) -> int:
        with self._revision_lock:
            if self._revision_connection is None:
                self._revision_connection = sqlite3.connect(
                    Path(self.registry.path).resolve().as_uri() + '?mode=ro',
                    uri=True,
                    check_same_thread=False,
                    timeout=10,
                )
            return int(
                self._revision_connection.execute('PRAGMA data_version').fetchone()[0]
            )

    def _close_revision(self) -> None:
        with self._revision_lock:
            if self._revision_connection is not None:
                self._revision_connection.close()
                self._revision_connection = None
            self._hourly_scans.clear()

    @staticmethod
    async def _finish_cancelled(task):
        """Wait through repeated cancellations for an in-flight operation."""
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        return task.result()

    async def _transition_durable(
        self,
        token: str,
        before: str,
        after: str,
        *,
        message_id: int | None = None,
    ) -> bool:
        """Finish an in-flight SQLite state write before honoring cancellation."""
        task = asyncio.create_task(
            asyncio.to_thread(
                self.store.transition,
                token,
                before,
                after,
                message_id=message_id,
            )
        )
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await self._finish_cancelled(task)
            raise

    async def _begin_sending(self, token: str) -> bool:
        task = asyncio.create_task(
            asyncio.to_thread(self.store.transition, token, 'reserved', 'sending')
        )
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if await self._finish_cancelled(task):
                await self._transition_durable(token, 'sending', 'unknown')
            raise

    async def _send_cancellation_safe(self, user_id: int, text: str):
        task = asyncio.create_task(
            self.api.send_message(user_id, text, parse_mode='HTML')
        )
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled():
                task.exception()
            raise

    async def _reserve_page(
        self, user_id: int, vacancy_ids: tuple[str, ...], now: datetime, expected: dict
    ) -> tuple[str, tuple[str, ...]]:
        task = asyncio.create_task(
            asyncio.to_thread(
                self.store.reserve,
                user_id,
                vacancy_ids,
                now,
                expected_profiles=expected,
            )
        )
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            token, ids = await self._finish_cancelled(task)
            if ids:
                await self._transition_durable(token, 'reserved', 'pending')
            raise

    async def run(self, shutdown: asyncio.Event) -> None:
        try:
            while not shutdown.is_set():
                try:
                    await self.tick()
                except Exception:
                    logging.exception('Ошибка персональной доставки')
                try:
                    await asyncio.wait_for(shutdown.wait(), timeout=5)
                except asyncio.TimeoutError:
                    pass
        finally:
            await asyncio.to_thread(self._close_revision)

    async def tick(self, now: datetime | None = None) -> None:
        if not self.matching_enabled:
            return
        now = now or datetime.now(timezone.utc)
        delivery_available = self.enabled and not (
            self.hold_path and Path(self.hold_path).exists()
        )
        for user_id in sorted(self.allowed_user_ids):
            active = await asyncio.to_thread(
                self.registry.candidates.get_active_profile, user_id
            )
            if active is None:
                continue
            mode = active.preferences.get('delivery_mode', 'manual')
            automatic = mode in {'immediate', 'hourly'}
            hourly_key = None
            if automatic and mode == 'hourly':
                local_now = now.astimezone(
                    ZoneInfo(active.preferences.get('timezone', 'Europe/Moscow'))
                )
                window_end = local_now.replace(
                    minute=0, second=0, microsecond=0
                ).astimezone(timezone.utc)
                try:
                    revision = await asyncio.to_thread(self._database_revision)
                except sqlite3.Error:
                    await asyncio.to_thread(self._close_revision)
                    self._hourly_scans.pop(user_id, None)
                else:
                    hourly_key = (
                        active.profile_id,
                        active.version,
                        window_end,
                        revision,
                    )
                    if self._hourly_scans.get(user_id) == hourly_key:
                        continue
            matches = await asyncio.to_thread(
                self.registry.list_personal_matches,
                user_id,
                pending_only=delivery_available and automatic,
                limit=100 if delivery_available and automatic else 0,
                match_batch_limit=100,
            )
            if not delivery_available or not automatic:
                continue
            groups: dict[tuple[str, str], list[DeliveryItem]] = {}
            for match in matches:
                profile = determining_profile(match)
                if profile is None:
                    continue
                key = (
                    profile.preferences['delivery_mode'],
                    profile.preferences.get('timezone', 'Europe/Moscow'),
                )
                eligible = datetime.fromisoformat(
                    match.eligible_at.replace('Z', '+00:00')
                )
                groups.setdefault(key, []).append(
                    DeliveryItem(personal_card(match), eligible)
                )
            excluded = await asyncio.to_thread(self.store.excluded_keys, user_id, now)
            for (mode, zone), items in groups.items():
                for batch in plan_deliveries(
                    items,
                    recipient_id=user_id,
                    mode=mode,
                    now=now,
                    reserved_keys=excluded,
                    profile_timezone=zone,
                ):
                    cards = tuple(item.card for item in batch.items)
                    pages = self._pages(cards, mode, zone, now, batch.window_end)
                    for page in pages:
                        if not self.enabled or user_id not in self.allowed_user_ids:
                            return
                        # A profile can change while previous pages are being sent.
                        current = await asyncio.to_thread(
                            self.registry.list_personal_matches,
                            user_id,
                            vacancy_ids=set(page.vacancy_ids),
                        )
                        valid = []
                        expected_profiles = {}
                        for match in current:
                            profile = determining_profile(match)
                            if (
                                match.vacancy_id not in page.vacancy_ids
                                or profile is None
                            ):
                                continue
                            if (
                                profile.preferences['delivery_mode'],
                                profile.preferences.get('timezone', 'Europe/Moscow'),
                            ) == (mode, zone):
                                valid.append(personal_card(match))
                                expected_profiles[match.vacancy_id] = (
                                    match.matched_profiles
                                )
                        # Reserve each rendered page separately so a crash cannot strand
                        # pages which have never reached the Bot API.
                        for fresh in self._pages(
                            tuple(valid), mode, zone, now, batch.window_end
                        ):
                            async with delivery_permission(self.hold_path) as allowed:
                                if not allowed:
                                    return
                                token, ids = await self._reserve_page(
                                    user_id, fresh.vacancy_ids, now, expected_profiles
                                )
                                if not ids:
                                    continue
                                claimed = tuple(
                                    card for card in valid if card.vacancy_id in ids
                                )
                                rendered = self._pages(
                                    claimed, mode, zone, now, batch.window_end
                                )[0]
                                if not await self._begin_sending(token):
                                    continue
                                try:
                                    result = await self._send_cancellation_safe(
                                        user_id, rendered.text
                                    )
                                except BotApiRejected:
                                    await self._transition_durable(
                                        token, 'sending', 'pending'
                                    )
                                    return
                                except BaseException:
                                    await self._transition_durable(
                                        token, 'sending', 'unknown'
                                    )
                                    raise
                                else:
                                    message_id = result.get('message_id')
                                    await self._transition_durable(
                                        token,
                                        'sending',
                                        (
                                            'sent'
                                            if isinstance(message_id, int)
                                            else 'unknown'
                                        ),
                                        message_id=message_id,
                                    )
            if hourly_key is not None and not await asyncio.to_thread(
                self.store.has_reservations, user_id
            ):
                self._hourly_scans[user_id] = hourly_key

    async def deliver_history(
        self, now: datetime | None = None, *, hold_generation: str | None = None
    ) -> dict[str, int]:
        """Send unsent confirmed matches as durable digest pages during a hold."""
        now = now or datetime.now(timezone.utc)
        counts = {'pages_sent': 0, 'vacancies_sent': 0, 'unknown': 0}
        for user_id in sorted(self.allowed_user_ids):
            matches = await asyncio.to_thread(
                self.registry.list_personal_matches, user_id
            )
            pending = []
            excluded = await asyncio.to_thread(self.store.excluded_keys, user_id, now)
            for match in matches:
                if determining_profile(match) is None:
                    continue
                if delivery_key(user_id, match.vacancy_id) not in excluded:
                    pending.append(match)
            if not pending:
                continue
            profile = determining_profile(pending[0])
            zone = profile.preferences.get('timezone', 'Europe/Moscow')
            pages = format_hourly_digest(
                tuple(personal_card(match) for match in pending),
                now=now,
                window_end=now,
                timezone=zone,
                history=True,
            )
            for page in pages:
                current = {
                    match.vacancy_id: match
                    for match in await asyncio.to_thread(
                        self.registry.list_personal_matches, user_id
                    )
                    if determining_profile(match) is not None
                }
                cards = tuple(
                    personal_card(current[item])
                    for item in page.vacancy_ids
                    if item in current
                )
                if not cards:
                    continue
                fresh = format_hourly_digest(
                    cards, now=now, window_end=now, timezone=zone, history=True
                )[0]
                expected = {
                    item: current[item].matched_profiles for item in fresh.vacancy_ids
                }
                async with delivery_permission(
                    self.hold_path, generation=hold_generation
                ) as allowed:
                    if not allowed:
                        return counts
                    token, ids = await self._reserve_page(
                        user_id, fresh.vacancy_ids, now, expected
                    )
                    if not ids:
                        continue
                    claimed = tuple(card for card in cards if card.vacancy_id in ids)
                    rendered = format_hourly_digest(
                        claimed, now=now, window_end=now, timezone=zone, history=True
                    )[0]
                    if not await self._begin_sending(token):
                        continue
                    try:
                        response = await self._send_cancellation_safe(
                            user_id, rendered.text
                        )
                    except BotApiRejected:
                        await self._transition_durable(token, 'sending', 'pending')
                        counts['rejected'] = counts.get('rejected', 0) + 1
                        return counts
                    except BaseException:
                        await self._transition_durable(token, 'sending', 'unknown')
                        counts['unknown'] += len(ids)
                        raise
                    message_id = response.get('message_id')
                    state = 'sent' if isinstance(message_id, int) else 'unknown'
                    await self._transition_durable(
                        token,
                        'sending',
                        state,
                        message_id=message_id,
                    )
                    counts['pages_sent' if state == 'sent' else 'unknown'] += 1
                    if state == 'sent':
                        counts['vacancies_sent'] += len(ids)
        return counts

    @staticmethod
    def _pages(cards, mode, zone, now, end):
        if mode == 'hourly':
            return format_hourly_digest(cards, now=now, window_end=end, timezone=zone)
        return tuple(
            RenderedMessage(
                format_card(card, now=now, timezone=zone), (card.vacancy_id,)
            )
            for card in cards
        )
