# Surface MUSE v2 long policy

Operator-approved Surface research policy. This overlay targets the existing #117 Surface installation. It does not change production recognition, Relay, chart publication, or the database schema used by the website.

## Policy

Taipei trading days use 300 RPM from 08:30 to 09:00 and 400 RPM from 09:00 to 13:30. Other times and closed days use 450 RPM. These are ceilings. The existing research budget database records every reservation in a rolling 60-second window, including failed attempts and pagination. The local ledger is not a shared production counter.

Research 429 halves the effective ceiling, honors Retry-After and persists backoff. Three research 429s in a day or a confirmed intraday production 429 trigger notification and a ceiling of at most 100 RPM. Further 429s may reduce the rate further. Reduced limits persist across restarts and session changes. The explicit review method requires ten consecutive trading days of local zero-429 records, referenced production zero-429 evidence, actual saturation evidence and official confirmation before a single-tier increase. No automatic increase occurs.

The existing 60-second trade, 180-second quote and 30-second website publication cycles remain in place. Collection has priority over backfill. Intraday pages are only accepted for the current date. Unfinished prior-day jobs are marked unavailable after the date changes. Observed and market timestamps remain distinct. No missing quotes are synthesized.

## Installation and rollback

Back up the existing Surface research code, Windows task XML, research.sqlite and chart-publication.sqlite using SQLite's online backup API. Stop only the existing Surface controlled-pilot task after confirming it is idle. Copy the Python overlay files into its existing research directory. Initialize the local long-policy/policy.json with the exact POLICY object, and retain the existing current-user DPAPI profiles. Run the offline tests before starting the task. Point the existing research task to pythonw.exe -B money_flow_long_policy_v1.py, with the research directory as its working directory. Use daily 08:40 and current-user logon triggers, start-when-available, restart-on-failure and no execution time limit.

The Surface installation backup is in the local MoneyFlowResearch/backups directory. To roll back, stop only the research task, restore the backed-up code and task XML, and restore database snapshots only if required after reviewing subsequent observations. Do not restore an older budget ledger to bypass a limit.

## Acceptance on 2026-12-22

Eight offline tests pass, including isolated stage startup and the Relay guard. The installed task is running in idle state. DPAPI, Relay, web status and the existing Worker monitoring checks passed. The new budget has used zero requests. The 41 already recovered stocks were not fetched again. Previous local records show 131 attempts on 12/21 and 661 on 12/22, including one response not stored by the earlier adapter. The 12/22 source audit reconciled 160,951 unique trades across 41 stocks with no volume discontinuities or local/source differences. The existing publisher acknowledged all 41 current revisions. Historical official quote gaps remain unknown.

For 12/17 the Worker terminal summary reports 6,461 attempts and zero recorder loss; Web has 167 unique attempt events. The full Worker event stream was not reconstructed, so an account-wide peak is unproven. Production is monitored through the existing health/log evidence; without a shared counter the combined account-wide rate cannot be guaranteed. Live trading-session behavior of the new policy remains to be observed.
