# Follow-up to installed PR #117: official cumulative intraday bid/ask quote
Offline-only candidate; install on Surface, not production. Do not reinstall the original 10-file overlay over this follow-up. Official endpoint/schema: https://developer.fugle.tw/docs/data/http-api/intraday/quote/
 
- Each regular-session quote returns Fugle cumulative tradeVolumeAtBid, tradeVolumeAtAsk and tradeVolume since open, including the period before recognition. The ratio is of classified bid+ask only, with unclassified volume explicitly distinguished; no unit inference. No quote data is invented, no historical 12/21 backfill. Raw JSON + timing persisted in stage ledger, separate from actual observed trade data and completeness. Quote-only cloud projection and revision/ACK supported; previous chart logic retained.
- Only real P1/A/B/C received symbols, pure VCP excluded. Alternate fair quote/trade rounds, at most one normal quote per stock per 60 seconds (not guaranteed every 60 seconds under load). Quotes use the existing durable budget and same credential, 30/60 RPM actual spacing, 180 ceiling, 420 reserved, 16,200 daily attempt cap. Failed requests remain charged; auth and 429 stop as before. Provider quote field failures leave data unavailable and don't falsely mark trades complete.
- Explicit opt-in day-scoped policy upgrade **before 08:30 and before any same-day ledger exists**, preserves the 13:30 hard stop for trades/ticker, permits only final official quote requests through 13:38 (last loop begins before 13:37:40), until isClose=true per stock. Delayed/missing final quote is not called confirmed. No new endpoint called during install or check.
- Site already published with 09:00–13:40 scheduled polling and compatible raw_quotes display. Authentication and audience unchanged. No new Fugle request by browser. Static annual scheduled calendar maintained through 2027; exceptional weather closure not automatically known.
 
## Surface local Codex instructions
Retrieve only install_surface_quote.py and surface-quote-overlay.json from this exact follow-up directory of draft PR #117. First verify the current PR117 files match expected base hashes. Stop the existing single Chart process (not Relay) temporarily and verify no collector is running. No tasks or DPAPI credentials need to change. Use same Windows account.
 
```powershell
$py = "$HOME\money-flow-research\.venv\Scripts\python.exe"
$src = "$HOME\money-flow-surface-pilot\research"
$root = "$env:LOCALAPPDATA\MoneyFlowResearch"
& $py .\install_surface_quote.py check --source $src
& $py .\install_surface_quote.py test --source $src
& $py .\install_surface_quote.py apply --source $src --data-root $root --confirm-stopped
& $py "$src\money_flow_daily_pilot_v2.py" upgrade-quote --day 2026-12-22
& $py "$src\money_flow_daily_pilot_v2.py" check --day 2026-12-22
```
 
If upgrade rejects existing ledger or different file hashes, stop and report exact reason; no reset/rewrite. Restart existing single Chart task only; verify actual executable points to updated publisher and is Running, collector Ready for 08:40, Relay remaining Running. Do not start collector early; do not modify #110/#116 or formal code. For subsequent already approved but unstarted days, use upgrade-quote also; future new authorizations use --quote with verified calendar. Preserve original policy backup in day root. Real quote and 13:30 final close, P1/A/B/C coverage, shared RPM and Sites login/render require natural 12/22 verification. 
