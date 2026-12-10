import asyncio
import threading

import pytest

from tg_vacancy_bot.telegram.delivery_gate import delivery_permission, set_delivery_hold


async def _hold_waits_for_in_flight_delivery_and_blocks_new_delivery(tmp_path):
    hold = tmp_path / 'candidate-delivery.hold'
    async with delivery_permission(hold) as allowed:
        assert allowed
        started = threading.Event()

        def establish_hold():
            started.set()
            set_delivery_hold(hold)

        task = asyncio.create_task(asyncio.to_thread(establish_hold))
        await asyncio.to_thread(started.wait)
        await asyncio.sleep(0.05)
        assert not task.done()
        assert not hold.exists()
    await asyncio.wait_for(task, timeout=2)
    assert hold.exists()
    async with delivery_permission(hold) as allowed:
        assert not allowed


async def _cancelled_permission_wait_does_not_leak_lock(tmp_path):
    hold = tmp_path / 'candidate-delivery.hold'
    entered = asyncio.Event()
    release = asyncio.Event()

    async def sending():
        async with delivery_permission(hold) as allowed:
            assert allowed
            entered.set()
            await release.wait()

    task = asyncio.create_task(sending())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(asyncio.to_thread(set_delivery_hold, hold), timeout=2)
    assert hold.exists()


def test_hold_waits_for_in_flight_delivery_and_blocks_new_delivery(tmp_path):
    asyncio.run(_hold_waits_for_in_flight_delivery_and_blocks_new_delivery(tmp_path))


def test_cancelled_permission_wait_does_not_leak_lock(tmp_path):
    asyncio.run(_cancelled_permission_wait_does_not_leak_lock(tmp_path))


def test_release_refuses_newer_hold_generation(tmp_path):
    from tg_vacancy_bot.telegram.delivery_gate import (
        hold_generation,
        release_delivery_hold,
    )

    hold = tmp_path / 'candidate-delivery.hold'
    set_delivery_hold(hold)
    generation = hold_generation(hold)
    set_delivery_hold(hold)
    assert not release_delivery_hold(hold, generation)
    assert hold.exists()
    assert release_delivery_hold(hold, hold_generation(hold))
    assert not hold.exists()


def test_manual_reconciliation_rejected_during_recovery(tmp_path):
    from tg_vacancy_bot.telegram.delivery_gate import (
        RecoveryInProgress,
        recovery_session,
    )

    hold = tmp_path / 'candidate-delivery.hold'
    with recovery_session(hold, exclusive=True):
        with pytest.raises(RecoveryInProgress):
            with recovery_session(hold, exclusive=False):
                pass
    with recovery_session(hold, exclusive=False):
        pass


def test_hold_release_refuses_incomplete_marker(tmp_path):
    from tg_vacancy_bot.telegram.delivery_gate import (
        hold_generation,
        release_delivery_hold,
    )

    hold = tmp_path / 'candidate-delivery.hold'
    marker = tmp_path / 'incomplete'
    set_delivery_hold(hold, protected_action=lambda: marker.touch())
    assert not release_delivery_hold(hold, hold_generation(hold), blocked_path=marker)
    assert hold.exists()
