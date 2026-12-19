# Dev Job Radar

Dev Job Radar collects job posts from Telegram, analyzes them with configured AI provider APIs, and helps candidates find relevant vacancies. A Telegram bot and Mini App provide a personal feed; an admin panel manages sources and operations. Confirmed Go vacancies can also be exported to Google Sheets.

## What it does

- Monitors configured Telegram channels and can process historical messages.
- Classifies vacancies across a catalog of roles, keeps the original text, and deduplicates posts in a shared registry.
- Matches candidates by role, skills, seniority, work format, region, and the language of the vacancy. Unspecified filter values do not exclude a vacancy.
- Offers a personal feed, saved vacancies, and immediate or hourly Telegram delivery when enabled. The Mini App lets users manage profiles and read the source text.
- Provides an admin panel, optional Premium and Threads search, and full and concise Google Sheets exports for confirmed Go vacancies.

Google Sheets export is best effort: each export gets one application-level attempt. An export failure or uncertain response does not block the registry, publication, or candidate delivery; a remote write may have succeeded even if its response was lost. See the [architecture decision](docs/CANDIDATE_BOT_MULTIDIRECTION_PLAN.md) for the trade-offs.

The project uses Python 3.12, Telethon, Cloudflare Workers AI, Gemini, OpenRouter, SQLite, Google Sheets, and a Next.js frontend.

## Requirements

