"""Read-only startup verification; never opens a second Telegram session."""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path


def bot_is_ready(
    path: Path,
    started_at: str,
    *,
    now: datetime | None = None,
    allow_guarded_recovery: bool = False,
) -> bool:
    """Require a fresh running heartbeat or an explicitly guarded recovery."""
    try:
        heartbeat = json.loads(path.read_text(encoding='utf-8'))
        updated = datetime.fromisoformat(heartbeat['updated_at'].replace('Z', '+00:00'))
        started = datetime.fromisoformat(started_at.replace('Z', '+00:00'))
        age = ((now or datetime.now(timezone.utc)) - updated).total_seconds()
        if updated < started or not 0 <= age <= 90:
            return False
        if heartbeat['status'] == 'running':
            return True
        if (
            not allow_guarded_recovery
            or heartbeat['status'] != 'degraded'
            or heartbeat.get('degraded_reason')
            not in {'mistral_quota_recovery', 'live_backfill_recovery'}
        ):
            return False
        admin_dir = path.parent
        has_recovery_boundary = any(
            (admin_dir / marker).is_file()
            for marker in ('live-active-guard', 'live-backfill-required')
        )
        delivery_is_held = (admin_dir.parent / 'candidate-delivery.hold').is_file()
        return has_recovery_boundary and delivery_is_held
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


if __name__ == '__main__':
    args = sys.argv[1:]
    if not args:
        sys.exit(2)
    started_at = args[0]
    allow_guarded_recovery = '--allow-guarded-recovery' in args[1:]
    paths = [arg for arg in args[1:] if arg != '--allow-guarded-recovery']
    heartbeat_path = Path(paths[0] if paths else '/app/data/admin/heartbeat.json')
    ready = bot_is_ready(
        heartbeat_path,
        started_at,
        allow_guarded_recovery=allow_guarded_recovery,
    )
    sys.exit(0 if ready else 1)
