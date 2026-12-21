# Surface official quote — final 1/3/30 plan, supersedes quote_followup and quote_efficient

Official-only inner/outer quote from Fugle every 180 seconds per tracked stock as capacity permits; no derived side estimate or fallback. Keep the size-trade target of one minute, shared adaptive 30–60 RPM, hard 180 RPM, reserve 420 RPM, daily ceiling 16,200. 25 stocks at one trade page/minute plus one quote/3 minutes: ~33.3 RPM excluding pagination, retries and final quote. Formal system always takes priority; cadence not guaranteed. After 13:30 stop trade/ticker; official final quotes only until 13:38 or confirmed close, shared quota and health gate still apply. Site saved version 28 redeployed, private access unchanged, polls cloud every 30 seconds 09:00–13:40 Taipei.

40/40 offline checks, including 179/180 second boundary, close retry, quote-only, and no fabricated quote from saved trades. Hash guards support exact original PR117 / prior quote_followup / quote_efficient baselines. No live provider calls. Real trading session coverage and account-wide quota still require validation.

## Local Surface Codex handoff

Download the two final files in this directory, not the older quote_followup/quote_efficient installers. Use the existing Windows user and local write-enabled Codex. Confirm collector is not running; temporarily stop only the current Chart publisher; leave Relay and formal worker alone. Back up existing policy and task definitions before starting. Do not reset quota/stop ledgers or overwrite mixed sources. The installer backs up source and all three SQLite databases.

```powershell
$py = "$HOME\money-flow-research\.venv\Scripts\python.exe"
$src = "$HOME\money-flow-surface-pilot\research"
$root = "$env:LOCALAPPDATA\MoneyFlowResearch"
& $py .\install_surface_quote_official_180.py check --source $src
& $py .\install_surface_quote_official_180.py test --source $src
& $py .\install_surface_quote_official_180.py apply --source $src --data-root $root --confirm-stopped
& $py .\install_surface_quote_official_180.py check --source $src
& $py "$src\money_flow_daily_pilot_v2.py" check --day 2026-12-22
```

If quote policy was already upgraded, do not change it again; if not, upgrade with existing explicit command `upgrade-quote --day 2026-12-22` only if the day has not started, and recheck. Restart original Chart publisher, verify Running and 12/12 existing cloud projections, collector Ready 12/22 08:40, Relay Running. Verify `NORMAL_INTERVAL_SECONDS=180` and no `side_estimate` emission. No new Fugle/AI/LINE requests; do not merge #117 or change #110/#116 or production Render. If any check fails, restore the backed-up exact prior version and report. 
