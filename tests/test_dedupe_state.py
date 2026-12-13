import json
import logging
import multiprocessing
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from tg_vacancy_bot.pipeline.dedupe_state import JsonlDedupeState


def _event(post_link: str, text_hash: str, created_at: datetime) -> str:
    return json.dumps(
        {
            "event": "exported",
            "post_link": post_link,
            "text_hash": text_hash,
            "created_at": created_at.isoformat(),
        }
    )


def test_duplicate_by_link_is_permanent(tmp_path) -> None:
    state_path = tmp_path / "state.jsonl"
    old_date = datetime.now(timezone.utc) - timedelta(days=365)
    state_path.write_text(
        _event("https://t.me/jobs/1", "old-hash", old_date) + "\n",
        encoding="utf-8",
    )

    state = JsonlDedupeState(state_path, ttl_days=30)

    assert state.is_duplicate("https://t.me/jobs/1", "another-hash")


def test_duplicate_by_text_hash_inside_ttl(tmp_path) -> None:
    state_path = tmp_path / "state.jsonl"
    recent_date = datetime.now(timezone.utc) - timedelta(days=1)
    state_path.write_text(
        _event("https://t.me/jobs/1", "recent-hash", recent_date) + "\n",
        encoding="utf-8",
    )

    state = JsonlDedupeState(state_path, ttl_days=30)

    assert state.is_duplicate("https://t.me/other/2", "recent-hash")


def test_text_hash_older_than_ttl_does_not_block(tmp_path) -> None:
    state_path = tmp_path / "state.jsonl"
    old_date = datetime.now(timezone.utc) - timedelta(days=31)
    state_path.write_text(
        _event("https://t.me/jobs/1", "old-hash", old_date) + "\n",
        encoding="utf-8",
    )

    state = JsonlDedupeState(state_path, ttl_days=30)

    assert not state.is_duplicate("https://t.me/other/2", "old-hash")
    assert "old-hash" not in state.recent_text_hashes


def test_broken_jsonl_line_is_skipped(tmp_path, caplog) -> None:
    state_path = tmp_path / "state.jsonl"
    recent_date = datetime.now(timezone.utc)
    state_path.write_text(
        "not-json\n" + _event("https://t.me/jobs/1", "valid-hash", recent_date) + "\n",
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING):
        state = JsonlDedupeState(state_path, ttl_days=30)

    assert state.is_duplicate("https://t.me/jobs/1", "different-hash")
    assert "Пропуск битой строки JSONL" in caplog.text


def test_mark_exported_appends_line_and_updates_sets(tmp_path) -> None:
    state_path = tmp_path / "nested" / "state.jsonl"
    state = JsonlDedupeState(state_path, ttl_days=30)

    state.mark_exported("https://t.me/jobs/123", "text-hash")

    assert "https://t.me/jobs/123" in state.exported_links
    assert "text-hash" in state.recent_text_hashes
    saved_event = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved_event["event"] == "exported"
    assert saved_event["post_link"] == "https://t.me/jobs/123"
    assert saved_event["text_hash"] == "text-hash"
    assert datetime.fromisoformat(saved_event["created_at"]).tzinfo is not None


def test_duplicate_by_stable_vacancy_id(tmp_path) -> None:
    state = JsonlDedupeState(tmp_path / "state.jsonl", ttl_days=30)
    state.mark_exported(
        "https://t.me/RemoteGeekJob/40909",
        "hash",
        "remotegeekjob_40909",
    )

    assert state.is_duplicate(
        "https://t.me/other/1",
        "different-hash",
        "remotegeekjob_40909",
    )
    assert (
        state.duplicate_reason(
            'https://t.me/other/1', 'different-hash', 'remotegeekjob_40909'
        )
        == 'duplicate_link_or_id'
    )


def test_duplicate_reason_for_recent_fingerprint(tmp_path) -> None:
    state = JsonlDedupeState(tmp_path / 'state.jsonl', ttl_days=30)
    state.mark_exported('https://t.me/jobs/1', 'same-text')

    assert state.duplicate_reason('https://t.me/other/2', 'same-text') == (
        'duplicate_fingerprint'
    )


def test_replay_consumes_only_appended_events_and_restarts(tmp_path, monkeypatch):
    path = tmp_path / 'state.jsonl'
    now = datetime.now(timezone.utc)
    path.write_text(
        ''.join(
            _event(f'https://t.me/jobs/{i}', f'hash-{i}', now) + '\n' for i in range(40)
        ),
        encoding='utf-8',
    )
    state = JsonlDedupeState(path, 30)
    calls = 0
    original = state._restore_event

    def counted(event, cutoff):
        nonlocal calls
        calls += 1
        original(event, cutoff)

    monkeypatch.setattr(state, '_restore_event', counted)
    for _ in range(10):
        assert not state.is_duplicate('https://t.me/other/500', 'unseen')
    assert calls == 0
    peer = JsonlDedupeState(path, 30)
    peer.mark_exported('https://t.me/jobs/100', 'new-hash')
    assert state.is_duplicate('https://t.me/jobs/100', 'unseen')
    assert calls == 1
    assert JsonlDedupeState(path, 30).is_duplicate('https://t.me/jobs/100', 'unseen')


