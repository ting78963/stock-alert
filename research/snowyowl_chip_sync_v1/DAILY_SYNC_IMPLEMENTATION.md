# SnowyOwl daily sync — isolated implementation

Date: 2026-12-06 (Asia/Taipei)

## Scope and status

This is an isolated implementation based on `research/snowyowl-chip-sync-v1` at `0e203ec435bfc243de00668abd4b56f6ea37a403`. It does not change `main`, deploy Render, run the SnowyOwl provider, call GitHub/LINE from this checkout, or touch production data. The Worker hook is opt-in (`SNOWYOWL_CHIP_SYNC_ENABLED=1`); unset/`0` leaves it inactive.

The previous feasibility results remain historical evidence only: F10 1,447 symbols; 1,435 valid values (99.1707%); provider pull 23.003 s; prior Render synthetic transfer/write 1.3037 s and 28.27 MiB peak RSS. They were not rerun here.

## Changes

- `production_worker_v2_shared_ws.py`: adds one guarded helper called by whichever of the two existing post-close maintenance loops is enabled (legacy F10 loop or sequential daily-history loop). This prevents the feature from being skipped when sequential maintenance makes the legacy F10 loop return early. No new thread, scheduler, service, scanner dependency, restart, or SnowyOwl package on Render. The call is outside A/B/F15 signal paths and catches/logs only exception types.
- `research/snowyowl_chip_daily_v1.py`: bounded after-hours coordinator; TPE 21:00 gate, existing trading-calendar callback, at most 3 attempts spaced 5 minutes apart, same-day state/idempotency, read-only current-F10 lookup, fresh-date-only reads, and one separate aggregate maintenance Flex. Report attempt is persisted before LINE HTTP; ambiguous send is not retried.
- `research/snowyowl_chip_daily_producer_v1.py`: Actions-side producer reads the provider's precomputed 1/3/5-day matrices sequentially, validates trade date and symbol identity, emits only the latest snapshot, and writes missing values as JSON null. It never prints credentials or raw concentration values.
- `research/snowyowl_chip_sync_v1.py` and `research/snowyowl_chip_artifact_transport_v1.py`: read the existing F10 `member` list in SQLite read-only mode, download the private Artifact, reject stale/malformed/truncated payloads, project to current F10, and update the existing SQLite file in one transaction. Current F10 members without provider values are stored as NULL; non-F10 rows are removed in the same transaction. Older dates are rejected and rollback preserves prior values.
- `tests/test_snowyowl_chip_daily_v1.py`: isolated tests use temporary SQLite/state, mock provider, HTTP, calendar, and LINE.

No table or state is written to a production database in this work. The table is created only by the sync function when invoked against the existing target DB.

## Actual validation in this round

- `python -m unittest tests.test_snowyowl_chip_daily_v1 -v`: **19 PASS, 0 FAIL, 0 ERROR**, final run 0.459 s.
- `python -m py_compile` for the Worker, producer, coordinator, transport, sync module, and test module: PASS.
- `git diff --check`: PASS.
- The prior 16 synthetic transport tests were not rerun; their 16/16 result is from the earlier feasibility stage, not this round.
- No real SnowyOwl/API/Artifact/LINE/Render request was made in this round.

The 19 tests cover trading-day/holiday and not-due gates, missing F10 DB, fresh/stale/malformed provider dates, NULL versus zero/negative, exact F10 projection, atomic rollback, removal of departed F10 symbols, bounded retries, restart/idempotency, independent LINE failures (including explicit `False`), and static isolation from core Worker paths. They verify both existing maintenance-loop modes invoke the same disabled-by-default hook without linking it to scanner or handoff paths.

## GitHub Actions branch status

The private repository `ting78963/snowyowl-chip-probe-test` has an isolated branch `research/snowyowl-daily-sync-v1` containing:

- producer commit `925c7ace5661e473ee4be7cc06d36c1e92ba84ce`
- workflow commit `15bf1780c8cbf947e64f64e87a45fa63b7f6152c`

The workflow is limited to Ubuntu/Python 3.10, `SnowyOwlStrategy==1.0.4`, `contents: read`, a 20-minute job timeout, and a two-day private Artifact. It has no manual-dispatch trigger and no workflow run was started. GitHub scheduled workflows execute from the repository's default branch; therefore a workflow file present only on this research branch is **not an active daily schedule**. Do not treat the intended 21:00 schedule or its private Artifact as operational until separately reviewed and activated on that private repository's default branch. No merge was performed.

## Remaining before production activation

1. Review and authorize activation of the Actions workflow on the private repository's default branch; verify its existing secrets without exposing values, then perform one controlled real provider run.
2. Add the narrowly scoped Actions-read GitHub token and opt-in flag to Render only during a separately authorized deployment. Until then the Worker hook is off.
3. Confirm the Render Worker deployment contains these candidate files and the expected existing F10/shared-history/state paths. No Render deployment or live DB check was done here.
4. Verify the actual LINE destination/token configuration and maintenance Flex in a separately authorized non-production or controlled acceptance; this round only mocks LINE.

The feature remains isolated and is **not production-ready or active**. Existing A/B/VCP/F15 operation does not depend on it.
