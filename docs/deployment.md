# Deployment

The supported production workflow builds a `linux/amd64` image in GitHub Actions and deploys it to a VPS over SSH. The current deployment script expects a `master` checkout at `/home/deploy/apps/dev-job-radar` owned by the `deploy` user. For local usage and configuration, start with the [README](../README.md).

## Prepare the server

1. Install Docker Engine and the Compose plugin. Ensure the `deploy` user can access Docker, has SSH access, and can clone the repository with a read-only GitHub deploy key.
2. Clone the repository to `/home/deploy/apps/dev-job-radar`, check out `master`, copy `.env.example` to `.env`, and configure it on the server. Keep `.env` private.
3. Prepare `data/` for container UID/GID `10001`, and install the Google service-account JSON as `secrets/google-credentials.json`, readable by that UID. The account needs editor access to the spreadsheet.
4. Configure the public hostname in [`deploy/caddy/Caddyfile`](../deploy/caddy/Caddyfile), `ADMIN_ALLOWED_HOSTS`, and `CANDIDATE_MINIAPP_URL`. Use HTTPS and secure cookies for public access. Configure DNS and allow ports 80 and 443.
5. Configure `ADMIN_PASSWORD` and a unique `ADMIN_SESSION_SECRET`; generate the latter with `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`. Set the Telegram, Mistral, Google Sheets, and Candidate Bot variables described in [`.env.example`](../.env.example).

After building or loading the image, authorize the Telegram session once:

```bash
cd /home/deploy/apps/dev-job-radar
docker compose config --quiet
docker compose run --rm bot python scripts/auth.py
```

The session is stored in `data/`. Stop any other process using that session before authorizing or processing history. Enable at least one Telegram source through the admin settings before live monitoring; `TARGET_CHANNELS` is only a first-run bootstrap.

## Deploy

The [production workflow](../.github/workflows/deploy.yml) runs on pushes to `master` and through manual dispatch on `master`. It runs Python and frontend checks, browser e2e tests, and image builds before deployment. Configure these secrets in the GitHub `production` environment:

- `VPS_HOST` and `VPS_USER` (`deploy`)
- `VPS_SSH_KEY`: a dedicated private key authorized on the VPS
- `VPS_KNOWN_HOSTS`: the VPS host key, verified against its fingerprint through a trusted channel

The workflow loads the image over SSH, tags the previous image, and invokes [`scripts/deploy.sh`](../scripts/deploy.sh) with the checked commit SHA. The script validates configuration, starts the services, and checks readiness. On a failed deployment after service changes it stops database writers and attempts to restore the previous image only if it supports the AI catalog and v8 analyses, or if the candidate databases contain no incompatible data. If the compatibility check cannot confirm safety, automatic rollback stops and leaves the data intact. Server `.env`, credentials, session, and data are not replaced by the workflow.

For a manual deployment from the configured server checkout, with the required files and session already in place:

```bash
cd /home/deploy/apps/dev-job-radar
bash scripts/deploy.sh
docker compose --profile candidate ps
```

The script builds the image unless `SKIP_IMAGE_BUILD=1` is set; only use that setting when the intended image is already loaded. The production script starts the Candidate Bot profile, so its required configuration must be present.

Candidate Bot holds an OS lock under `data/admin/` for the lifetime of its long-polling process, preventing duplicate pollers that share the data volume. A Telegram Bot API `409 Conflict` is treated as a fatal polling error rather than retried every five seconds. If it appears, check for another process or host using the same bot token; the local lock cannot coordinate separate servers.

## Verify and recover

```bash
docker compose --profile candidate ps
docker compose logs --tail=100 bot admin
docker compose --profile candidate logs --tail=100 candidate-bot
```

The admin container is limited to 256 MiB of memory with swap disabled. It serves both the admin panel and Candidate Mini App API; reaching the cap can restart that container but does not stop the separate live collector. For request diagnostics, inspect `docker compose logs --tail=200 admin` for `admin_http` entries, which contain only a coarse route group and resource measurements, not raw URLs or query values.

Check service health and the GitHub Actions run. Automatic personal delivery additionally requires `CANDIDATE_PROFILE_DELIVERY_ENABLED=true`, an active matching profile, and an automatic delivery mode. Enabling it on an existing database can deliver accumulated matches; review the backlog first.

