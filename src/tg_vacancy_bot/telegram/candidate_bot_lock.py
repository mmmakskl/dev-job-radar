"""Prevent multiple processes sharing DATA_DIR from polling one bot token."""

import fcntl
import logging
from pathlib import Path
from typing import TextIO


class CandidateBotInstanceLock:
    """Holds an OS lock for the lifetime of the candidate Bot API worker."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._stream: TextIO | None = None

    def __enter__(self) -> 'CandidateBotInstanceLock':
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stream = self.path.open('a+')
        try:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                logging.warning(
                    'Another candidate bot process holds the polling lock; waiting.'
                )
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        except OSError:
            stream.close()
            raise
        self._stream = stream
        return self

    def __exit__(self, *_exc_info: object) -> None:
        if self._stream is None:
            return
        try:
            fcntl.flock(self._stream.fileno(), fcntl.LOCK_UN)
        finally:
            self._stream.close()
            self._stream = None
