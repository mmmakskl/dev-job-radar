"""Coordinate candidate sends with recovery across local processes."""

import asyncio
from contextlib import asynccontextmanager, contextmanager
import fcntl
import os
import tempfile
import uuid
from pathlib import Path
from typing import AsyncIterator, Callable, Iterator


def _lock_path(hold: Path) -> Path:
    return hold.with_name(hold.name + '.lock')


def _collector_lock_path(hold: Path) -> Path:
    return hold.with_name(hold.name + '.collector.lock')


def _ensure_recovery_marker(guard: Path) -> None:
    marker = guard.with_name('live-backfill-required')
    try:
        marker.stat()
        return
    except FileNotFoundError:
        pass
    payload = guard.read_bytes()
    fd, name = tempfile.mkstemp(prefix='.restart-recovery-', dir=marker.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, marker)
        directory = os.open(marker.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


@contextmanager
def collector_lease(hold_path: str | Path) -> Iterator[None]:
    """Fence collector instances and retain the lease until shutdown completes."""
    hold = Path(hold_path)
    hold.parent.mkdir(parents=True, exist_ok=True)
    with (
        _lock_path(hold).open('a') as gate,
        _collector_lock_path(hold).open('a') as lease,
    ):
        fcntl.flock(gate, fcntl.LOCK_EX)
        try:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError('Another collector is running') from exc
            # A prior guard means recovery is mandatory. Install hold before
            # making the lease visible to any cooperating delivery worker.
            guard = hold.parent / 'admin' / 'live-active-guard'
            try:
                guard.stat()
                recovery_required = True
            except FileNotFoundError:
                recovery_required = False
            if recovery_required:
                previous = hold_generation(hold)
                unknown = previous is not None and previous.startswith(
                    'replay-unknown:'
                )
                generation = uuid.uuid4().hex
                _write_hold(hold, 'replay-unknown:' + generation)
                _ensure_recovery_marker(guard)
                if not unknown:
                    _write_hold(hold, generation)
        finally:
            fcntl.flock(gate, fcntl.LOCK_UN)
        yield


def _collector_allows_delivery(hold: Path) -> bool:
    guard = hold.parent / 'admin' / 'live-active-guard'
    try:
        try:
            guard.stat()
        except FileNotFoundError:
            return True
        with _collector_lock_path(hold).open('a') as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False
    except OSError:
        return False


def _write_hold(hold: Path, generation: str) -> None:
    """Durably replace the hold without an empty or truncated intermediate state."""
    fd, name = tempfile.mkstemp(prefix='.delivery-hold-', dir=hold.parent)
    try:
        with os.fdopen(fd, 'w', encoding='ascii') as stream:
            stream.write(generation)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, hold)
        directory = os.open(hold.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def set_delivery_hold(
    hold_path: str | Path, *, protected_action: Callable[[], None] | None = None
) -> None:
    """Wait for active sends before publishing a hold to cooperating workers."""
    hold = Path(hold_path)
    hold.parent.mkdir(parents=True, exist_ok=True)
    with _lock_path(hold).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = hold_generation(hold)
        unknown = previous is not None and previous.startswith('replay-unknown:')
        generation = uuid.uuid4().hex
        _write_hold(
            hold,
            ('replay-unknown:' if unknown or protected_action else '') + generation,
        )
        if protected_action is not None:
            protected_action()
            if not unknown:
                _write_hold(hold, generation)


@asynccontextmanager
async def delivery_permission(
    hold_path: str | Path | None, *, generation: str | None = None
) -> AsyncIterator[bool]:
    """Keep the shared lock through a send, or reject it when held."""
    if hold_path is None:
        yield True
        return
    hold = Path(hold_path)
    hold.parent.mkdir(parents=True, exist_ok=True)
    with _lock_path(hold).open('a') as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.05)
        yield (
            not generation.startswith('replay-unknown:')
            and hold_generation(hold) == generation
            and _collector_allows_delivery(hold)
            if generation is not None
            else not hold.exists() and _collector_allows_delivery(hold)
        )


class RecoveryInProgress(RuntimeError):
    """A recovery or a reconciliation owns the session lease."""


@contextmanager
def recovery_session(hold_path: str | Path, *, exclusive: bool) -> Iterator[None]:
    """Prevent manual reconciliation and collector replay from overlapping."""
    hold = Path(hold_path)
    hold.parent.mkdir(parents=True, exist_ok=True)
    lease = hold.with_name(hold.name + '.recovery.lock')
    with lease.open('a') as lock:
        try:
            fcntl.flock(
                lock, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB
            )
        except BlockingIOError as exc:
            raise RecoveryInProgress(
                'Recovery or reconciliation is already running'
            ) from exc
        yield


def hold_generation(hold_path: str | Path) -> str | None:
    """Capture the hold generation for a later conditional release."""
    try:
        return Path(hold_path).read_text(encoding='ascii')
    except FileNotFoundError:
        return None


def release_delivery_hold(
    hold_path: str | Path,
    generation: str | None,
    *,
    blocked_path: str | Path | None = None,
) -> bool:
    """Release only the exact hold observed before reconciliation."""
    hold = Path(hold_path)
    hold.parent.mkdir(parents=True, exist_ok=True)
    with _lock_path(hold).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if (
            generation is None
            or generation.startswith('replay-unknown:')
            or hold_generation(hold) != generation
            or (blocked_path is not None and Path(blocked_path).exists())
            or not _collector_allows_delivery(hold)
        ):
            return False
        hold.unlink()
        return True
