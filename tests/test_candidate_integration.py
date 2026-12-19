"""Offline integration checks with local SQLite and mocked Bot API responses."""

import asyncio
import sqlite3
import time
from contextlib import contextmanager
from threading import Event
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from tests.test_candidate_bot import (
    FakeBotApi,
    callback,
    create_roleless_profile,
    message,
    press,
)
from tests.test_universal_analysis import _payload
from tg_vacancy_bot import config
from tg_vacancy_bot.llm.universal import _validate
from tg_vacancy_bot.registry import VacancyRegistry
from tg_vacancy_bot.search.store import SearchStore
from tg_vacancy_bot.telegram.bot_api import BotApiError, BotApiRejected
from tg_vacancy_bot.telegram.candidate_bot import CandidateBot
from tg_vacancy_bot.telegram.candidate_delivery_worker import (
    CandidateDeliveryWorker,
    PersonalDeliveryStore,
    determining_profile,
)
from tg_vacancy_bot.telegram.candidate_search import CandidateSearch
from tg_vacancy_bot.telegram.candidate_store import CandidateStore

NOW = datetime(2026, 10, 4, 9, 30, tzinfo=timezone.utc)


def setup(tmp_path, mode='immediate'):
    store = CandidateStore(str(tmp_path / 'candidate.sqlite3'))
    registry = VacancyRegistry(store.path)
    profile = store.create_profile(
        1,
        name='Backend <team>',
        direction_id='development',
        specialization_id='backend',
        role_id='backend_developer',
        preferences={
            'delivery_mode': mode,
            'premium_template_id': 'role:backend_developer',
        },
    )
    payload = _payload()
    payload['analysis'].update(title='Backend <role>', summary='Работа & API')
    decision = _validate(payload)
    return store, registry, profile, decision


def ingest(registry, decision, vacancy_id='jobs_1', **kwargs):
    return registry.ingest(
        vacancy_id=vacancy_id,
        post_link=f'https://t.me/jobs/{vacancy_id.split("_")[-1]}',
        decision=decision,
        eligible_at=NOW - timedelta(hours=1),
        published_at='2020-01-01T00:00:00+00:00',
        **kwargs,
    )


def worker(api, registry, **kwargs):
    return CandidateDeliveryWorker(
        api,
        registry,
        PersonalDeliveryStore(registry.path),
        allowed_user_ids={1},
        enabled=True,
        **kwargs,
    )


def test_delivery_first_match_scan_is_bounded(tmp_path, monkeypatch):
    _, registry, _, _ = setup(tmp_path)
    runner = worker(FakeBotApi(), registry)
    original = registry.list_personal_matches
    calls = []

    def record(*args, **kwargs):
        calls.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(registry, 'list_personal_matches', record)
    asyncio.run(runner.tick(NOW))
    assert calls
    assert calls[0]['pending_only'] is True
    assert 1 <= calls[0]['limit'] <= 100
    assert 1 <= calls[0]['match_batch_limit'] <= 100


def test_delivery_store_wait_does_not_block_worker_event_loop(tmp_path, monkeypatch):
    _, registry, _, _ = setup(tmp_path)
    runner = worker(FakeBotApi(), registry)
    original = runner.store.excluded_keys

    def slow_excluded(user_id, now):
        time.sleep(0.05)
        return original(user_id, now)

    monkeypatch.setattr(runner.store, 'excluded_keys', slow_excluded)

    async def scenario():
        task = asyncio.create_task(runner.tick(NOW))
        await asyncio.sleep(0.01)
        responsive = not task.done()
        await task
        return responsive

    assert asyncio.run(scenario())


def test_delivery_busy_transaction_rolls_back_then_sends_once(tmp_path, monkeypatch):
    _, registry, _, decision = setup(tmp_path)
    ingest(registry, decision)
    registry.list_personal_matches(1)
    api = FakeBotApi()
    runner = worker(api, registry)

    @contextmanager
    def short_timeout_connection():
        connection = sqlite3.connect(registry.path, timeout=0.02)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    monkeypatch.setattr(runner.store, 'connect', short_timeout_connection)
    blocker = sqlite3.connect(registry.path)
    blocker.execute('BEGIN IMMEDIATE')
    try:
        with pytest.raises(sqlite3.OperationalError):
            asyncio.run(runner.tick(NOW))
        assert api.messages == []
    finally:
        blocker.rollback()
        blocker.close()
    asyncio.run(runner.tick(NOW))
    asyncio.run(runner.tick(NOW))
    assert len(api.messages) == 1
    assert states(runner.store) == {'jobs_1': 'sent'}


def test_cancel_during_sending_transition_marks_unknown_without_sending(
    tmp_path, monkeypatch
):
    _, registry, _, decision = setup(tmp_path)
    ingest(registry, decision)
    registry.list_personal_matches(1)
    api = FakeBotApi()
    runner = worker(api, registry)
    started, release = Event(), Event()
    original = runner.store.transition

    def delayed_transition(token, before, after, **kwargs):
        if before == 'reserved' and after == 'sending':
            started.set()
            assert release.wait(timeout=2)
        return original(token, before, after, **kwargs)

    monkeypatch.setattr(runner.store, 'transition', delayed_transition)

    async def scenario():
        task = asyncio.create_task(runner.tick(NOW))
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert api.messages == []
    assert states(runner.store) == {'jobs_1': 'unknown'}


