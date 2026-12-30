# Surface 12/21 collection recovery candidate — install locally only

Evidence: https://github.com/ting78963/stock-alert/issues/96#issuecomment-7903842664

**Draft / not deployed.** Overlay targets the actual 12/21 Surface pilot runtime, not production stock-alert. The original Surface source was retrieved read-only. Main, #110, #116, Render, Sites, existing schedules, and data were not changed.

## What's changed
- 12/21: 131/131 research requests successful, rolling peak 30 RPM, stopped by cloud_readback; 25 eligible/11 observed. Production-wide peak remains UNKNOWN, shared 600 is an assumption. No real calls made in candidate tests.
- Stage never calls synchronous cloud readback during pilot-to-live gate or normal collection; independent chart publisher uses SQLite revision discovery, persistent per-symbol ACK/retry (15–300 seconds), single-writer lease, exact series hash/readback, protects against overwriting newer cloud snapshots. No process-global pause from chart failure. Relay status degradation logs and continues already-known jobs when independent production health still verified. Actual provider/auth/429/health/disk/integrity/manual stop remains guarded.
- Hard research ceiling 180 RPM, protected 420 RPM reserve under working 600 RPM assumption. Daily starts 30 RPM, up to 60 when >=20 eligible equities and healthy; ticker/trade attempts all reserved. The one-day 12/21 proof/ledger is not reset. For later authorized days, prior 30/30 controlled trial is reused rather than repeated.
- Fresh date-scoped policy/ledger and immutable historical evidence. Capture existing returned ticker/trade fields in private stage DB; no added Fugle endpoints. P1/A/B/C including source B context classes; pure VCP excluded. Count signal and receipt coverage separately, preserve actual observation times, never fabricate independent completeness. Provisional group status distinguishes missing vs no observed category trades vs observed directional values. Website existing null behavior is not changed; added projection metadata is available for a future UI freshness label. Website polling still every 30s, no direct Fugle. No additional deployment of Sites requested from this patch.
- State is explicit per approved date. No auto-authorization of future/unverified holidays. Reuse existing 12/21 collector and Render monitor DPAPI, never print/copy keys to GitHub.

## Surface operator steps (PowerShell, existing user, writable local Codex)
Download the two files `install_surface_recovery.py` and `surface-recovery-overlay.json` from this exact draft branch into a private directory, then run the following from that directory. No download URLs or credentials are embedded in the package. Before applying, verify actual collector and old Chart process are stopped; **do not stop Relay**. If the candidate differs from current runtime, installer aborts and operator reviews the diff; never force overwrite.

```powershell
$py = "$HOME\money-flow-research\.venv\Scripts\python.exe"
$src = "$HOME\money-flow-surface-pilot\research"
$root = "$env:LOCALAPPDATA\MoneyFlowResearch"
& $py .\install_surface_recovery.py check --source $src
& $py .\install_surface_recovery.py test --source $src
# Only after identifying and stopping collector & old Chart publisher, not Relay:
& $py .\install_surface_recovery.py apply --source $src --data-root $root --confirm-stopped
```

Installer runs the isolated tests again, verifies normalized SHA-256 of all ten files, backs up originals and three SQLite databases with integrity checks, installs atomically per file, and verifies result. If already installed, check reports candidate. Restore originals from printed backup/code and remove only the two newly installed files if intentionally rolling back; preserve data/ledgers. Do not overwrite today's 12/21 policy or stop/ledger.

**Schedule:** inspect existing Task Scheduler actions, export their XML before changing. Current pilot task calling money_flow_pilot_v1.py run dispatches the new daily entrypoint after 12/21, preserving original command, identity, 08:40 wakeup/Ready. If a different entry is used, explicitly point it to money_flow_daily_pilot_v2.py run. Confirm the one existing Chart task invokes the *installed candidate* research/money_flow_chart_cloud_v1.py --root "`$root`" --loop under the original user/Python path; change only the script path if it points to money-flow-chart, do not start a second publisher. Keep Relay untouched. Existing scheduled process must be truly stopped before restarting the single Chart task; publisher uses only Supabase private read+write, not Fugle. Verify authentic readback, last known timestamp and login website rendering separately.

**Authorize tomorrow:** using existing verified TWSE official calendar, confirm 2026-12-22 is an open day and retain reference. With verified reference (not placeholder), explicit operator authorization, no API call:

```powershell
& $py "$src\money_flow_daily_pilot_v2.py" authorize --day 2026-12-22 --calendar-reference "ACTUAL VERIFIED OFFICIAL CALENDAR REFERENCE"
& $py "$src\money_flow_daily_pilot_v2.py" check --day 2026-12-22
```

Additional confirmed trading days can be listed by repeating --day. Do not invent calendar evidence or reset same-day budget/stop; day-scoped policy expires 13:30. No requests outside 09:00–13:30. Check existing scheduled task is Ready once installed. Actual 12/22 acceptance: all real P1/A/B/C receipts create jobs; log requests/reservations/429 and observed coverage; channel outage does not stop local collection; correct cloud readback/recovery; compare recognition discovery vs relay delay; no real request before open. Production-side observer was unavailable on 12/21; restoring passive evidence is separate and must not interrupt formal maintenance. Do not claim account-wide quota compliance without evidence.

## Offline verification
30 tests passed (15 current legacy surface tests with four stale test expectations/fixtures corrected to actual pre-existing contract, 15 new scenarios). Tested original baseline first, observed 3 failures + 1 fixture error. Added no-receipt/late/actual delivery delay distinction, 25 equities incl. P1 and pure VCP exclusion, cloud outage/local cursor persistence, retry across restart, readback hash, older revision, fairness, 60RPM cap/429 cooldown, date rollover/holiday/expiry/absence, single publisher lease. Isolated installer check/test/apply verified three synthetic DB backups and new file hash readback. No Windows/DPAPI, actual scheduled tasks, real cloud, website rendering, or real market session acceptance yet. No repeat of prior 124 test suite.
