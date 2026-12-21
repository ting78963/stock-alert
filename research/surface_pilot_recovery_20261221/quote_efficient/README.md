# PR #117 — quota-efficient official quote + observed trade estimate
**Supersedes quote_followup.** Safe to install directly over verified #117 OR the earlier five-file quote_followup; hash guard rejects mixed/locally changed state. No production changes. No provider network call during install/test.
 
## Behavior
- The live formal A scanner uses market snapshots (no official cumulative bid/ask volume, see Fugle docs); B uses candle WS and REST minute candles (no side cumulative fields). Read-only source+Render deployment verified (536b3e796). Existing research pages contain price, bid/ask prices and size. The 16-bin minute snapshots already contain share counts by estimated direction. Reuse those snapshots; no new trade request, no new collector.
- Use latest observed minute revisions as-of cutoff, all group sizes, count missing/ambiguous direction separately. Do not present as full-session official totals. Data may include opening auction differently from Fugle's method. Ratios use only classified counts and retain unknown/unclassified volume. Actual last trade and observation times displayed; never label missing as zero. Quote and estimate are separate payloads, never spliced. The website prefers the fresher actual market time and always prefers a confirmed closing quote. If both match the same timestamp, show ratio difference without claiming completeness. No historical 12/21 rewrite for estimate.
- Normal official quote requests: at most once every 300 seconds per eligible stock, first at recognition as capacity allows. Existing shared durable quota: target 30–60 RPM total, hard 180, reserve 420, 16,200 daily cap. For 25 tracked symbols, scheduled quote cadence averages ~5 RPM vs ~25 RPM at once per minute (80% fewer in steady state); final/retry and actual coverage vary. Same health checks, 429/auth stop, persistent raw response, isolated publisher. No trade/ticker after 13:30; only final official quote through 13:38 for eligible symbols, until isClose. Private Site V29 reads compatible projections every 30s during 09:00–13:40; doesn't call Fugle. No new real API calls during delivery.
 
## Install on Surface (existing Windows user)
Download both files in this directory. Use the existing local writable Codex, not a remote read-only session. Stop **only** the single Chart publisher temporarily, confirm collector not running, leave Relay untouched. Do not force overwrite changed files or reset any daily quota/stop ledger. 

```powershell
$py = "$HOME\money-flow-research\.venv\Scripts\python.exe"
$src = "$HOME\money-flow-surface-pilot\research"
$root = "$env:LOCALAPPDATA\MoneyFlowResearch"
& $py .\install_surface_quote_efficient.py check --source $src
& $py .\install_surface_quote_efficient.py test --source $src
& $py .\install_surface_quote_efficient.py apply --source $src --data-root $root --confirm-stopped
& $py "$src\money_flow_daily_pilot_v2.py" upgrade-quote --day 2026-12-22
& $py "$src\money_flow_daily_pilot_v2.py" check --day 2026-12-22
```
 
The policy upgrade is idempotent if the previous quote policy has already been upgraded. If not, upgrade only before any ledger has been created; if it rejects, report and do not reset. Restart exactly the existing Chart publisher via its original task/entry, verify Running, 08:40 collector Ready, Relay Running, policy expiration 13:38 (quote-only after 13:30), DPAPI checks pass. No task redesign or credentials changes. Real-session data, actual 5-minute cadence, receipt coverage, quote final flags, account-wide limit evidence, and authenticated rendering still require natural next-open verification. No additional live provider tests.
 
42 offline unit tests (30 original + 8 quote v3 + 4 v4), 14 Site helper assertions, inline syntax checked.