def test_cancel_during_reservation_releases_unstarted_page(tmp_path, monkeypatch):
    _, registry, _, decision = setup(tmp_path)
    ingest(registry, decision)
    registry.list_personal_matches(1)
    runner = worker(FakeBotApi(), registry)
    started, release = Event(), Event()
    original = runner.store.reserve

    def delayed_reserve(*args, **kwargs):
        started.set()
        assert release.wait(timeout=2)
        return original(*args, **kwargs)

    monkeypatch.setattr(runner.store, 'reserve', delayed_reserve)

    async def scenario():
        task = asyncio.create_task(runner.tick(NOW))
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert states(runner.store) == {'jobs_1': 'pending'}


def states(store):
    with store.connect() as connection:
        return {
            row['vacancy_id']: row['state']
            for row in connection.execute('SELECT * FROM candidate_personal_deliveries')
        }


def test_feed_is_owner_scoped_current_confirmed_and_keeps_new_go_only(tmp_path):
    store, registry, profile, decision = setup(tmp_path)
    ingest(registry, decision)
    second = store.create_profile(
        1,
        name='Другой профиль',
        direction_id='development',
        specialization_id='backend',
        role_id='backend_developer',
        is_active=False,
    )
    ingest(registry, replace(decision, needs_review=True), 'jobs_2')
    api = FakeBotApi()
    bot = CandidateBot(
        api,
        store,
        {1, 2},
        registry=registry,
    )
    asyncio.run(bot.handle_update(message(1, 'Для меня')))
    assert len(api.messages) == 1
    text = api.messages[0][1]
    assert 'Backend &lt;team&gt;' in text and 'Другой профиль' not in text
    assert '2020' in text and '&lt;role&gt;' in text
    assert store.list_for_user(1, 'new') == []
    asyncio.run(bot.handle_update(message(2, 'Для меня')))
    assert 'Активный профиль не выбран' in api.messages[-1][1]
    store.update_profile(1, profile.profile_id, is_active=False)
    store.update_profile(1, second.profile_id, is_active=False)
    asyncio.run(bot.handle_update(message(1, 'Для меня')))
    assert 'Сначала создайте профиль' in api.messages[-2][1]


def test_personal_feed_is_available_without_profile_rollout_allowlist(tmp_path):
    store, registry, _, decision = setup(tmp_path)
    ingest(registry, decision)
    api = FakeBotApi()
    bot = CandidateBot(api, store, {1}, registry=registry)
    asyncio.run(bot.handle_update(message(1, 'Для меня')))
    assert 'Backend' in api.messages[-1][1]


def test_personal_browser_formats_only_the_selected_card(tmp_path, monkeypatch):
    store, registry, _, decision = setup(tmp_path)
    for index in range(5):
        registry.ingest(
            vacancy_id=f'jobs_{index}',
            post_link=f'https://t.me/jobs/{index}',
            decision=decision,
            eligible_at=NOW,
            published_at='2020-01-01T00:00:00+00:00',
        )
    api = FakeBotApi()
    bot = CandidateBot(api, store, {1}, registry=registry)
    formatted = []

    def format_selected(card, **_kwargs):
        formatted.append(card.vacancy_id)
        return f'card:{card.vacancy_id}'

    monkeypatch.setattr(
        'tg_vacancy_bot.telegram.candidate_bot.format_card', format_selected
    )
    asyncio.run(bot._show_browser(1, 'for_me', index=2))

    assert len(formatted) == 1
    assert '3 / 5' in api.messages[-1][1]


def test_delivery_uses_only_the_selected_active_profile(tmp_path):
    store, registry, manual, decision = setup(tmp_path, 'manual')
    ingest(registry, decision)
    hourly = store.create_profile(
        1,
        name='Часовой',
        direction_id='development',
        specialization_id='backend',
        role_id='backend_developer',
        preferences={'delivery_mode': 'hourly', 'timezone': 'Asia/Kolkata'},
    )
    immediate = store.create_profile(
        1,
        name='Сразу',
        direction_id='development',
        specialization_id='backend',
        role_id='backend_developer',
        preferences={'delivery_mode': 'immediate', 'timezone': 'Europe/Moscow'},
    )
    match = registry.list_personal_matches(1)[0]
    assert determining_profile(match).profile_id == immediate.profile_id
    api = FakeBotApi()
    runner = worker(api, registry)
    asyncio.run(runner.tick(NOW))
    assert len(api.messages) == 1 and 'Часовая сводка' not in api.messages[0][1]
    assert 'Сразу' in api.messages[0][1]
    assert 'Часовой' not in api.messages[0][1]
    assert 'Backend <team>' not in api.messages[0][1]
    store.update_profile(
        1, immediate.profile_id, preferences={'delivery_mode': 'hourly'}
    )
    asyncio.run(worker(api, registry).tick(NOW + timedelta(hours=2)))
    assert len(api.messages) == 1
    assert states(runner.store) == {'jobs_1': 'sent'}
    assert not store.get_profile(1, manual.profile_id).is_active
    assert not store.get_profile(1, hourly.profile_id).is_active
    assert store.get_active_profile(1).profile_id == immediate.profile_id