- Python 3.12, `make`, and Node.js 22 for frontend development.
- Telegram API credentials from [my.telegram.org](https://my.telegram.org/), and a Telegram account for the userbot.
- An API key for [Cloudflare Workers AI](https://developers.cloudflare.com/workers-ai/configuration/open-ai-compatibility/), [Gemini](https://ai.google.dev/gemini-api/docs/api-key), or [OpenRouter](https://openrouter.ai/settings/keys); legacy Mistral remains available.
- A Google service account with the Sheets API enabled and editor access to the target spreadsheet.
- Docker Engine and Compose for container deployment. A separate Telegram Bot API token is needed for Candidate Bot.

## Quick start

```bash
git clone https://github.com/mmmakskl/dev-job-radar.git
cd dev-job-radar
make init
```

`make init` creates a virtual environment, installs runtime and development dependencies, creates `.env` if missing, and prepares `data/`. Edit `.env` and set at least `API_ID`, `API_HASH`, one AI provider key, and `GOOGLE_SHEET_URL`. Cloudflare requires both `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID`. Place the Google service-account JSON at `credentials.json`, or set `GOOGLE_CREDENTIALS_PATH` to its location.

Set `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID`, `GEMINI_API_KEY`, or `OPENROUTER_API_KEY` in `.env` to enable automatic routing among configured providers. The router uses an explicit free-model allowlist, keeps quota cooldowns in `DATA_DIR/admin/ai-router-state.json`, and logs safe switch reasons. Cloudflare Workers Free includes [10,000 neurons per day](https://developers.cloudflare.com/workers-ai/platform/pricing/) shared by all models; it has no fixed request count. A paid Cloudflare plan can bill usage beyond that allocation, so use the Free plan if you require a hard free ceiling. Gemini and OpenRouter quotas depend on the account. With none of these keys, the existing Mistral path remains active.

The verified Gemini pool includes `gemini-3.5-flash-lite`, `gemini-3.1-flash-lite`, `gemini-3.6-flash`, and `gemini-3.8-flash`; all accepted the project's structured vacancy schema in a synthetic production check. The [Gemini pricing page](https://ai.google.dev/gemini-api/docs/pricing) lists a Free tier for these models, but account limits may be much lower for Flash models. A confirmed Gemini Free-tier daily quota response pauses that model until the [documented Pacific midnight reset](https://ai.google.dev/gemini-api/docs/rate-limits), while short limits wait once on the same model before switching.

Set `MISTRAL_MODEL` in `.env` to select the vacancy analysis model (for example, `ministral-3b-latest`). It takes precedence over the model saved in the admin panel after the process restarts. The model must be available to your Mistral API key; changing it does not raise the provider's rate limit or the app's `MISTRAL_DAILY_LIMIT`.

Optional AI tracing uses Langfuse when `LANGFUSE_ENABLED=true` and both `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` are set; `LANGFUSE_BASE_URL` defaults to `http://localhost:3000`. Set this URL to an address reachable from the bot container: `localhost` inside a container refers to that container, not the host or your laptop. Router traces record provider, model, latency, token usage where returned, attempt and error type; legacy Mistral traces may also record result category. Vacancy text and model output are excluded unless `LANGFUSE_CAPTURE_CONTENT=true` is explicitly enabled. These are LLM traces, while bot operational counters remain in the admin telemetry. The Langfuse 5.x SDK requires a self-hosted server version 4.59.0 or newer.

Admin telemetry retention and metric aggregation process journal records incrementally to limit memory use on small servers. Retention rewrites a journal through a temporary file when records expire, so the data volume needs enough free space for the retained records during cleanup.

The Compose bot service enables `LANGFUSE_CAPTURE_CONTENT` by default, sending prompts, vacancy text and model responses to the configured Langfuse project. Set `LANGFUSE_CAPTURE_CONTENT=false` in `.env` to disable content capture. Existing traces are not modified by this setting.

```bash
make auth       # authorize the Telegram userbot via QR code
make channels   # discover accessible Telegram channels
make run        # monitor configured sources
```

To configure sources locally, set `ADMIN_PASSWORD`, `ADMIN_SESSION_SECRET`, and `ADMIN_COOKIE_SECURE=false` in `.env`, then start the admin panel:

```bash
make web-check
ADMIN_STATIC_DIR="$PWD/web/out" PYTHONPATH=src venv/bin/python -m uvicorn tg_vacancy_bot.admin.api:app --reload
```

Open `http://127.0.0.1:8000`, sign in, and configure the Telegram sources. `TARGET_CHANNELS` is an optional one-time bootstrap for an empty settings database. Run `make history` to process past messages. Do not run authorization, history, and live monitoring concurrently against the same Telegram session.

In Premium search results, choosing “Добавить канал в источники” queues the source action immediately and shows its status on the vacancy. The channel becomes available to monitoring after the required restart.

## Candidate Bot and Mini App

1. Create a bot through Telegram, add it as an administrator to the configured channel, and set `CANDIDATE_BOT_ENABLED=true`, `CANDIDATE_BOT_TOKEN`, `CANDIDATE_BOT_CHANNEL`, and `CANDIDATE_BOT_ALLOWED_USER_IDS` in `.env`.
2. Set `CANDIDATE_PROFILE_DELIVERY_ENABLED=true` to enable automatic personal delivery. A profile must be active and use immediate or hourly delivery; manual mode only shows the feed. Review the backlog before enabling delivery on an existing database.
3. Run `make candidate-bot` alongside the live collector. Start the bot in Telegram, create and activate a profile, then use its feed or Mini App.
4. For the Mini App, configure the public HTTPS `CANDIDATE_MINIAPP_URL` and the admin/candidate web service. Browser login can also use a one-time code issued by the bot.

The Mini App and bot use the same profile and registry. Candidate Bot prepares matches for each active profile in bounded background batches even while the Mini App is closed; after a profile change, the Mini App can show confirmed vacancies as they become available. Matching first narrows the registry to indexed, direction-compatible classifications and, for catalog profiles, the selected role; uncertain compatible classifications remain under review. Progress counts this profile-specific candidate set, not every analyzed vacancy. New registry entries are prioritized while at least one oldest pending entry is included in each batch when a backlog exists. `manual` profiles receive feed updates but no automatic messages; `immediate` and `hourly` profiles use the corresponding delivery mode. Pages contain up to five vacancies and use a stable cursor for navigation. Temporary feed filters narrow the active profile's matches without changing its settings or notifications; persistent filters are edited in the profile. Missing source text is shown as unavailable; the application does not invent a description.

The Mini App uses short transitions for vacancy details, filters, confirmations, and search status. Reduced motion removes positional movement. New background matches appear in place without replaying the feed entrance. Vacancy titles lead the feed, profile settings stay visible above it, and original posts open in a separate reading surface. Sign-in and startup use the same palette as the rest of the Mini App. Keyboard users can dismiss Mini App filters and admin confirmations with Escape and resume from the triggering control.

AI Engineering offers AI Engineer and Applied AI Engineer profiles. Data/ML offers Data Scientist, Data Engineer, ML Engineer and MLOps Engineer. Existing AI Engineer profiles retain their preferences when moved to AI Engineering. Role-specific skills and Premium search queries use the same profile filters as the rest of the catalog.

Operators can inspect a bounded batch of retained AI/ML source texts from the last 60 days with `PYTHONPATH=src python scripts/reanalyze_ai_history.py --candidate-db PATH`. The default is read-only. Before applying, stop all registry writers and delivery workers, back up the database, create `candidate-delivery.hold` in `DATA_DIR`, and run the same command with `--apply --workers-stopped`. Each batch is limited to 100 items (25 by default), consumes the shared Mistral quota, and stops on errors. Repeat the command to resume; already updated analyses are skipped. An unconfirmed result leaves the previous analysis intact and prints a hashed review key; after investigation an operator can explicitly pass `--skip-review-key KEY` (repeat for each reviewed key) to continue. Keep delivery held while reconciling the backfill as described in the registry operations guide.

The delivery worker checks every five seconds for active profiles using automatic delivery. Manual profiles do not trigger delivery scans. Hourly delivery skips repeat scans within the same local hour when the registry has not changed; outstanding reservations remain eligible for recovery.

When the application's daily Mistral limit is exhausted, Premium search stops with a partial result and reports that the limit resets at 00:00 UTC.

The Candidate Bot checks daily for registry analyses older than 60 days and prunes at most 100 eligible vacancies per pass. It defers while search work is active, protects saved vacancies and uncertain deliveries, and creates a private SQLite backup at `data/backups/registry-retention-latest.sqlite3` before changing data. Source identities and delivery history remain available. SQLite does not automatically return freed space to the filesystem.

Operators can inspect a batch with `PYTHONPATH=src python scripts/prune_registry.py --candidate-db PATH`. The command defaults to a dry run. For manual application, stop all writers and search workers, then add `--apply --workers-stopped --backup NEW_PATH`.

## Configuration

[`.env.example`](.env.example) lists the available environment variables and their defaults. The most important groups are:

| Purpose | Variables |
| --- | --- |
| Telegram userbot | `API_ID`, `API_HASH`, `SESSION_NAME` |
| Analysis and export | `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`, `GEMINI_API_KEY`, `OPENROUTER_API_KEY`, `MISTRAL_API_KEY` (legacy), `MISTRAL_MODEL`, `MISTRAL_DAILY_LIMIT`, `LANGFUSE_ENABLED`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_BASE_URL`, `LANGFUSE_CAPTURE_CONTENT`, `GOOGLE_SHEET_URL`, `GOOGLE_CREDENTIALS_PATH` |
| Candidate Bot | `CANDIDATE_BOT_ENABLED`, `CANDIDATE_BOT_TOKEN`, `CANDIDATE_BOT_CHANNEL`, `CANDIDATE_BOT_ALLOWED_USER_IDS`, `CANDIDATE_PROFILE_DELIVERY_ENABLED` |
| Web access | `ADMIN_PASSWORD`, `ADMIN_SESSION_SECRET`, `ADMIN_ALLOWED_HOSTS`, `ADMIN_COOKIE_SECURE`, `CANDIDATE_MINIAPP_URL` |
| Optional search | `CANDIDATE_CATALOG_SEARCH_ENABLED`, `PREMIUM_GLOBAL_SEARCH_ENABLED`, `THREADS_ENABLED` |

Runtime source settings and operational policies are stored in SQLite and managed through the admin panel. `.env`, credentials, Telegram sessions, and `data/` contain secrets or user data and must stay out of Git.

## Run with Docker

Prepare `.env`, `data/`, and `secrets/google-credentials.json`; the Compose configuration mounts the service-account file read-only. Authorize the Telegram session in the container before starting live monitoring. The `candidate` profile enables the personal bot.

```bash
docker compose build
docker compose run --rm bot python scripts/auth.py
docker compose --profile candidate up -d
docker compose --profile candidate ps
```

Compose exposes the admin service on `127.0.0.1:8080`; Caddy provides the HTTPS reverse proxy. Set the allowed hosts, public domain, and secure cookie settings for the deployment. See the [deployment guide](docs/deployment.md) before using this configuration on a server.

After the collector has run once, every restart, including a clean restart, automatically replays the retained guard interval. Recovery holds candidate delivery; review reservations and uncertain sends before manually releasing the hold. The replay boundary currently does not advance after successful recovery, so the window grows and can eventually exceed the configured limits. The default active replay deadline is six hours, with the existing 10000-message cap; both can be adjusted within CLI bounds for a reviewed recovery. Queue overflow also stops collection and requires recovery. Replay cannot guarantee recovery of posts that are no longer accessible in Telegram. Follow the [recovery procedure](docs/deployment.md#recover-live-collection-after-a-stop-or-overflow) when recovery needs intervention.

During guarded replay, deployment health can report a fresh degraded heartbeat as ready only while both the replay guard and candidate delivery hold exist. This allows a long replay to continue without deployment rollback; it does not mean replay or delivery reconciliation has completed.

In-flight dedupe claims now carry a process lease on the shared data volume. Replay can reclaim a claim after the owner process exits, then rechecks durable dedupe and channel delivery state before processing. Legacy claims without a lease still require the stopped-writer backup and reconciliation procedure. Exhausted retries for a transient AI provider error pause guarded replay for a bounded interval instead of restarting the collector; the current model remains selected until a confirmed quota response permits switching. Within the same attached Telegram session, replay resumes after the last completed message instead of rescanning completed posts; a process restart still replays from the durable guard because that offset is deliberately not persisted.

While a live guard exists, automatic candidate delivery also requires the collector process to hold its lease. If the collector stops, delivery waits for recovery; a send that already started cannot be recalled. With monitoring paused, an existing guard keeps automatic delivery blocked until collection resumes and recovery is reviewed.

## Development and checks

```bash
make check           # Python syntax and offline tests
make lint            # Ruff
make format-check    # Black
make security        # audit runtime dependencies
make web-check       # frontend typecheck, unit tests, and build
npm --prefix web run test:e2e
```

`make ci` also builds the Docker image. Ordinary tests use mocks and do not require live API access. `make smoke` contacts Telegram and requires a valid session.
GitHub Actions also exercises container activation and rollback using the image built by `make ci` and historical source from Git; it requires Docker and Git history but no production credentials. The historical source runs with the current image's dependencies. To test historical dependencies too, supply a separate image with `BRIDGE_LEGACY_IMAGE`.
The browser tests use the exported frontend and Playwright Chromium; run `make web-build` and `npm --prefix web exec -- playwright install chromium` first if needed.

## Project layout

```text
src/tg_vacancy_bot/  Python application: pipeline, registry, integrations, and APIs
scripts/             entry points and operational commands
web/                 admin panel and Candidate Mini App
tests/               offline Python tests
docs/                architecture, operations, and historical documentation
deploy/              reverse proxy and systemd configuration
```

See the [documentation index](docs/README.md) for deployment, registry operations, and architectural decisions. GitHub Actions runs checks on changes; pushes to `master` run the configured production deployment after checks pass.
