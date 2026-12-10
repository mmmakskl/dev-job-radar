# Telegram processing cursor: feasibility and implementation plan

Status: blocked, design for review; no cursor migration or change to live
recovery is implemented. The current timestamp guard and its operational
limitations remain in force. Restart automatically requests a guarded replay,
but the strict expected-failure test in `tests/test_live_recovery.py` records
the unresolved unbounded replay window.

## Evidence and boundary

Telegram assigns `pts` to message-box updates and prescribes gap handling using
`updates.getChannelDifference` for channels and `updates.getDifference` for
the common message box. `getChannelDifference` accepts an explicit prior `pts`,
returns an intermediate `pts` until `final`, and can return
`channelDifferenceTooLong`; `force` skips some updates and cannot be used for a
completeness claim. A result that is too long or inaccessible is not a
successful reconciliation. Message IDs do not replace update sequences;
`getHistory` cannot establish that channel update gaps were filled. Telegram
also notes limits on channel difference polling and says clients should not
re-invoke a final difference unless the channel is open. Sources: [Telegram update
handling](https://core.telegram.org/api/updates),
[updates.getChannelDifference](https://core.telegram.org/method/updates.getChannelDifference),
[ChannelDifference variants](https://core.telegram.org/type/updates.channeldifference).

The installed Telethon update loop applies its `MessageBox` state before it
schedules event callbacks; callbacks are concurrent by default and handler
exceptions are logged. Its session flush saves update state independently of
the application's queue and registry. The public callback path offers no
application acknowledgment that prevents that state from advancing. A
separate application-owned `pts` and explicit difference calls are a possible
approach, but independent calls, their interaction with Telethon's own gap
handling, server polling limits and the actual source types have not been
validated in this project; mocked responses alone cannot establish those
Telegram service guarantees. No session files or live services were inspected.

A second independent problem is the processing contract: when a competing
`JsonlDedupeState.claim` is held, `process_message(require_complete=True)` waits
up to 30 minutes for the other owner and reacquires the claim before checking durable
deduplication. It raises `ProcessingIncomplete` if the claim remains held,
because that owner can fail or be cancelled. A cursor must never treat that
result as durable completion. Expired claims use the existing two-hour TTL;
without owner liveness proof they cannot safely be cleared sooner.
Channel sends may already have happened when their response is lost: `sending`
or other uncertain state must remain held for explicit reconciliation.

## Candidate protocol, contingent on validation

1. Classify each configured source by stable Telegram peer identity and message
   box; channel `pts` and common `pts`/`seq` are different sequences. Unsupported,
   renamed or changed sources and unresolved peer identities stop advancement.
   Stable identifiers and sensitive operational metadata remain private.
2. Introduce a separate versioned, reversible application-owned SQLite cursor
   store with a single writer lease and durable per-source accepted `pts`,
   batch identifier, generation, hold reason, and processing receipts. Never save
   message bodies or copy credentials into this store. Keep the old guard and
   original stores untouched for rollback.
3. Starting from an already verified cursor, fetch an unfiltered, non-forced
   difference in bounded pages; retain the old durable `pts` until every relevant
   update in the page has an unambiguous, durable processing outcome. Obtain a
   durable result for duplicates by waiting for the competing owner and checking
   the actual committed result, or stop with an explicit incomplete state.
   Process side effects with existing registry idempotency and delivery
   reservations; unknown or ambiguous sends keep the hold. Commit a page's
   cursor advance with receipts atomically, then request the next page. A crash
   before commit repeats the page; it must not repeat an uncertain send.
4. Treat `TooLong`, inaccessible sources, gaps without verifiable continuity,
   partial pages, invalid or regressing sequence, cancellation, expired claims,
   source changes, unsupported updates, storage failures and unknown delivery
   outcomes as incomplete. Preserve the old cursor and delivery hold; never
   translate these cases into an empty result or auto-clear an operator hold.
5. Define a safe live handoff and polling strategy with Telegram's documented
   restrictions. Raw event callbacks may provide a wakeup, but must not be the
   sole record of progress. Prove that no update is acknowledged only by
   Telethon's separate session state and that pages are not advanced past an
   outstanding live or historical operation. This is an open integration issue.
6. Bootstrap and migration require special handling: an existing time-only
   guard has no verified historical `pts`, and the current Telethon session may
   already be ahead of unprocessed updates. Establishing today's `pts` cannot
   prove the older interval complete. Keep the guard and delivery hold, scan a
   reviewed window, and require an explicit operator reconciliation of the
   unprovable gap before accepting a baseline; no automatic assertion that
   unavailable or deleted messages were recovered is permitted.
7. Roll back by stopping all writers and delivery, restoring the prior image and
   preserving both cursor database and old guard. Do not advance, delete or
   downgrade the cursor in place; re-enter guarded reconciliation because the
   old collector cannot interpret the new cursor. All schema changes require a
   tested reversible migration and a backup before operational use.

## Required offline verification before implementation can ship

Model channel and common update sequences, same-second messages, reordered or
repeated updates, empty and multi-page differences, gaps and non-final pages.
Inject `TooLong`, forbidden/inaccessible channels, network loss, expiration and
source identity changes and assert cursor/hold never advance. Inject process
termination before and after processing, external send, receipt commit and
cursor commit; verify replay, no duplicate send, and explicit unknown outcomes.
Exercise simultaneous claims where the first owner fails, restart after partial
migration, rollback, corrupted state, full storage, event-loop responsiveness,
and multiple normal cycles with bounded work. Use actual SQLite with isolated
fixtures and mock only Telegram and external sends. Validate baseline migration
and source-specific API behavior separately against documented guarantees;
passing mocks cannot prove unverified production behavior or missing history.