### Recover live collection after a stop or overflow

The live collector keeps `data/admin/live-active-guard` from before attaching its listener, including across clean stops, so every subsequent start automatically replays the covered interval. An overflow also stops the live collector and creates `data/admin/live-backfill-required` plus `data/candidate-delivery.hold`. The marker contains a UTC replay boundary and keyed fingerprints of the sources and posts known to be pending; it contains no post text. Startup remains blocked if replay is incomplete. Do not delete the marker to make the healthcheck pass.

1. Keep other Telegram session users stopped. Inspect the bot logs for the overflow and check that the enabled source set has not changed. The recovery process itself owns the one Telethon session; do not run `make auth`, `make history`, or another live collector alongside it.
2. Restart the managed bot container. Replay is capped at 10,000 messages and one hour by default; after reviewing the cause, `LIVE_REPLAY_MAX_MESSAGES` can be raised to 100,000 and `LIVE_REPLAY_DEADLINE_SECONDS` to 21,600 before recreating again. A legacy empty marker needs a reviewed UTC boundary in `LIVE_REPLAY_SINCE`; do not guess the boundary.
3. The collector attaches its live listener before scanning Telegram history from the marker boundary. It reuses the normal idempotent pipeline, checks known pending posts and source fingerprints, and drains intake queued during the scan before clearing the overflow marker; the active guard remains for the next restart. A previously exported duplicate with a confirmed `pending` channel delivery is safely retried through the delivery claim. Replay only requires a pending channel delivery to complete when the post was confirmed for publication; skipped or review-only posts can have a registry row in `pending` state without a channel card being expected. `sending` remains uncertain and blocks replay to prevent duplicate cards. A Mistral `429`, `402` (account credits/billing), or exhausted local quota keeps the marker and hold in place, waits for `Retry-After`/bounded cooldown, and retries the original history interval without restarting the container. A fresh `degraded` heartbeat is deploy-ready only for this Mistral quota recovery and only when the recovery guard or backfill marker and delivery hold are present. A replay timeout, registry persistence failure, uncertain channel send, changed source set, missing known post, or another overflow leaves the guard in place and startup incomplete. A Google Sheets export failure does not block recovery. Restore Mistral credits when a `402` is reported; resolve other non-retryable failures and retry the same window.
4. The guard stays present and replay runs on each subsequent start without a recovery flag. Keep `candidate-delivery.hold` until delivery reservations and any uncertain external sends have been reviewed; release it only after personal delivery has been reconciled. Check bot and candidate-worker health and the safe aggregate counters for queue drops, depth, and oldest age.

The guard boundary is retained across successful restarts, so the replay window grows and may require a reviewed higher cap or a future safe checkpoint mechanism. The configured replay deadline also bounds the subsequent intake-queue drain separately; either phase can take up to that deadline. Long processing or nonstandard retry settings can still exceed it, leaving recovery incomplete and delivery held. Paused monitoring does not attach the listener or perform replay; an existing guard remains until monitoring resumes. If the source set changed, restore the exact enabled set before retrying; the private marker stores source fingerprints, not source IDs. A legacy empty marker lacks known-pending fingerprints, so its reviewed `LIVE_REPLAY_SINCE` boundary needs separate operator validation. Replay can only recover posts still accessible from Telegram. A post that disappeared while the collector was stopped and was never captured among the known pending fingerprints cannot be proven recovered; keep the delivery hold and investigate the source before declaring the gap fully reconciled. The recovery path does not store raw posts or open a second Telegram session.

At recovery startup the collector sets the delivery hold before connecting to Telegram. An incomplete live processing operation also sets the hold and stops collection. The hold gate waits for sends already in progress before it is installed; it cannot retract a send already made. While the guard exists, automatic candidate delivery, manual reconciliation sends, and hold release require the collector's process lease; after a collector crash or stop, new sends and release wait for recovery. Startup publishes a recovery marker under the delivery gate before exposing the lease, so reconciliation cannot release the hold before replay. A send that started before the collector stopped may still complete. Paused monitoring with an existing guard also keeps delivery blocked. On a changed source set, restore the previously enabled sources, replay and reconcile that interval before changing sources; the fingerprint-only guard cannot reconstruct the previous source list.

