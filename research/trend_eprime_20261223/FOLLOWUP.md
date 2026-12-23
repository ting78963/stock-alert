# E′ follow-up: saved-source evidence audit (2026-12-23, Asia/Taipei)

## Scope

Executed read-only on Surface TABLET-DQ33E168. The original E′ v1.0 files are archived byte-for-byte; its 11 tests were re-run and passed. The original validation report is included; links referring to per-stock raw results resolve only in the original local Surface workspace. No raw market-feed payloads, FLEX cards, accounts, or SQLite databases are published. The original seven-stock reconstructed replay was previously performed on Surface; not re-executed in this follow-up.

New tool: `audit_prefix_evidence.py --day 2026-12-23`. It reads existing raw_responses, lots and observations in SQLite read-only mode. It checks raw-trade serial identity, original receipt time, market time, price and shares; rejects cumulative-volume discontinuity, conflicting duplicates, and revised observations for this check. It then compares the independent saved quote's cumulative transaction count, trade volume, trade value, last trade serial and time to the local chronological trade prefix that had been received no later than the quote receipt. This is a corroboration audit, NOT a minute_proofs writer or an E′ signal generator. No new market-data call is necessary.

## Verified results

| Symbol | Raw/local identical trades | Saved quotes | Prefix matches as of receipt | Earliest matching snapshot (Taipei) |
|---|---:|---:|---:|---|
| 2006 | 1084 | 72 | 22 | 10:10:43 |
| 5203 | 2001 | 43 | 16 | 11:45:55 |
| 5388 | 24779 | 72 | 13 | 10:55:01 |
| 6112 | 4398 | 80 | 17 | 10:02:05 |
| 6148 | 7111 | 56 | 10 | 11:18:45 |
| 6183 | 2404 | 71 | 22 | 10:38:56 |
| 6588 | 3658 | 72 | 26 | 10:32:56 |

- 45,435 distinct raw trades = 45,435 local trades, no duplicate conflicts or raw/local mismatches; cumulative-volume chains validated for all seven symbols.
- 466 saved official quote snapshots; 459 matched the final saved raw prefix on cumulative count/volume/value and last trade time; only 126 also had the necessary raw trades available by the quote receipt time.
- For each symbol, 52/53 grid points (09:05 through 13:25) were corroborated by a later matched prefix whose last trade time was at or beyond the grid point. **0/371 were corroborated by their exact grid endpoint.** This is a diagnostic of the existing quote schedule and collection delay, not proof of every underlying minute.
- 6112: 4,398 trades, 80 quotes, 17 contemporaneous prefix matches; first at 10:02:05. Median earliest later corroboration delay across the 52 eligible grid points: 685.165 s. The maximum delay includes the pre-discovery backfill; do not treat it as steady-state collection latency. No five-minute exact-end check passed.
- Existing `minute_proofs`: zero records. Independent per-minute completeness is not established; the causal four-class E′ gate remains unpassed. Confirmed prefix accounting does not establish official aggressor direction or eliminate all conceivable source revisions. No qualification of reconstructed early events as live-known signals.

## Next action

Keep D0-only raw collection and 300/400/450 RPM plus 1–3–30 unchanged. Retain raw timestamps, open-price observations, classification version, and source response evidence. Preserve retrospective and as-of samples separately. The existing `load_points` only uses the XQ projection's reconciliation timestamp; it does not consume independently archived minute_proofs. If adequate independent evidence becomes available, implement a minimal research-only adapter and verify availability at each cutoff, including delayed confirmation with its real decision time, before approving live-causal use. Do not create minute_proofs from these aggregate comparisons. Do not modify the original five-concept grammar, collector, production system, F15, or website. No outcome analysis under item 7 until sufficient comparable D0 samples and pre-registration.

## Local source SHA-256

- `README.md`: `c93bc06200c6aa9380d7fcc07300f9b0d5f9784fb093e7c6f6b2d0978f56c479`
- `eprime.py`: `db0c8eddf965cc98dd280884751179b7b19e57a3cb6651fb8daa5c327644dd82`
- `run_replay.py`: `6858d6503cf7c045c3e9c97831a0e5d5c1919e8e0f634305f7ec98034bffbe9d`
- `test_eprime.py`: `af3e6c6e10f88671c38fd2f8ed9fe8fe758164c0e1e1dab436d65aa4e0550158`
- `audit_assets.py`: `c700e0a566d9ccd64fdd91cc08eeccd1fbbce38ab6f3c8612e64d809ad44e7f0`
- `驗收報告.md`: `85badc275db0d4e1d4f9f6b2a7ce5140ee4d7e20ff7e1933fc6a03c15d749bb3`
