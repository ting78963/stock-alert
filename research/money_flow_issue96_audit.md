# Issue 96 safety audit

Audit time 2026-12-16 19:30 Asia/Taipei. Research only.

## Gates

- Account-specific endpoint allowance: PENDING. Public pricing is not account evidence.
- Production peak requests per minute: PENDING. No shared per-account request counter
  was found in the inspected production call sites. Absence of 429 is not a measurement.
- Restart/concurrent probe protection: PASS offline, one local shared SQLite budget
  path and exclusive lease required. Reservations precede I/O, persist across crashes,
  and 429 blocks for at least 60 seconds. The lease does not meter other machines or
  production consumers. Do not create a second budget path to reset a quota.
- Independent minute proof: PENDING for real data. A separate intraday candle request
  can reconcile volume after verifying units, session scope and completion. It cannot
  establish individual trade count or aggressor identity. Missing candle is not zero.
  Coverage needs independently verified count and shares with observed timestamp;
  no proof is manufactured from the trade page. Obtain an authorized independent
  count source or leave completeness UNKNOWN.
- Real 2330/6166 pilot: PENDING. No Fugle requests made.

## Code inspection

A uses separate HTTP helpers and snapshot/ticker/historical paths in
fugle_a_scanner_v2_4.py (http_json, lines near 459, 556, 611, 796, 1020, 1607).
Its historical 429 backoff is local to its process. B uses rest_get and intraday
candles in fugle_b_data_adapter_v1.py, and a separate WebSocket connection.
fugle_adapter.py has independent _get calls for intraday and historical candles.
taiex_fugle_store_v1.py has a separate historical HTTP call.
The production Worker orchestrates these components. These call sites do not
provide a unified durable per-minute account-level counter. Other scripts and
consumers may share the account. No production instrumentation was added.

## External documentation

- https://developer.fugle.tw/pricing
- https://developer.fugle.tw/docs/data/http-api/intraday/trades/
- https://developer.fugle.tw/docs/data/http-api/intraday/candles/
- https://developer.fugle.tw/docs/data/http-api/getting-started/
- https://developer.fugle.tw/docs/key/

The published intraday limits are 60/600/2000 per minute by plan.
They do not identify this account or guarantee endpoint grouping.
Trades documents size, volume, time, serial, bid and ask. Regular and odd-lot
units must be verified separately. Exclude the 14:30 serial 99999999 record
from regular-session volume reconciliation. The API recommends paginating
after close and advancing by 500; our probe tracks actual returned row count,
rejects duplicates/corrections and continues short pages until empty. Live
pagination stability remains unverified.

## Evidence and release procedure

Sign in to the official key-management page and inspect the subscribed plan,
entitlement and endpoint limits. If not shown, ask Fugle support whether
intraday trades shares a limit with other intraday endpoints and request
account-level usage/peak telemetry. Do not share the key. Obtain measured
per-minute request counts across all production callers for a full session,
including retries and other consumers. Confirm conservative spare capacity
and a finite total pilot request budget. If these are unavailable, do not run
the probe.

The private evidence JSON must contain reference, endpoint
(stock/intraday/trades), account_scope (nonsecret identifier), account_rpm,
production_peak_rpm, reserve_rpm, total_research_requests, shares_per_unit,
verified_at and expires_at (timezone-aware ISO timestamps). Reference must
point to reviewed evidence kept outside the repository. The program validates
shape, freshness and arithmetic; it cannot authenticate a human assertion.
Use the same absolute budget-db path across all probes on the same host,
a private absolute checkpoint path, and a verified expected trading date.
One account budget must cover both symbols. A changed evidence fingerprint
requires explicit review. Do not reset the database to bypass a limit.

## Measurements

Offline tests use synthetic data and mocked HTTP. Test runtime and Python
allocation peaks are environment dependent; they are not production RSS or
Fugle telemetry. No real request was issued by the tests.
