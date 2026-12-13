"""Долговременная дедупликация экспортированных вакансий через JSONL."""

import json
import fcntl
import logging
import os
import sqlite3
import threading
import uuid
import weakref
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from tg_vacancy_bot.telegram.links import build_vacancy_id


class JsonlDedupeState:
    """Хранит ссылки бессрочно, а текстовые хэши — в пределах TTL."""

    def __init__(self, path: str | Path, ttl_days: int) -> None:
        self.path = Path(path)
        self.ttl = timedelta(days=ttl_days)
        self.exported_links: set[str] = set()
        self.exported_ids: set[str] = set()
        self.recent_text_hashes: set[str] = set()
        self._text_hash_created_at: dict[str, datetime] = {}
        self._lock = threading.Lock()
        self._file_identity: tuple[int, int] | None = None
        self._read_offset = 0
        self._line_number = 0
        self._next_expiry_prune = datetime.now(timezone.utc) + timedelta(hours=1)
        self.claims_path = self.path.with_suffix(self.path.suffix + '.claims.sqlite3')

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._restore()
        with self._claims_connection() as connection:
            connection.execute('''CREATE TABLE IF NOT EXISTS inflight_claims (
                    claim_key TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )''')
        self._lease_id = uuid.uuid4().hex
        self._leases_dir = self.claims_path.with_name(self.claims_path.name + '.leases')
        self._leases_dir.mkdir(exist_ok=True)
        descriptor = os.open(
            self._leases_dir / self._lease_id,
            os.O_CREAT | os.O_EXCL | os.O_RDWR,
            0o600,
        )
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        except BaseException:
            os.close(descriptor)
            raise
        self._lease_finalizer = weakref.finalize(self, os.close, descriptor)

    def _dead_claim_owners(
        self, connection: sqlite3.Connection, keys: set[str]
    ) -> tuple[list[str], list[int]] | None:
        """Prove conflicting owners exited before deleting their claims."""
        placeholders = ','.join('?' for _ in keys)
        owners = [
            row[0]
            for row in connection.execute(
                f'SELECT DISTINCT owner FROM inflight_claims WHERE claim_key IN ({placeholders})',
                tuple(keys),
            )
        ]
        locked: list[int] = []
        try:
            for owner in owners:
                parts = owner.split(':', 2)
                if (
                    len(parts) != 3
                    or parts[0] != 'lease'
                    or len(parts[1]) != 32
                    or any(char not in '0123456789abcdef' for char in parts[1])
                ):
                    return None
                try:
                    descriptor = os.open(self._leases_dir / parts[1], os.O_RDWR)
                except OSError:
                    return None
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    os.close(descriptor)
                    return None
                except BaseException:
                    os.close(descriptor)
                    raise
                locked.append(descriptor)
            return owners, locked
        finally:
            if len(locked) != len(owners):
                for descriptor in locked:
                    os.close(descriptor)

    def _claims_connection(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.claims_path, timeout=10)
        connection.execute('PRAGMA busy_timeout=10000')
        connection.execute('PRAGMA journal_mode=WAL')
        return connection

    def claim(
        self, post_link: str, text_hash: str, vacancy_id: str | None = None
    ) -> str | None:
        """Atomically claim a message across workers before external calls."""
        owner = f'lease:{self._lease_id}:{threading.get_ident()}:{uuid.uuid4().hex}'
        keys = {f'link:{post_link}', f'hash:{text_hash}'}
        if vacancy_id:
            keys.add(f'id:{vacancy_id}')
        stale_locks: list[int] = []
        try:
            with self._claims_connection() as connection:
                connection.execute('BEGIN IMMEDIATE')
                dead = self._dead_claim_owners(connection, keys)
                if dead is None:
                    return None
                dead_owners, stale_locks = dead
                for dead_owner in dead_owners:
                    connection.execute(
                        'DELETE FROM inflight_claims WHERE owner=?', (dead_owner,)
                    )
                now = datetime.now(timezone.utc).isoformat()
                connection.executemany(
                    'INSERT INTO inflight_claims(claim_key, owner, created_at) VALUES (?,?,?)',
                    [(key, owner, now) for key in keys],
                )
        except sqlite3.IntegrityError:
            return None
        finally:
            for descriptor in stale_locks:
                os.close(descriptor)
        return owner

    def release(self, owner: str) -> None:
        with self._claims_connection() as connection:
            connection.execute('DELETE FROM inflight_claims WHERE owner=?', (owner,))

    def _restore(self) -> None:
        if not self.path.exists():
            return

        cutoff = datetime.now(timezone.utc) - self.ttl
        with self.path.open("r", encoding="utf-8") as state_file:
            fcntl.flock(state_file.fileno(), fcntl.LOCK_SH)
            try:
                stat = os.fstat(state_file.fileno())
                identity = (stat.st_dev, stat.st_ino)
                if identity != self._file_identity or stat.st_size < self._read_offset:
                    self.exported_links.clear()
                    self.exported_ids.clear()
                    self.recent_text_hashes.clear()
                    self._text_hash_created_at.clear()
                    self._file_identity = identity
                    self._read_offset = 0
                    self._line_number = 0
                state_file.seek(self._read_offset)
                while True:
                    line = state_file.readline()
                    if not line:
                        break
                    if not line.endswith('\n'):
                        # Legacy files may lack a final newline. An incomplete
                        # event remains unread until the writer finishes it.
                        try:
                            event = json.loads(line)
                        except json.JSONDecodeError:
                            break
                    else:
                        event = None
                    self._read_offset = state_file.tell()
                    self._line_number += 1
                    if not line.strip():
                        continue
                    try:
                        self._restore_event(
                            event if event is not None else json.loads(line), cutoff
                        )
                    except (
                        json.JSONDecodeError,
                        TypeError,
                        ValueError,
                        KeyError,
                    ) as exc:
                        logging.warning(
                            "Пропуск битой строки JSONL %s:%d: %s",
                            self.path,
                            self._line_number,
                            exc,
                        )
            finally:
                fcntl.flock(state_file.fileno(), fcntl.LOCK_UN)

    def _restore_event(
        self,
        event: Any,
        cutoff: datetime,
    ) -> None:
        if not isinstance(event, dict):
            raise TypeError("JSONL-событие должно быть объектом")
        if event.get("event") != "exported":
            return

        post_link = event["post_link"]
        text_hash = event["text_hash"]
        created_at = datetime.fromisoformat(event["created_at"].replace("Z", "+00:00"))
        if created_at.tzinfo is None:
            raise ValueError("created_at должен содержать timezone")
        if not isinstance(post_link, str) or not isinstance(text_hash, str):
            raise TypeError("post_link и text_hash должны быть строками")

        self.exported_links.add(post_link)
        try:
            self.exported_ids.add(build_vacancy_id(post_link))
        except ValueError:
            logging.warning("Не удалось восстановить vacancy ID")
        created_at_utc = created_at.astimezone(timezone.utc)
        if created_at_utc >= cutoff:
            previous = self._text_hash_created_at.get(text_hash)
            if previous is None or created_at_utc > previous:
                self._text_hash_created_at[text_hash] = created_at_utc
            self.recent_text_hashes.add(text_hash)

    def is_duplicate(
        self,
        post_link: str,
        text_hash: str,
        vacancy_id: str | None = None,
    ) -> bool:
        """Проверяет вечный дубль ссылки и TTL-дубль текста."""
        with self._lock:
            # Other worker processes may have appended since this instance
            # started. Replaying is idempotent and keeps JSONL as the authority.
            self._restore()
            now = datetime.now(timezone.utc)
            if now >= self._next_expiry_prune:
                cutoff = now - self.ttl
                for key, created_at in tuple(self._text_hash_created_at.items()):
                    if created_at < cutoff:
                        self._text_hash_created_at.pop(key, None)
                        self.recent_text_hashes.discard(key)
                self._next_expiry_prune = now + timedelta(hours=1)
            if post_link in self.exported_links or (
                vacancy_id is not None and vacancy_id in self.exported_ids
            ):
                return True

            created_at = self._text_hash_created_at.get(text_hash)
            if created_at is None:
                return False
            if created_at < datetime.now(timezone.utc) - self.ttl:
                self._text_hash_created_at.pop(text_hash, None)
                self.recent_text_hashes.discard(text_hash)
                return False
            return True

    def duplicate_reason(
        self,
        post_link: str,
        text_hash: str,
        vacancy_id: str | None = None,
    ) -> str | None:
        """Return the safe aggregate reason for a duplicate without post data."""
        with self._lock:
            if post_link in self.exported_links or (
                vacancy_id is not None and vacancy_id in self.exported_ids
            ):
                return 'duplicate_link_or_id'
            created_at = self._text_hash_created_at.get(text_hash)
            if (
                created_at is not None
                and created_at >= datetime.now(timezone.utc) - self.ttl
            ):
                return 'duplicate_fingerprint'
        return None

    def mark_exported(
        self,
        post_link: str,
        text_hash: str,
        vacancy_id: str | None = None,
    ) -> None:
        """Записывает успешный экспорт одной JSONL-строкой и обновляет sets."""
        created_at = datetime.now().astimezone()
        event = {
            "event": "exported",
            "post_link": post_link,
            "text_hash": text_hash,
            "created_at": created_at.isoformat(),
        }
        serialized = json.dumps(event, ensure_ascii=False, separators=(",", ":"))

        with self._lock:
            with self.path.open("ab+") as state_file:
                fcntl.flock(state_file.fileno(), fcntl.LOCK_EX)
                try:
                    state_file.seek(0, 2)
                    if state_file.tell():
                        state_file.seek(-1, 2)
                        if state_file.read(1) != b'\n':
                            state_file.write(b'\n')
                    state_file.write((serialized + "\n").encode('utf-8'))
                    state_file.flush()
                    os.fsync(state_file.fileno())
                finally:
                    fcntl.flock(state_file.fileno(), fcntl.LOCK_UN)
            self._restore()
            self.exported_links.add(post_link)
            if vacancy_id is not None:
                self.exported_ids.add(vacancy_id)
            self.recent_text_hashes.add(text_hash)
            self._text_hash_created_at[text_hash] = created_at.astimezone(timezone.utc)
