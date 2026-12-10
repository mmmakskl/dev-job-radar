import asyncio
import os
import subprocess
import sys
import threading

import pytest

from tg_vacancy_bot.telegram.delivery_gate import delivery_permission, set_delivery_hold


async def _guard_requires_live_collector_lease(tmp_path):
    from tg_vacancy_bot.telegram.delivery_gate import (
        collector_lease,
        hold_generation,
        release_delivery_hold,
    )

    hold = tmp_path / 'candidate-delivery.hold'
    guard = tmp_path / 'admin' / 'live-active-guard'
    guard.parent.mkdir()
    guard.write_text('{}')
    async with delivery_permission(hold) as allowed:
        assert not allowed
    with collector_lease(hold):
        assert hold.exists()
        marker = tmp_path / 'admin' / 'live-backfill-required'
        assert marker.exists()
        assert not release_delivery_hold(
            hold, hold_generation(hold), blocked_path=marker
        )
        marker.unlink()  # Simulate a successful replay.
        assert release_delivery_hold(hold, hold_generation(hold))
        async with delivery_permission(hold) as allowed:
            assert allowed
    async with delivery_permission(hold) as allowed:
        assert not allowed


async def _collector_lease_preserves_standalone_and_is_exclusive(tmp_path):
    from tg_vacancy_bot.telegram.delivery_gate import collector_lease

    hold = tmp_path / 'candidate-delivery.hold'
    async with delivery_permission(hold) as allowed:
        assert allowed
    with collector_lease(hold):
        with pytest.raises(RuntimeError):
            with collector_lease(hold):
                pass


def test_guard_requires_live_collector_lease(tmp_path):
    asyncio.run(_guard_requires_live_collector_lease(tmp_path))


def test_parallel_collector_probes_do_not_impersonate_a_collector(
    tmp_path, monkeypatch
):
    import fcntl
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock

    from tg_vacancy_bot.telegram import delivery_gate

    hold = tmp_path / 'candidate-delivery.hold'
    guard = tmp_path / 'admin' / 'live-active-guard'
    guard.parent.mkdir()
    guard.write_text('{}')
    lease = hold.with_name(hold.name + '.collector.lock')
    lease.touch()
    entered = Event()
    release = Event()
    mutex = Lock()
    first = True
    original = fcntl.flock

    def pause_first_probe(fd, operation):
        nonlocal first
        result = original(fd, operation)
        file_no = fd.fileno() if hasattr(fd, 'fileno') else fd
        if (
            operation & fcntl.LOCK_NB
            and os.fstat(file_no).st_ino == lease.stat().st_ino
        ):
            with mutex:
                pause = first
                first = False
            if pause:
                entered.set()
                assert release.wait(timeout=3)
        return result

    monkeypatch.setattr(delivery_gate.fcntl, 'flock', pause_first_probe)

    async def probe():
        async with delivery_permission(hold) as allowed:
            return allowed

    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(asyncio.run, probe())
        assert entered.wait(timeout=3)
        try:
            two = pool.submit(asyncio.run, probe())
            assert not two.result(timeout=3)
        finally:
            release.set()
        assert not one.result(timeout=3)


def test_manual_reconciliation_is_fenced_when_guarded_collector_stops(tmp_path):
    from tg_vacancy_bot.telegram.delivery_gate import (
        collector_lease,
        hold_generation,
        release_delivery_hold,
    )

    hold = tmp_path / 'candidate-delivery.hold'
    guard = tmp_path / 'admin' / 'live-active-guard'
    guard.parent.mkdir()
    guard.write_text('{}')
    with collector_lease(hold):
        (guard.parent / 'live-backfill-required').unlink()
        generation = hold_generation(hold)

    async def attempt_send():
        async with delivery_permission(hold, generation=generation) as allowed:
            return allowed

    assert not asyncio.run(attempt_send())
    assert not release_delivery_hold(hold, generation)
    assert hold.exists()


def test_collector_lease_preserves_standalone_and_is_exclusive(tmp_path):
    asyncio.run(_collector_lease_preserves_standalone_and_is_exclusive(tmp_path))