If recording the overflow or processing-failure marker fails, the hold remains in an unknown-recovery state. Automatic delivery and the reconciliation release command refuse that hold even after another replay: a delayed message may predate the guard, so the replay cannot establish completeness. Investigate and reconcile the affected source and delivery state before any separately reviewed manual intervention. If storage cannot persist even the hold, this protection cannot be guaranteed.

The same unknown state can arise if the process stops after the marker is durable but before replacing the temporary unknown hold with its normal generation. Do not assume that case from the presence of a marker: an earlier marker or an inaccessible delayed post may still hide an unresolved gap. Stop the collector, all registry writers, and candidate delivery; preserve and back up the existing guard, marker, hold and registry before investigating. Compare the affected source history and recorded delivery state using an independently reviewed interval, including posts older than the guard and uncertain sends. Telegram may no longer expose deleted or inaccessible posts, in which case completeness cannot be established. Keep the hold if reconciliation is incomplete or the evidence is unavailable. No automatic command currently clears an unknown hold: any later manual change to it requires a separately reviewed decision that explicitly accepts the remaining gap and includes a rollback plan. Never remove the hold simply to restore service.

If persisting the new unknown hold itself fails, an earlier ordinary hold can remain on disk. Once the shared lock is released another process could release that old hold because no durable record of the new failure exists. Stop delivery and investigate the storage failure; the application cannot reliably prevent release across processes without a durable signal or an independent fail-closed coordination service.

For AI history reanalysis, keep registry writers and delivery workers stopped and the delivery hold in place. The reanalysis command reports unresolved conflicts; use `PYTHONPATH=src python scripts/reanalyze_ai_history.py --candidate-db PATH --list-conflicts` to list review keys and text hashes without printing vacancy text. Inspect the relevant stored source and versions privately, compare them with the current source, and select the verified hash using `--resolve-conflict REVIEW_KEY TEXT_HASH --workers-stopped`. Never infer the newest version from analysis completion order. Then run the normal bounded `--apply --workers-stopped` batch and reconcile delivery before releasing the hold. If the source cannot be verified, leave the conflict unresolved and the vacancy hidden. Treat the SQLite database and any inspected source text as private.

Before restoring the previous image manually, confirm it can read the current candidate databases. The AI catalog migration changes existing profiles and v8 analyses cannot be read by pre-AI images. A database backup alone does not include external Telegram deliveries or changes made after the backup. If automatic rollback stopped on compatibility, preserve the current databases, inspect logs, and recover with a compatible image or a reviewed forward fix; do not blindly restore an old database or start the pre-AI image against migrated data.

For recovery after the compatibility guard stops a rollback:

1. Keep the bot, admin, and candidate worker stopped. Confirm with `docker compose --profile candidate ps -a`; if needed, run `docker compose --profile candidate stop bot admin candidate-bot`.
2. Preserve the stopped data directory, including SQLite WAL and shared-memory files, in a private location outside the checkout. For example, create a directory with `umask 077; mkdir -p /home/deploy/recovery` and copy `data/` into a **new**, uniquely named subdirectory using `cp -a`. Verify sufficient space and that the copy succeeded before proceeding. The backup includes sensitive user data and Telegram sessions.
3. Review the failure and image revisions. Prefer deploying a corrected image that understands the AI catalog and v8 analyses through the normal verified workflow. Verify all service health checks after it starts.
4. If an older image is essential, first assess and explicitly reconcile profiles, saved vacancies, delivery reservations and history, search state, and external Telegram sends made after any candidate backup. Restoring a pre-upgrade SQLite backup discards later local writes and can cause omissions or duplicate notifications because Telegram sends cannot be rolled back. A backup is therefore not an automatic recovery procedure. Keep services stopped until a reviewed recovery procedure accounts for these changes.

When compatibility has been verified, restore the previous image:

```bash
cd /home/deploy/apps/dev-job-radar
docker tag dev-job-radar-bot:previous dev-job-radar-bot:latest
docker compose --profile candidate up -d --no-build --remove-orphans
docker compose --profile candidate ps
```

Verify service health after restart. Revert source changes with a new `git revert` commit rather than resetting the server checkout. Back up `data/` and protect `.env`, the Google credentials, and Telegram sessions; do not remove persistent data during cleanup.
