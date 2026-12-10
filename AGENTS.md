\# [AGENTS.md](http://AGENTS.md) — Repository Guidelines & Agent Rules

\## 1. Project Overview & Architecture

\*\*Dev Job Radar\*\* collects job posts from Telegram channels, classifies and deduplicates them via Mistral into a shared SQLite registry, and delivers personalized feeds via a Telegram Candidate Bot, a Next.js Mini App, and an Admin Panel. Confirmed Go vacancies can also be exported to Google Sheets.

\### Directory Layout

\- `src/tg_vacancy_bot/` — Core Python 3.12 application (pipeline, shared SQLite registry, candidate matching, delivery worker, FastAPI admin/candidate APIs, Google Sheets export).

\- `scripts/` — CLI entry points (`run_[live.py](http://live.py)`, `parse_[history.py](http://history.py)`, [`auth.py`](http://auth.py), `discover_[channels.py](http://channels.py)`, `reanalyze_ai_[history.py](http://history.py)`, `prune_[registry.py](http://registry.py)`). `scripts/test_[userbot.py](http://userbot.py)` is an interactive connectivity smoke test, not an automated test.

\- `web/` — Next.js 22 frontend for the Admin Panel and Candidate Mini App.

\- `tests/` — Offline pytest test suite (`test_<module>.py`).

\- `docs/` — Architecture decisions, operational guides, and historical plans.

\- `deploy/` — Caddy reverse proxy and systemd configurations.

\- \*\*Non-source (do not commit):\*\* `venv/`, `data/`, `.env`, `credentials.json`, `secrets/`, `*.session`, `web/out/`, caches.

\### Mandatory Architectural Context

\- Before implementing Candidate Bot features involving candidate profiles, vacancy tracks, source integration, or the shared vacancy registry, \*\*read `docs/CANDIDATE_BOT_MULTIDIRECTION_[PLAN.md](http://PLAN.md)` first\*\* and follow its accepted decisions and invariants. If an approved architectural decision changes, update that document before changing code.

\---

\## 2. Strict Security & Operational Boundaries

\- \*\*Secrets & Privacy:\*\* NEVER read, print to logs, index, or commit `.env`, `credentials.json`, `secrets/*`, `*.session`, API keys, chat IDs, or exported user/vacancy data. Keep all file operations strictly inside the repository workspace.

\- \*\*Destructive Actions:\*\* NEVER execute `git commit`, `git push --force`, `rm -rf`, `DROP`, or `DELETE` without explicit human confirmation.

\- \*\*External Scripts:\*\* NEVER run unverified external shell commands (`curl | bash`, `eval`) without manual inspection.

\- \*\*Telegram Session Lock:\*\* NEVER run `make auth`, `make history`, and `make run` concurrently against the same Telegram `.session` file.

\- \*\*Database Safety:\*\*

  \- All schema migrations must be reversible (`up`/`down`) and avoid long-running table locks.

  \- Operational scripts (`scripts/reanalyze_ai_[history.py](http://history.py)`, `scripts/prune_[registry.py](http://registry.py)`) default to dry-run. Never pass `--apply` without stopping registry writers/delivery workers, creating a SQLite backup, and setting `candidate-delivery.hold` in `DATA_DIR`.

\---

\## 3. Setup, Run & Validation Commands

```bash

make init               # Create venv, install runtime + dev deps, init .env and data/

make auth               # Authorize Telegram userbot via QR code

make channels           # Discover accessible Telegram channels

make run                # Run live collector

make candidate-bot      # Run Candidate Bot & delivery worker
```

### Mandatory Pre-Submission Checks

Run all relevant checks before considering a task complete:

Bash

```shell
make check              # Python syntax check (compileall) + offline pytest suite
make lint               # Ruff linter
make format-check       # Black formatting check
make security           # Audit runtime dependencies
make web-check          # Next.js typecheck, unit tests, and build (if web/ was touched)
npm --prefix web run test:e2e  # Playwright E2E tests (when UI flows change)

```

*Note: Direct script execution requires* `PYTHONPATH=src`*. Never require live Telegram, Mistral, or Google API access in ordinary* `tests/`*.*

## 4. Coding Style, Performance & Domain Invariants

- **Python Style:** Follow PEP 8 (4-space indentation), `snake_case` for functions/variables, `UPPER_SNAKE_CASE` for constants. Add type hints to public helpers and concise docstrings where logic is non-obvious. Keep imports grouped per Ruff/Black rules.
- **Async & Concurrency:** Keep network workflows asynchronous (`asyncio`), move blocking SDK calls into `[asyncio.to](http://asyncio.to)_thread`, and guard against race conditions and stale requests (cancel or ignore outdated tasks when context changes).
- **Database & SQLite Performance:**
  - Inspect query execution plans (`EXPLAIN QUERY PLAN` / `EXPLAIN ANALYZE`) for feed and matching queries.
  - Eliminate N+1 queries and ensure composite indexes cover active filter and sort columns.
- **Domain Invariants:**
  - Missing source text must be displayed as unavailable — never fabricate or hallucinate vacancy descriptions.
  - Unspecified candidate filter values must not exclude a vacancy.
  - Respect `MISTRAL_DAILY_LIMIT` and stop gracefully with partial results on quota exhaustion.

## 5. Frontend & State Switching UX (`web/`)

- **Profile Switching Isolation:** When a user switches the active candidate profile, immediately invalidate or isolate cached feed state by `profile_id`.
- **No Stale Data Leak:** NEVER display vacancies from a previous profile under the newly selected profile. While the new profile's matches are recalculating or loading, return an empty list with an explicit `updating` status and render a visible loading/updating indicator in the UI.

## 6. Testing & Documentation Rules

- **Failure-First Testing (TDD):** Write failing tests reproducing the bug or covering failure paths (race conditions, timeouts, empty/stale states, quota limits) before writing the fix.
- **No Test Tampering:** If an existing test fails after your changes, NEVER silently alter test assertions just to make it pass. Verify whether it is a regression in code or an intentional contract change.
- **Documentation Maintenance:** Update [`README.md`](http://README.md) as part of every substantial change (setup, env vars, Make targets, architecture, or user-visible behavior). Small internal refactors do not require [`README.md`](http://README.md) edits.
- **Git & PR Hygiene:** Use short, imperative commit subjects (e.g., `Add profile_id isolation to candidate feed`). PR descriptions must summarize behavior changes, list executed validation commands, and note any `.env` or operational changes.