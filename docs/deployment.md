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

## Verify and recover

```bash
docker compose --profile candidate ps
docker compose logs --tail=100 bot admin
docker compose --profile candidate logs --tail=100 candidate-bot
```

Check service health and the GitHub Actions run. Automatic personal delivery additionally requires `CANDIDATE_PROFILE_DELIVERY_ENABLED=true`, an active matching profile, and an automatic delivery mode. Enabling it on an existing database can deliver accumulated matches; review the backlog first.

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
