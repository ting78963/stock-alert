# DOTA/DOTB — independent offline foundation, 2026-12-21

Scope: foundation only, **not an enabled simulator or a formal performance ledger**.
Keep #102/F15-102-FWD-v1, #110, #117, Surface collector, Render, and Sites unchanged.
No market-data, AI, LINE, or broker calls. Synthetic tests only.

## Latest acceptance — 2026-12-25

The original foundation notes below describe the initial milestone, not the current
implementation status. Subsequent modules add isolated persistent DualAccounts,
session audit, executable-observation gate, cost-aware synthetic fill and atomic
proxy transaction. CI run 51767638602 on commit
e55a066c2d81539d2cacf216c0516ebd158663c3 completed successfully, including
buy/restart/next-day sell, account isolation, idempotency, future evidence rejection
and rollback on failed result insertion. A scanner regression also passed.
Run the current suite with:

```sh
PYTHONPATH=research python -m unittest discover -s research -p 'test_money_flow_dual_*.py' -v
```

This validates synthetic fixtures only. No actual strategy, actual source adapter,
trusted external seal, real executable-price evidence or daily replay orchestration
has been accepted. The cost policy in tests is synthetic, not a Taiwan fee schedule.
Next gate: verify actual source timestamps and executable evidence using existing
read-only records; UNKNOWN when unavailable. Do not infer fills from trades alone.
Keep #102 unchanged and #118 separate. No production deployment.

## Reuse and decisions (initial milestone)

- Reuses canonical JSON and timezone-aware UTC normalization from
  `money_flow_signal_archive_v1`. Do not duplicate the existing PaperLedger,
  DOT candidate pool, or DOT round implementation; their adapters and
  multi-session changes are a subsequent step.
- Seal both accounts' configurations, common controls, seed, engine version and
  supplied engine SHA-256, and prior-known source manifest. Rebuild to verify
  against an independently registered expected digest. A self-reported timestamp
  or locally recomputed digest is **not proof** of an actual pre-open commitment.
  The external trusted commitment registration, complete dependency manifest,
  verification of each source artifact, and the post-close raw input seal remain
  to be implemented.
- Event visibility is ordered by availability, not just market event time.
  A signal requires all three signal/publish/receive timestamps. Equal-to-cutoff
  is excluded. Missing provenance/time is quarantined, conflicting immutable
  IDs fail closed, and full same-day OHLC is excluded from per-decision views.
  Source adapters must prove receipt times and classify data types correctly.
- Per-account copies of policy and visible observations do not share mutable
  objects. This is **data-view isolation**, not independent cash/holdings storage.
  No AI decision, inference, or strategy execution occurs here.
- D0 age helper uses an externally verified complete trading calendar and the
  original signal session. Position carry and immutability of the original anchor
  are still to be integrated with PaperLedger.
- Visibility does not require money-flow features. Actual selection ablation
  (including tracking rejects) is pending and will be separate from full accounts.
  No real strategy parameters were chosen or changed.
- Approved common controls originate from the MVP spec and frozen #102 research;
  no new thresholds, holding durations, or assumed fills are installed.

## Offline checks

Run from repo root:
```sh
PYTHONPATH=research python -m unittest discover -s research -p test_money_flow_dual_replay_v1.py -v
```

16 synthetic unit tests passed against the existing archive helper.

| MVP leak test | Status |
|---|---|
| 1. Append later valid observation, prior view unchanged | PASS (view, not actual strategy decisions) |
| 2. Strict available_at cutoff including timezone normalization | PASS (view) |
| 3. Full D0 daily OHLC excluded | PASS (view); intraday order/fill verification pending |
| 4. Unknown / duplicate handling | PARTIAL; right censor, 15-session purge, split pending |
| 5. Seal mismatch and deterministic view | PARTIAL; trusted preopen receipt, dependency/actual raw input seal, deterministic strategy execution pending |
| 6. All hypotheses and multiplicity | NOT IMPLEMENTED |
| 7. Limit-up no-fill and executable pricing | NOT IMPLEMENTED; integrate existing ledger safely |

Additional tests cover account policy isolation, signal timestamp provenance,
late knowledge, manifest cutoff, no mandatory flow data, and original D0 age.
No end-to-end acceptance or performance claim. Missing session/account records,
append-only results, split/cluster statistics, double benchmarks, risk/cost rules,
and daily replay orchestration still require integration and acceptance.

## Signal log handoff to Surface Codex (read only)

Use the supplied signal-log-pairing-spec.pdf with original 64-row signal-log.csv
and the actual Surface research.sqlite opened via SQLite URI mode=ro and
PRAGMA query_only=ON. Keep the original CSV unchanged. Exact matching requires
symbol, time, type and available original contextual identity/price agreement.
Within two minutes, a unique candidate is not by itself proof of identity:
require corroborating original context, otherwise retain UNKNOWN or mark as
provisional (excluded from formal performance). Never substitute signal time
for received_at; preserve event_id, digest, all three times, match method and
note, and ensure chronology is valid. Generate separate signal-log-paired.csv
and match counts/conflicts report. No API, DB writes or changes to #102.