def test_replay_rebuilds_after_rotation_and_ignores_partial_tail(tmp_path):
    path = tmp_path / 'state.jsonl'
    now = datetime.now(timezone.utc)
    path.write_text(_event('https://t.me/jobs/1', 'old', now) + '\n', encoding='utf-8')
    state = JsonlDedupeState(path, 30)
    replacement = tmp_path / 'replacement.jsonl'
    replacement.write_text(
        _event('https://t.me/jobs/2', 'new', now) + '\n', encoding='utf-8'
    )
    replacement.replace(path)
    assert not state.is_duplicate('https://t.me/jobs/1', 'old')
    assert state.is_duplicate('https://t.me/jobs/2', 'other')
    with path.open('a', encoding='utf-8') as stream:
        stream.write(_event('https://t.me/jobs/3', 'third', now)[:-3])
    assert not state.is_duplicate('https://t.me/jobs/3', 'third')
    with path.open('a', encoding='utf-8') as stream:
        stream.write(_event('https://t.me/jobs/3', 'third', now)[-3:] + '\n')
    assert state.is_duplicate('https://t.me/jobs/3', 'other')


def test_legacy_final_event_without_newline_is_restored(tmp_path):
    path = tmp_path / 'state.jsonl'
    path.write_text(
        _event('https://t.me/jobs/99', 'hash', datetime.now(timezone.utc)),
        encoding='utf-8',
    )
    state = JsonlDedupeState(path, 30)
    assert state.is_duplicate('https://t.me/jobs/99', 'different')
    state.mark_exported('https://t.me/jobs/100', 'next')
    assert JsonlDedupeState(path, 30).is_duplicate('https://t.me/jobs/100', 'different')


def test_concurrent_claim_and_mark_are_visible_across_instances(tmp_path):
    path = tmp_path / 'state.jsonl'
    first = JsonlDedupeState(path, 30)
    second = JsonlDedupeState(path, 30)
    link = 'https://t.me/jobs/1'
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(
            pool.map(lambda state: state.claim(link, 'same'), (first, second))
        )
    assert sum(owner is not None for owner in claims) == 1
    winner = first if claims[0] else second
    loser = second if claims[0] else first
    winner.mark_exported(link, 'same')
    winner.release(next(owner for owner in claims if owner is not None))
    assert loser.is_duplicate(link, 'different')
    assert loser.is_duplicate('https://t.me/other/2', 'same')


def _claim_in_child(path, ready, release):
    state = JsonlDedupeState(path, 30)
    ready.send(state.claim('https://t.me/jobs/1', 'same'))
    release.recv()
    os._exit(0)


def test_claim_reclaimed_only_after_owner_process_dies(tmp_path):
    path = tmp_path / 'state.jsonl'
    ready_parent, ready_child = multiprocessing.Pipe()
    release_parent, release_child = multiprocessing.Pipe()
    process = multiprocessing.Process(
        target=_claim_in_child, args=(path, ready_child, release_child)
    )
    process.start()
    try:
        assert ready_parent.poll(5)
        assert ready_parent.recv()
        contender = JsonlDedupeState(path, 30)
        assert contender.claim('https://t.me/jobs/1', 'same') is None
        release_parent.send(True)
        process.join(5)
        assert process.exitcode == 0
        reclaimed = contender.claim('https://t.me/jobs/1', 'same')
        assert reclaimed is not None
        contender.release(reclaimed)
    finally:
        if process.is_alive():
            process.terminate()
            process.join(5)


def test_unproven_legacy_claim_is_not_reclaimed_by_age(tmp_path):
    import sqlite3

    path = tmp_path / 'state.jsonl'
    state = JsonlDedupeState(path, 30)
    with sqlite3.connect(state.claims_path) as connection:
        connection.execute(
            'INSERT INTO inflight_claims VALUES (?,?,?)',
            ('link:https://t.me/jobs/1', 'legacy-owner', '2000-01-01T00:00:00+00:00'),
        )
    assert state.claim('https://t.me/jobs/1', 'same') is None


def test_claim_with_missing_owner_lease_fails_closed(tmp_path):
    import sqlite3

    path = tmp_path / 'state.jsonl'
    state = JsonlDedupeState(path, 30)
    with sqlite3.connect(state.claims_path) as connection:
        connection.execute(
            'INSERT INTO inflight_claims VALUES (?,?,?)',
            (
                'link:https://t.me/jobs/1',
                f'lease:{"0" * 32}:owner',
                '2000-01-01T00:00:00+00:00',
            ),
        )
    assert state.claim('https://t.me/jobs/1', 'same') is None
