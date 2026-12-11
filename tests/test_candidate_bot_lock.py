from threading import Event, Thread

from tg_vacancy_bot.telegram.candidate_bot_lock import (
    CandidateBotInstanceLock,
)


def test_candidate_bot_lock_serializes_pollers_and_releases_on_exit(tmp_path):
    lock_path = tmp_path / 'admin' / 'candidate-bot.lock'
    second_acquired = Event()
    release_second = Event()

    def acquire_second_lock():
        with CandidateBotInstanceLock(lock_path):
            second_acquired.set()
            release_second.wait(timeout=2)

    second = Thread(target=acquire_second_lock)
    try:
        with CandidateBotInstanceLock(lock_path):
            second.start()
            assert not second_acquired.wait(timeout=0.1)
        assert second_acquired.wait(timeout=1)
    finally:
        release_second.set()
        second.join(timeout=1)
    assert not second.is_alive()