def test_manual_profile_is_background_matched_without_automatic_delivery(
    tmp_path, monkeypatch
):
    store, registry, profile, decision = setup(tmp_path, 'manual')
    ingest(registry, decision)
    api = FakeBotApi()
    runner = worker(api, registry)
    original = registry.list_personal_matches
    calls = []

    def count_matches(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(registry, 'list_personal_matches', count_matches)
    asyncio.run(runner.tick(NOW + timedelta(hours=2)))
    assert calls
    assert len(original(1)) == 1
    assert api.messages == []
    assert states(runner.store) == {}
    store.update_profile(
        1, profile.profile_id, preferences={'delivery_mode': 'immediate'}
    )
    asyncio.run(runner.tick(NOW + timedelta(hours=2)))
    assert len(api.messages) == 1
    assert states(runner.store) == {'jobs_1': 'sent'}


def test_background_matching_runs_when_automatic_delivery_is_disabled(tmp_path):
    _, registry, _, decision = setup(tmp_path, 'manual')
    ingest(registry, decision)
    api = FakeBotApi()
    runner = CandidateDeliveryWorker(
        api,
        registry,
        PersonalDeliveryStore(registry.path),
        allowed_user_ids={1},
        enabled=False,
        matching_enabled=True,
    )

    asyncio.run(runner.tick(NOW))

    assert len(registry.list_personal_matches(1)) == 1
    assert api.messages == []
    assert states(runner.store) == {}


def test_delivery_hold_blocks_sending_but_not_background_matching(tmp_path):
    _, registry, _, decision = setup(tmp_path, 'immediate')
    ingest(registry, decision)
    api = FakeBotApi()
    hold_path = tmp_path / 'candidate-delivery.hold'
    hold_path.write_text('maintenance', encoding='utf-8')
    runner = worker(api, registry, hold_path=str(hold_path))

    asyncio.run(runner.tick(NOW))

    assert len(registry.list_personal_matches(1)) == 1
    assert api.messages == []
    assert states(runner.store) == {}


def test_hourly_delivery_skips_unchanged_scans_but_checks_new_data_and_hour(
    tmp_path, monkeypatch
):
    _, registry, _, decision = setup(tmp_path, 'hourly')
    api = FakeBotApi()
    runner = worker(api, registry)
    calls = []
    original = registry.list_personal_matches

    def count_matches(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(registry, 'list_personal_matches', count_matches)
    asyncio.run(runner.tick(NOW))
    asyncio.run(runner.tick(NOW + timedelta(minutes=10)))
    assert len(calls) == 1
    ingest(registry, decision)
    asyncio.run(runner.tick(NOW + timedelta(minutes=15)))
    assert len(api.messages) == 1
    assert len(calls) > 1
    calls.clear()
    asyncio.run(runner.tick(NOW + timedelta(hours=1)))
    assert calls


def test_hourly_delivery_rechecks_changed_profile(tmp_path, monkeypatch):
    store, registry, profile, _ = setup(tmp_path, 'hourly')
    runner = worker(FakeBotApi(), registry)
    calls = []
    original = registry.list_personal_matches

    def count_matches(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(registry, 'list_personal_matches', count_matches)
    asyncio.run(runner.tick(NOW))
    asyncio.run(runner.tick(NOW + timedelta(minutes=5)))
    assert len(calls) == 1
    store.update_profile(1, profile.profile_id, name='Updated')
    asyncio.run(runner.tick(NOW + timedelta(minutes=10)))
    assert len(calls) == 2


def test_hourly_delivery_rechecks_expired_reservations(tmp_path):
    _, registry, _, decision = setup(tmp_path, 'hourly')
    ingest(registry, decision)
    api = FakeBotApi()
    runner = worker(api, registry)
    with runner.store.connect() as connection:
        connection.execute(
            "INSERT INTO candidate_personal_deliveries VALUES (1,'jobs_1','reserved','token',?,NULL)",
            (NOW.isoformat(),),
        )
    asyncio.run(runner.tick(NOW))
    assert not api.messages
    asyncio.run(runner.tick(NOW + timedelta(minutes=6)))
    asyncio.run(runner.tick(NOW + timedelta(minutes=6, seconds=5)))
    assert len(api.messages) == 1


def test_hourly_delivery_continues_if_revision_check_fails(tmp_path, monkeypatch):
    import sqlite3

    _, registry, _, decision = setup(tmp_path, 'hourly')
    ingest(registry, decision)
    api = FakeBotApi()
    runner = worker(api, registry)
    monkeypatch.setattr(
        runner,
        '_database_revision',
        lambda: (_ for _ in ()).throw(sqlite3.OperationalError('unavailable')),
    )
    asyncio.run(runner.tick(NOW))
    assert len(api.messages) == 1


def test_hourly_cache_uses_profile_timezone_boundary(tmp_path, monkeypatch):
    store, registry, profile, _ = setup(tmp_path, 'hourly')
    store.update_profile(
        1,
        profile.profile_id,
        preferences={'delivery_mode': 'hourly', 'timezone': 'Asia/Kolkata'},
    )
    runner = worker(FakeBotApi(), registry)
    original = registry.list_personal_matches
    calls = []

    def count_matches(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(registry, 'list_personal_matches', count_matches)
    asyncio.run(runner.tick(NOW - timedelta(minutes=10)))
    asyncio.run(runner.tick(NOW - timedelta(minutes=5)))
    assert len(calls) == 1
    asyncio.run(runner.tick(NOW + timedelta(minutes=1)))
    assert len(calls) == 2


def test_profile_creation_activation_personal_and_older_feed_navigation(tmp_path):
    store = CandidateStore(str(tmp_path / 'candidate.sqlite3'))
    registry = VacancyRegistry(store.path)
    api = FakeBotApi()
    bot = CandidateBot(
        api,
        store,
        {1},
        registry=registry,
    )

    asyncio.run(bot.handle_update(message(1, '/profiles')))
    profile = create_roleless_profile(bot, api, store, 'Разработка', 'Go')
    assert not profile.is_active
    press(bot, api, 'Выбрать активным')
    assert store.get_active_profile(1).profile_id == profile.profile_id

    decision = _validate(_payload())
    decision = replace(
        decision,
        analysis=replace(
            decision.analysis,
            title='Go engineer',
            summary='Backend systems',
            primary_language='Go',
            required_stack=['Go'],
        ),
        classifications=(
            {
                'direction_id': 'development',
                'specialization_id': 'backend',
                'role_id': 'backend_developer',
                'confidence': 95,
            },
        ),
    )
    # Both source and personal views use publication time, while eligibility is
    # deliberately recent so it cannot accidentally substitute for it.
    now = datetime.now(timezone.utc)
    for index, days in enumerate((2, 5), start=1):
        published = now - timedelta(days=days)
        registry.ingest(
            vacancy_id=f'older_{index}',
            post_link=f'https://t.me/jobs/{index}',
            decision=decision,
            eligible_at=now,
            published_at=published.isoformat(),
            raw_text='Ищем Go backend developer',
        )
        store.register_vacancy(
            vacancy_id=f'older_{index}',
            title=f'Go role {index}',
            company='Acme',
            summary='Remote role',
            post_link=f'https://t.me/jobs/{index}',
            apply_link=None,
            published_at=published.isoformat(),
        )

    asyncio.run(bot.handle_update(message(1, 'Для меня')))
    assert '1 / 2' in api.messages[-1][1]
    assert 'Go engineer' in api.messages[-1][1]
    nav = next(
        button['callback_data']
        for row in api.messages[-1][2]['reply_markup']['inline_keyboard']
        for button in row
        if button['text'] == '→'
    )
    update = callback(1, nav, 'personal-next')
    update['callback_query']['message'] = {
        'message_id': len(api.messages),
        'chat': {'id': 1, 'type': 'private'},
    }
    asyncio.run(bot.handle_update(update))
    assert '2 / 2' in api.edits[-1][2]

    asyncio.run(bot.handle_update(message(1, 'Ранее · за 7 дней')))
    press(bot, api, '7 дней')
    assert '1 / 2' in api.messages[-1][1]
    assert 'Go engineer' in api.messages[-1][1]
    older_next = next(
        button['callback_data']
        for row in api.messages[-1][2]['reply_markup']['inline_keyboard']
        for button in row
        if button['text'] == '→'
    )
    update = callback(1, older_next, 'older-next')
    update['callback_query']['message'] = {
        'message_id': len(api.messages),
        'chat': {'id': 1, 'type': 'private'},
    }
    asyncio.run(bot.handle_update(update))
    assert '2 / 2' in api.edits[-1][2]
    assert 'Go engineer' in api.edits[-1][2]


def test_onec_profiles_trigger_automatic_personal_delivery():
    from types import SimpleNamespace

    profile = SimpleNamespace(
        is_active=True,
        profile_id='onec-profile',
        direction_id='onec',
        preferences={'delivery_mode': 'immediate'},
    )
    assert determining_profile(SimpleNamespace(matched_profiles=(profile,))) is profile


def test_hourly_eligibility_uses_winning_profile_local_hour(tmp_path):
    store, registry, profile, decision = setup(tmp_path, 'hourly')
    store.update_profile(
        1,
        profile.profile_id,
        preferences={'delivery_mode': 'hourly', 'timezone': 'Asia/Kolkata'},
    )
    registry.ingest(
        vacancy_id='jobs_1',
        post_link='https://t.me/jobs/1',
        decision=decision,
        eligible_at=NOW - timedelta(minutes=15),
        published_at=None,
    )
    api = FakeBotApi()
    asyncio.run(worker(api, registry).tick(NOW))
    assert len(api.messages) == 1  # 15:00 local window, rather than 09:00 UTC.
    assert 'Дата публикации не указана' in api.messages[0][1]
    assert 'UTC+05:30' in api.messages[0][1]


def test_unknown_send_outcome_never_retries_after_restart(tmp_path):
    _, registry, _, decision = setup(tmp_path)
    ingest(registry, decision)
    api = FakeBotApi()
    api.send_message = AsyncMock(side_effect=BotApiError('timeout'))
    runner = worker(api, registry)
    with pytest.raises(BotApiError):
        asyncio.run(runner.tick(NOW))
    api.send_message = AsyncMock(return_value={'message_id': 2})
    asyncio.run(worker(api, registry).tick(NOW + timedelta(days=3)))
    api.send_message.assert_not_called()
    assert states(runner.store) == {'jobs_1': 'unknown'}


def test_crash_after_send_before_confirm_never_retries(tmp_path, monkeypatch):
    _, registry, _, decision = setup(tmp_path)
    ingest(registry, decision)
    api = FakeBotApi()
    runner = worker(api, registry)
    original = runner.store.transition

    def crash(token, before, after, **kwargs):
        if after == 'sent':
            raise RuntimeError('power loss')
        return original(token, before, after, **kwargs)

    monkeypatch.setattr(runner.store, 'transition', crash)
    with pytest.raises(RuntimeError):
        asyncio.run(runner.tick(NOW))
    asyncio.run(worker(api, registry).tick(NOW + timedelta(days=1)))
    assert len(api.messages) == 1
    assert states(runner.store) == {'jobs_1': 'sending'}


def test_rejected_send_returns_to_queue_and_inactive_profile_is_rechecked(tmp_path):
    store, registry, profile, decision = setup(tmp_path)
    ingest(registry, decision)
    api = FakeBotApi()
    api.send_message = AsyncMock(side_effect=BotApiRejected('429'))
    runner = worker(api, registry)
    asyncio.run(runner.tick(NOW))
    assert states(runner.store) == {'jobs_1': 'pending'}
    store.update_profile(1, profile.profile_id, is_active=False)
    api.send_message.reset_mock()
    asyncio.run(runner.tick(NOW))
    api.send_message.assert_not_called()
    store.update_profile(1, profile.profile_id, is_active=True)
    api.send_message = AsyncMock(return_value={'message_id': 7})
    asyncio.run(runner.tick(NOW))
    assert states(runner.store) == {'jobs_1': 'sent'}


def test_hourly_partial_pages_confirm_only_successes(tmp_path):
    _, registry, _, decision = setup(tmp_path, 'hourly')
    for i in range(20):
        ingest(
            registry,
            replace(
                decision, analysis=replace(decision.analysis, title='Role ' + 'A' * 230)
            ),
            f'jobs_{i}',
        )
    api = FakeBotApi()
    calls = 0

    async def send(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise BotApiError('unknown')
        return {'message_id': calls}

    api.send_message = send
    runner = worker(api, registry)
    with pytest.raises(BotApiError):
        asyncio.run(runner.tick(NOW))
    result = states(runner.store)
    assert set(result.values()) == {'sent', 'unknown'}
    assert len(result) < 20  # Future pages were never reserved.
    api.send_message = AsyncMock(return_value={'message_id': 10})
    asyncio.run(runner.tick(NOW + timedelta(hours=1)))
    assert len(states(runner.store)) == 20
    assert all(states(runner.store)[vid] == state for vid, state in result.items())


def test_concurrent_reservations_have_one_winner(tmp_path):
    store, _, _, _ = setup(tmp_path)
    first, second = PersonalDeliveryStore(store.path), PersonalDeliveryStore(store.path)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(
                lambda queue: queue.reserve(1, ('jobs_1',), NOW)[1], (first, second)
            )
        )
    assert sorted(len(ids) for ids in results) == [0, 1]


def test_delivery_is_disabled_by_default(tmp_path):
    _, registry, _, decision = setup(tmp_path)
    ingest(registry, decision)
    api = FakeBotApi()
    runner = CandidateDeliveryWorker(
        api, registry, PersonalDeliveryStore(registry.path), allowed_user_ids={1}
    )
    asyncio.run(runner.tick(NOW))
    assert api.messages == []


def search_setup(tmp_path, monkeypatch):
    store, registry, profile, _ = setup(tmp_path)
    monkeypatch.setenv('PREMIUM_GLOBAL_SEARCH_ENABLED', 'true')
    monkeypatch.setattr(config, 'CANDIDATE_CATALOG_SEARCH_ENABLED', True)
    monkeypatch.setattr(config, 'CANDIDATE_BOT_ALLOWED_USER_IDS', {1})
    searches = SearchStore(str(tmp_path / 'search.sqlite3'))
    api = FakeBotApi()
    ui = CandidateSearch(
        api, store, searches, enabled=True, premium_enabled=True, allowed_user_ids={1}
    )
    return store, registry, profile, searches, api, ui


def latest_button(api, label):
    return next(
        button['callback_data']
        for row in api.messages[-1][2]['reply_markup']['inline_keyboard']
        for button in row
        if button['text'] == label
    )


def test_search_preview_idempotency_ownership_restart_and_cancel(tmp_path, monkeypatch):
    store, _, profile, searches, api, ui = search_setup(tmp_path, monkeypatch)
    asyncio.run(ui.preview(1, profile))
    assert 'Поисковые варианты:' in api.messages[-1][1]
    assert '10 000 сообщений' in api.messages[-1][1]
    start = latest_button(api, 'Запустить поиск').split(':')
    assert searches.list_runs() == []
    assert not asyncio.run(ui.callback(2, start))
    assert asyncio.run(ui.callback(1, start))
    assert asyncio.run(ui.callback(1, start))
    assert len(searches.list_runs()) == 1
    run = searches.list_runs()[0]
    assert (
        run['owner'] == 'candidate:1'
        and run['mode'] == 'preview'
        and run['track'] == 'catalog'
    )
    assert run['profile_snapshot']['version'] == profile.version
    asyncio.run(ui.preview(1, profile))
    cancel = latest_button(api, 'Отменить').split(':')
    assert not asyncio.run(ui.callback(1, start))  # Superseded preview.
    assert asyncio.run(ui.callback(1, cancel))
    assert searches.get_run(run['id'])['status'] == 'cancelled'


def test_search_changed_profile_rejects_stale_start(tmp_path, monkeypatch):
    store, _, profile, searches, api, ui = search_setup(tmp_path, monkeypatch)
    asyncio.run(ui.preview(1, profile))
    start = latest_button(api, 'Запустить поиск').split(':')
    store.update_profile(1, profile.profile_id, name='Changed')
    assert not asyncio.run(ui.callback(1, start))
    assert searches.list_runs() == []


def test_search_save_is_personal_and_source_date_survives(tmp_path, monkeypatch):
    store, registry, profile, searches, api, ui = search_setup(tmp_path, monkeypatch)
    asyncio.run(ui.preview(1, profile))
    start = latest_button(api, 'Запустить поиск').split(':')
    asyncio.run(ui.callback(1, start))
    run = searches.list_runs()[0]
    item = searches.retain(
        run['id'],
        source='premium',
        external_id='jobs_88',
        vacancy_id='jobs_88',
        text='Backend role',
        permalink='https://t.me/jobs/88',
        timestamp='2020-01-01T00:00:00+00:00',
        classification='accepted',
        title='Backend',
        summary='Work',
    )
    save = ['cs', 'save', start[2], item]
    assert asyncio.run(ui.callback(1, save))
    assert (
        store.list_for_user(1, 'saved')[0].published_at == '2020-01-01T00:00:00+00:00'
    )
    assert store.list_for_user(2, 'saved') == []
    assert store.list_for_user(2, 'new') == []
    assert registry.list_personal_matches(1) == []
    assert searches.get_item(item)['publication_status'] == 'preview'
    assert not asyncio.run(ui.callback(2, save))
    assert not asyncio.run(ui.callback(1, ['cs', 'save', start[2], 'unrelated']))


def test_search_disabled_and_template_choice_does_not_start(tmp_path):
    store, _, profile, _ = setup(tmp_path)
    api = FakeBotApi()
    searches = SearchStore(str(tmp_path / 'search.sqlite3'))
    ui = CandidateSearch(api, store, searches)
    asyncio.run(ui.preview(1, profile))
    assert 'недоступен' in api.messages[-1][1] and searches.list_runs() == []
    bot = CandidateBot(api, store, {1}, search=ui)
    asyncio.run(
        bot.handle_update(
            callback(1, f'p:template:{profile.profile_id}:{profile.version}:0')
        )
    )
    assert searches.list_runs() == []


def test_known_private_callback_cannot_be_saved_by_another_user(tmp_path, monkeypatch):
    store, registry, profile, searches, api, ui = search_setup(tmp_path, monkeypatch)
    private = store.register_vacancy(
        vacancy_id='jobs_private',
        title='Private preview',
        company=None,
        summary=None,
        post_link='https://t.me/jobs/77',
        apply_link=None,
        published_at=None,
        go_visible=False,
    )
    store.save_vacancy(1, private.callback_key)
    bot = CandidateBot(
        api,
        store,
        {1, 2},
        registry=registry,
    )
    asyncio.run(bot.handle_update(callback(2, f'v:s:{private.callback_key}')))
    assert 'недоступна' in api.answers[-1][1]
    assert store.list_for_user(2, 'saved') == []
    asyncio.run(bot.handle_update(callback(1, f'v:s:{private.callback_key}')))
    assert api.answers[-1][1] == 'Сохранено.'


def test_two_delivery_workers_racing_send_once(tmp_path):
    _, registry, _, decision = setup(tmp_path)
    ingest(registry, decision)
    api = FakeBotApi()
    first, second = worker(api, registry), worker(api, registry)

    async def race():
        await asyncio.gather(first.tick(NOW), second.tick(NOW))

    asyncio.run(race())
    assert len(api.messages) == 1


@pytest.mark.parametrize('history', [False, True])
def test_delivery_keeps_source_links_in_text_without_buttons(tmp_path, history):
    _, registry, _, decision = setup(tmp_path, 'hourly')
    ingest(registry, decision, 'jobs_1')
    ingest(registry, decision, 'jobs_2')
    api = FakeBotApi()
    runner = worker(api, registry)

    if history:
        asyncio.run(runner.deliver_history(NOW))
    else:
        asyncio.run(runner.tick(NOW))

    assert len(api.messages) == 1
    _, text, options = api.messages[0]
    assert 'https://t.me/jobs/1' in text
    assert 'https://t.me/jobs/2' in text
    assert not options.get('reply_markup')


def test_profile_mode_edit_during_send_revalidates_remaining_pages(tmp_path):
    store, registry, profile, decision = setup(tmp_path)
    ingest(registry, decision, 'jobs_1')
    ingest(registry, decision, 'jobs_2')
    api = FakeBotApi()
    original_send = api.send_message

    async def send(*args, **kwargs):
        result = await original_send(*args, **kwargs)
        store.update_profile(
            1, profile.profile_id, preferences={'delivery_mode': 'manual'}
        )
        return result

    api.send_message = send
    runner = worker(api, registry)
    asyncio.run(runner.tick(NOW))
    assert len(api.messages) == 1
    assert states(runner.store) == {'jobs_1': 'sent'}


def test_partial_digest_rejection_leaves_future_pages_unreserved(tmp_path):
    _, registry, _, decision = setup(tmp_path, 'hourly')
    for i in range(20):
        ingest(
            registry,
            replace(decision, analysis=replace(decision.analysis, title='A' * 240)),
            f'jobs_{i}',
        )
    api = FakeBotApi()
    api.send_message = AsyncMock(
        side_effect=[{'message_id': 1}, BotApiRejected('retry later')]
    )
    runner = worker(api, registry)
    asyncio.run(runner.tick(NOW))
    before = states(runner.store)
    assert set(before.values()) == {'sent', 'pending'}
    assert len(before) < 20 and api.send_message.await_count == 2
    api.send_message = AsyncMock(return_value={'message_id': 2})
    asyncio.run(worker(api, registry).tick(NOW + timedelta(hours=1)))
    assert set(states(runner.store).values()) == {'sent'}
    assert len(states(runner.store)) == 20


def test_atomic_reservation_rejects_stale_profile_version(tmp_path):
    store, registry, profile, decision = setup(tmp_path)
    ingest(registry, decision)
    match = registry.list_personal_matches(1)[0]
    store.update_profile(1, profile.profile_id, preferences={'delivery_mode': 'manual'})
    queue = PersonalDeliveryStore(store.path)
    _, ids = queue.reserve(
        1,
        (match.vacancy_id,),
        NOW,
        expected_profiles={match.vacancy_id: match.matched_profiles},
    )
    assert ids == ()


def test_private_archive_save_does_not_rewrite_existing_shared_card(
    tmp_path, monkeypatch
):
    store, _, profile, searches, api, ui = search_setup(tmp_path, monkeypatch)
    shared = store.register_vacancy(
        vacancy_id='jobs_88',
        title='Published original',
        company='Original',
        summary='Preserved',
        post_link='https://t.me/jobs/88',
        apply_link=None,
        published_at='2020-01-01T00:00:00+00:00',
    )
    asyncio.run(ui.preview(1, profile))
    start = latest_button(api, 'Запустить поиск').split(':')
    assert asyncio.run(ui.callback(1, start))
    run = searches.list_runs()[0]
    item = searches.retain(
        run['id'],
        source='premium',
        external_id='jobs_88',
        vacancy_id='jobs_88',
        text='Updated text',
        permalink='https://t.me/jobs/88',
        timestamp='',
        classification='accepted',
        title='Private changed title',
    )
    assert asyncio.run(ui.callback(1, ['cs', 'save', start[2], item]))
    assert store.get_vacancy(shared.callback_key) == shared
    assert store.list_for_user(1, 'saved') == [shared]


def test_concurrent_private_save_never_overwrites_ingestion_card(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    store, _, _, _ = setup(tmp_path)
    barrier = Barrier(2)

    def write(private):
        barrier.wait()
        return store.register_vacancy(
            vacancy_id='race_card',
            title='Private' if private else 'Shared',
            company=None,
            summary=None,
            post_link='https://t.me/jobs/88',
            apply_link=None,
            published_at=None,
            go_visible=not private,
            update_existing=not private,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(write, (True, False)))
    cards = store.list_for_user(2, 'undated')
    assert len(cards) == 1 and cards[0].title == 'Shared'


def test_filtered_feed_delivery_and_full_source_round_trip(tmp_path):
    store = CandidateStore(str(tmp_path / 'candidate.sqlite3'))
    registry = VacancyRegistry(store.path)
    profile = store.create_profile(
        1,
        name='Filtered backend',
        direction_id='development',
        specialization_id='backend',
        role_id='backend_developer',
        preferences={
            'profile_contract': 'catalog-v3',
            'candidate_filter_version': 1,
            'formats': ['remote'],
            'geography': ['europe'],
            'vacancy_languages': ['en'],
            'delivery_mode': 'immediate',
        },
    )
    base = _validate(_payload())
    base = replace(
        base,
        classifications=(
            {
                'direction_id': 'development',
                'specialization_id': 'backend',
                'role_id': 'backend_developer',
                'confidence': 95,
            },
        ),
        confidence=95,
        needs_review=False,
    )
    now = datetime.now(timezone.utc)
    source = '  Hiring Go developer in Germany.\n' + '😀 Build reliable APIs.\n' * 300
    for number, work_format, geography, language in (
        (1, 'Remote', 'Germany', 'English'),
        (2, 'Office', 'Germany', 'English'),
        (3, 'Не указано', 'Не указано', 'Не указано'),
    ):
        decision = replace(
            base,
            analysis=replace(
                base.analysis,
                work_format=work_format,
                country='Не указано',
                city='Не указано',
                hiring_geography=geography,
                vacancy_language=language,
            ),
        )
        registry.ingest(
            vacancy_id=f'filtered_{number}',
            post_link=f'https://t.me/jobs/{number}',
            decision=decision,
            eligible_at=now,
            published_at=now,
            raw_text=source,
        )
    matches = registry.list_personal_matches(1)
    assert {match.vacancy_id for match in matches} == {'filtered_1', 'filtered_3'}
    api = FakeBotApi()
    bot = CandidateBot(api, store, {1}, registry=registry)
    asyncio.run(bot.handle_update(message(1, 'Для меня')))
    assert '1 / 2' in api.messages[-1][1]
    buttons = api.messages[-1][2]['reply_markup']['inline_keyboard']
    full_text_callback = next(
        b['callback_data']
        for row in buttons
        for b in row
        if b['text'] == 'Полный текст'
    )
    api.messages.clear()
    asyncio.run(bot.handle_update(callback(1, full_text_callback)))
    assert ''.join(item[1] for item in api.messages) == source
    api.messages.clear()
    asyncio.run(worker(api, registry).tick(now + timedelta(minutes=1)))
    assert len(api.messages) == 2
    assert all(not item[2].get('reply_markup') for item in api.messages)
    assert all('https://t.me/jobs/' in item[1] for item in api.messages)
    updated_preferences = {**profile.preferences, 'formats': ['office']}
    store.update_profile(1, profile.profile_id, preferences=updated_preferences)
    assert {m.vacancy_id for m in registry.list_personal_matches(1)} == {
        'filtered_2',
        'filtered_3',
    }


def test_delivery_poll_interval_and_shutdown(monkeypatch):
    async def scenario():
        shutdown = asyncio.Event()
        worker = CandidateDeliveryWorker(None, None, None, allowed_user_ids=set())
        worker.tick = AsyncMock()
        delays = []

        async def wait_for(event_wait, timeout):
            event_wait.close()
            delays.append(timeout)
            shutdown.set()

        monkeypatch.setattr(asyncio, 'wait_for', wait_for)
        await worker.run(shutdown)
        worker.tick.assert_awaited_once()
        assert delays == [5]

    asyncio.run(scenario())


def test_hold_created_during_tick_blocks_delivery(tmp_path, monkeypatch):
    from tg_vacancy_bot.telegram.delivery_gate import set_delivery_hold

    _, registry, _, decision = setup(tmp_path)
    ingest(registry, decision)
    registry.list_personal_matches(1)
    api = FakeBotApi()
    hold = tmp_path / 'candidate-delivery.hold'
    runner = worker(api, registry, hold_path=str(hold))
    original = runner.store.excluded_keys

    def set_hold_after_initial_check(*args):
        result = original(*args)
        set_delivery_hold(hold)
        return result

    monkeypatch.setattr(runner.store, 'excluded_keys', set_hold_after_initial_check)
    asyncio.run(runner.tick(NOW))
    assert api.messages == []


def test_cancelled_send_keeps_hold_barrier_until_request_settles(tmp_path):
    from tg_vacancy_bot.telegram.delivery_gate import set_delivery_hold

    _, registry, _, decision = setup(tmp_path)
    ingest(registry, decision)
    registry.list_personal_matches(1)
    api = FakeBotApi()
    hold = tmp_path / 'candidate-delivery.hold'
    runner = worker(api, registry, hold_path=str(hold))

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        async def delayed_send(*args, **kwargs):
            started.set()
            await release.wait()
            return {'message_id': 1}

        api.send_message = delayed_send
        sending = asyncio.create_task(runner.tick(NOW))
        await started.wait()
        sending.cancel()
        establishing_hold = asyncio.create_task(
            asyncio.to_thread(set_delivery_hold, hold)
        )
        try:
            await asyncio.sleep(0.02)
            sending.cancel()
            await asyncio.sleep(0.03)
            assert not establishing_hold.done()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await sending
            await establishing_hold

    asyncio.run(scenario())


def test_new_hold_during_history_prevents_stale_reconciliation_send(
    tmp_path, monkeypatch
):
    from tg_vacancy_bot.telegram.delivery_gate import hold_generation, set_delivery_hold

    _, registry, _, decision = setup(tmp_path)
    ingest(registry, decision)
    registry.list_personal_matches(1)
    hold = tmp_path / 'candidate-delivery.hold'
    set_delivery_hold(hold)
    generation = hold_generation(hold)
    api = FakeBotApi()
    runner = worker(api, registry, hold_path=str(hold))
    original = runner.store.excluded_keys

    def newer_hold(*args):
        result = original(*args)
        set_delivery_hold(hold)
        return result

    monkeypatch.setattr(runner.store, 'excluded_keys', newer_hold)
    asyncio.run(runner.deliver_history(NOW, hold_generation=generation))
    assert api.messages == []


def test_history_rejection_is_reported_and_left_pending(tmp_path):
    _, registry, _, decision = setup(tmp_path)
    ingest(registry, decision)
    registry.list_personal_matches(1)
    api = FakeBotApi()
    api.send_message = AsyncMock(side_effect=BotApiRejected('rejected'))
    runner = worker(api, registry)
    counts = asyncio.run(runner.deliver_history(NOW))
    assert counts['rejected'] == 1
    assert states(runner.store) == {'jobs_1': 'pending'}


@pytest.mark.parametrize('phase', ['reserve', 'begin_sending', 'finish'])
def test_double_cancel_waits_for_delivery_transaction(tmp_path, monkeypatch, phase):
    _, registry, _, decision = setup(tmp_path)
    ingest(registry, decision)
    registry.list_personal_matches(1)
    api = FakeBotApi()
    runner = worker(api, registry)
    started, release = Event(), Event()
    original_reserve = runner.store.reserve
    original_transition = runner.store.transition

    def delayed_reserve(*args, **kwargs):
        if phase == 'reserve':
            started.set()
            assert release.wait(2)
        return original_reserve(*args, **kwargs)

    def delayed_transition(token, before, after, **kwargs):
        if (
            phase == 'begin_sending' and before == 'reserved' and after == 'sending'
        ) or (phase == 'finish' and before == 'sending' and after == 'sent'):
            started.set()
            assert release.wait(2)
        return original_transition(token, before, after, **kwargs)

    monkeypatch.setattr(runner.store, 'reserve', delayed_reserve)
    monkeypatch.setattr(runner.store, 'transition', delayed_transition)

    async def scenario():
        task = asyncio.create_task(runner.tick(NOW))
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0.03)
        still_waiting = not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert still_waiting

    asyncio.run(scenario())
    assert states(runner.store) == {
        'jobs_1': {'reserve': 'pending', 'begin_sending': 'unknown', 'finish': 'sent'}[
            phase
        ]
    }
