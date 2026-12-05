# SnowyOwl latest chip snapshot sync — isolated prototype

Date: 2026-12-05 (Asia/Taipei)

## Decision

**Prototype contract: PASS. Production data sync: BLOCKED.** This branch contains
only an isolated serializer/validator/SQLite adapter and synthetic tests. It
does not call SnowyOwl, the network, Render, LINE, or any production database.

## What is implemented

`research/snowyowl_chip_sync_v1.py` accepts a normalized, single-trading-day
payload, projects date-by-symbol matrices onto a caller-supplied recognized
symbol universe, checks exact symbol identity and expected trade date, and
atomically upserts the latest values into an already-existing SQLite file.
The table has exactly `stock_id` (unique primary key), `trade_date`, and the
three concentration columns. Missing values become SQL `NULL`; finite zero is
preserved as zero. Older payloads, mixed dates, duplicate or unexpected
symbols, incomplete symbol sets, non-finite values, and schema mismatch fail
closed. DDL and all rows share one `BEGIN IMMEDIATE` transaction, so injected
write failure rolls back the batch. The module creates no database file and
has no third-party dependency.

This is a storage/transport contract prototype, not an HTTP or GitHub-artifact
transport implementation. The JSON encode/decode test uses synthetic bytes in
process; it is not evidence of a network transfer.

## Source and coverage audit

- The current `stock-alert` main observed through GitHub is
  `9a8f6720ac2baa7e64cf91929da2b3a7fb934b45`.
- Render lists `stock-alert-trend-worker` as a Background Worker, start command
  `python production_worker_v1.py`, with a 1 GB disk mounted at `/var/data`.
- The Worker handoff listener in `production_worker_v2_shared_ws.py` binds to
  `127.0.0.1:8765`; it is not an external receiver.
- The 1447 target is reflected by the existing F10 expansion integration
  research (`TARGET=1447`), but the live F10 `member` set is on the Worker disk
  and was not readable through connected tools in this run. Therefore exact
  1447-symbol coverage is **UNKNOWN**.
- The earlier SnowyOwl probe reported 2370 columns with valid latest-date data.
  That aggregate count cannot prove the intersection with the current 1447
  F10 members. No real matrix was downloaded in this run.
- The Worker uses the persistent `shared_history_stage_v1.sqlite3` for existing
  history maintenance and the separate `f10_baseline_v1.sqlite3` for F10. The
  candidate function accepts an existing DB path rather than selecting or
  modifying either production file. The intended chip table target still
  needs an explicit read-only schema/path confirmation; preferred candidate is
  the existing shared history SQLite, not a new database.

## Transfer feasibility and blockers

Render documents that Background Workers do not receive inbound traffic, and
that an attached persistent disk is accessible only to its single service
instance. The existing loopback `/discovery` listener cannot receive GitHub
Actions traffic. GitHub Actions therefore cannot directly write the Worker
SQLite file. The existing Render Web service has no evidence of sharing the
Worker disk, so it cannot be treated as a disk bridge.

Smallest plausible future path, pending security and data-use approval:

1. Keep SnowyOwl and its login secrets in the existing private GitHub Actions
   repo. Export only the latest-day rows for the 1447 IDs, not the 500-day
   matrices, as a short-retention private Actions artifact.
2. Add one bounded pull step to the existing Worker daily maintenance loop
   (no new process/thread): read the artifact using a narrowly scoped
   Actions-read credential, validate it against the current F10 member set
   and expected TWSE trading date, and call this adapter against the already
   chosen SQLite file.
3. Keep the workflow manual-only until SnowyOwl's actual publish time is
   confirmed; then set an after-close schedule plus bounded retry. A stale
   date never gets written.

This path requires an additional Worker code change and a narrowly scoped
credential. Neither is present in this branch. It also temporarily stores
latest values in the private GitHub artifact, so it cannot be enabled until
the provider's storage/use terms are confirmed. No public endpoint, Render
service, paid plan, extra market-data API, or new always-on process is needed
in that design.

## Provider terms and schedule

Official SnowyOwl docs describe MSMP as a date-by-symbol matrix and say its
data runs through the previous trading day. They mark MSMP as not requiring
separate data authorization within the product, but the reviewed docs do not
state whether automated extraction, private retention, or artifact transport
is permitted. This is **not confirmed**. No data persistence or real-data
export was performed.

The docs establish the previous-trading-day convention but not a daily
publication time. The 2026-12-04 probe proves availability during that run,
not a stable release time. No automated schedule should be activated yet.

## Resources and tests

- Tests: **10 PASS, 0 FAIL, 0 ERROR** (`python -m unittest
  tests.test_snowyowl_chip_sync_v1`). They use two synthetic symbols and a
  temporary SQLite file, not production data.
- Measured test wall time: 0.580 s (PowerShell process timing); test runner
  reported 0.126 s.
- Sampled peak working set: 18,010,112 bytes (about 17.18 MiB); 10 ms polling,
  local Windows process, not the GitHub Actions or Render runtime.
- SQLite footprint: temporary test DB only; no production disk usage or
  transfer payload size was measured.
- Earlier real probe measurements remain historical evidence only: about 68 s
  workflow time, 411 MiB peak RSS, and 2370 latest-date valid columns. This
  task did not rerun it.
- GitHub-hosted standard Linux minutes on private repositories draw from a
  plan-dependent included monthly quota; current account plan/remaining
  balance was not available. At a 68 s elapsed run, 30 daily runs are about
  34 wall-clock minutes; actual billable minutes depend on rounding and the
  account's remaining quota.

## Current status

| Item | Status |
|---|---|
| Schema/transaction/NULL/stale-date behavior | PASS (synthetic) |
| JSON transfer contract | PASS (in-process synthetic serialization only) |
| Real SnowyOwl run this task | NOT RUN |
| Coverage of exact live F10 1447 symbols | UNKNOWN |
| Provider private storage/automation rights | BLOCKED / not documented in reviewed pages |
| GitHub Actions publish time | UNKNOWN |
| Actions-to-Worker transfer | BLOCKED pending approved transport and Worker pull hook |
| Production SQLite update/deployment | NOT performed |

## Sources

- [SnowyOwl MSMP docs](https://snowyowlstrategy.github.io/msmp/)
- [SnowyOwl data overview](https://snowyowlstrategy.github.io/data/)
- [SnowyOwl login docs](https://snowyowlstrategy.github.io/login/)
- [Render Background Workers](https://render.com/docs/background-workers)
- [Render persistent disks](https://render.com/docs/disks)
- [GitHub Actions billing and usage](https://docs.github.com/en/actions/concepts/billing-and-usage)

