import json
from datetime import datetime, timedelta, timezone

import pytest

from tg_vacancy_bot.deploy_health import bot_is_ready


@pytest.mark.parametrize(
    ('status', 'updated', 'expected'),
    [
        ('running', '2026-09-10T12:00:30+00:00', True),
        ('running', '2026-09-10T11:59:59+00:00', False),
        ('running', '2026-09-10T11:58:00+00:00', False),
        ('running', '2026-09-10T12:02:00+00:00', False),
        ('paused', '2026-09-10T12:00:30+00:00', False),
        ('stopped', '2026-09-10T12:00:30+00:00', False),
    ],
)
def test_readiness_rejects_old_or_inactive_heartbeat(
    tmp_path, status, updated, expected
):
    path = tmp_path / 'heartbeat.json'
    path.write_text(json.dumps({'status': status, 'updated_at': updated}))
    assert (
        bot_is_ready(
            path,
            '2026-09-10T12:00:00.123456789Z',
            now=datetime(2026, 9, 10, 12, 1, tzinfo=timezone.utc),
        )
        is expected
    )


@pytest.mark.parametrize('contents', [None, '{', '[]', '{}', '{"updated_at": null}'])
def test_readiness_handles_missing_or_invalid_state(tmp_path, contents):
    path = tmp_path / 'heartbeat.json'
    if contents is not None:
        path.write_text(contents)
    assert not bot_is_ready(path, '2026-09-10T12:00:00Z')


def test_deploy_readiness_accepts_only_guarded_mistral_recovery(tmp_path):
    admin_dir = tmp_path / 'admin'
    admin_dir.mkdir()
    path = admin_dir / 'heartbeat.json'
    now = datetime.now(timezone.utc)
    path.write_text(
        json.dumps(
            {
                'status': 'degraded',
                'degraded_reason': 'mistral_quota_recovery',
                'updated_at': now.isoformat(),
            }
        )
    )
    (admin_dir / 'live-active-guard').write_text('{}')
    (tmp_path / 'candidate-delivery.hold').write_text('held')
    started_at = (now - timedelta(seconds=1)).isoformat()

    assert not bot_is_ready(path, started_at, now=now)
    assert bot_is_ready(path, started_at, now=now, allow_guarded_recovery=True)

    (tmp_path / 'candidate-delivery.hold').unlink()
    assert not bot_is_ready(path, started_at, now=now, allow_guarded_recovery=True)
    (tmp_path / 'candidate-delivery.hold').write_text('held')
    (admin_dir / 'live-active-guard').unlink()
    assert not bot_is_ready(path, started_at, now=now, allow_guarded_recovery=True)
    (admin_dir / 'live-active-guard').write_text('{}')
    payload = json.loads(path.read_text())
    payload['degraded_reason'] = 'queue_overflow'
    path.write_text(json.dumps(payload))
    assert not bot_is_ready(path, started_at, now=now, allow_guarded_recovery=True)


def test_deploy_readiness_accepts_fresh_guarded_live_replay(tmp_path):
    admin_dir = tmp_path / 'admin'
    admin_dir.mkdir()
    path = admin_dir / 'heartbeat.json'
    now = datetime.now(timezone.utc)
    path.write_text(
        json.dumps(
            {
                'status': 'degraded',
                'degraded_reason': 'live_backfill_recovery',
                'updated_at': now.isoformat(),
            }
        )
    )
    (admin_dir / 'live-active-guard').write_text('{}')
    (tmp_path / 'candidate-delivery.hold').write_text('held')
    started_at = (now - timedelta(seconds=1)).isoformat()

    assert bot_is_ready(path, started_at, now=now, allow_guarded_recovery=True)
    (tmp_path / 'candidate-delivery.hold').unlink()
    assert not bot_is_ready(path, started_at, now=now, allow_guarded_recovery=True)