def test_collector_recovery_fences_existing_manual_generation(tmp_path):
    from tg_vacancy_bot.telegram.delivery_gate import collector_lease, hold_generation

    hold = tmp_path / 'candidate-delivery.hold'
    guard = tmp_path / 'admin' / 'live-active-guard'
    guard.parent.mkdir()
    guard.write_text('{}')
    set_delivery_hold(hold)
    previous = hold_generation(hold)
    with collector_lease(hold):

        async def check():
            async with delivery_permission(hold, generation=previous) as allowed:
                assert not allowed

        asyncio.run(check())


def test_collector_marker_failure_keeps_unknown_hold(tmp_path, monkeypatch):
    from tg_vacancy_bot.telegram import delivery_gate

    hold = tmp_path / 'candidate-delivery.hold'
    guard = tmp_path / 'admin' / 'live-active-guard'
    guard.parent.mkdir()
    guard.write_text('{}')
    set_delivery_hold(hold)

    def fail_marker(_guard):
        raise OSError('marker unavailable')

    monkeypatch.setattr(delivery_gate, '_ensure_recovery_marker', fail_marker)
    with pytest.raises(OSError, match='marker unavailable'):
        with delivery_gate.collector_lease(hold):
            pass
    generation = delivery_gate.hold_generation(hold)
    assert generation.startswith('replay-unknown:')
    assert not delivery_gate.release_delivery_hold(hold, generation)


def test_collector_crash_after_marker_keeps_unknown_hold(tmp_path):
    from tg_vacancy_bot.telegram.delivery_gate import hold_generation

    hold = tmp_path / 'candidate-delivery.hold'
    guard = tmp_path / 'admin' / 'live-active-guard'
    guard.parent.mkdir()
    guard.write_text('{}')
    script = (
        'import os, sys\n'
        'from tg_vacancy_bot.telegram import delivery_gate as gate\n'
        'original = gate._ensure_recovery_marker\n'
        'def crash_after_marker(path):\n'
        ' original(path)\n'
        ' os._exit(7)\n'
        'gate._ensure_recovery_marker = crash_after_marker\n'
        'with gate.collector_lease(sys.argv[1]): pass\n'
    )
    result = subprocess.run(
        [sys.executable, '-c', script, str(hold)],
        env={**os.environ, 'PYTHONPATH': 'src'},
        timeout=5,
        check=False,
    )
    assert result.returncode == 7
    assert (guard.parent / 'live-backfill-required').exists()
    assert hold_generation(hold).startswith('replay-unknown:')


def test_collector_preserves_prior_unknown_hold(tmp_path):
    from tg_vacancy_bot.telegram.delivery_gate import collector_lease, hold_generation

    hold = tmp_path / 'candidate-delivery.hold'
    guard = tmp_path / 'admin' / 'live-active-guard'
    guard.parent.mkdir()
    guard.write_text('{}')
    hold.write_text('replay-unknown:old')
    with collector_lease(hold):
        assert hold_generation(hold).startswith('replay-unknown:')


def test_collector_process_exit_blocks_delivery_until_recovery(tmp_path):
    from tg_vacancy_bot.telegram.delivery_gate import (
        hold_generation,
        release_delivery_hold,
    )

    hold = tmp_path / 'candidate-delivery.hold'
    guard = tmp_path / 'admin' / 'live-active-guard'
    guard.parent.mkdir()
    guard.write_text('{}')
    script = (
        'import sys, time\n'
        'from tg_vacancy_bot.telegram.delivery_gate import collector_lease\n'
        'with collector_lease(sys.argv[1]):\n'
        ' print("ready", flush=True)\n'
        ' time.sleep(60)\n'
    )
    process = subprocess.Popen(
        [sys.executable, '-c', script, str(hold)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, 'PYTHONPATH': 'src'},
        text=True,
    )
    try:
        assert process.stdout.readline().strip() == 'ready'
        (tmp_path / 'admin' / 'live-backfill-required').unlink()
        assert release_delivery_hold(hold, hold_generation(hold))
        process.terminate()
        process.wait(timeout=5)

        async def check():
            async with delivery_permission(hold) as allowed:
                assert not allowed

        asyncio.run(check())
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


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
