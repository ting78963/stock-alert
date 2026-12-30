# Surface health-stop recovery

The long-policy file is based on the installed Surface copy. Install only
after market close and verified completion of the day's market maintenance and
F15 report. Do not push to main or restart the production Worker.

The two runtime files are `money_flow_long_policy_v1.py` and
`money_flow_health_stop_recovery_v1.py`. The original installed
`money_flow_long_policy_v1.py` SHA-256 at preparation was
`1c291d189595555b15b627461fa7c60f949684a049fba01d816ead2da7c6bcb8`.
Check the installed file against this hash before installation. Stop for review
if it differs. Back it up before copying either file.

The existing 08:40 scheduled task remains the sole launcher, with
`MultipleInstances=IgnoreNew`; the existing budget lease also excludes
concurrent collectors. Restart only this research task after the collector
reports idle and post-close maintenance and F15 completion are proven.
Leave Relay, chart publisher, production Worker and their tasks unchanged.

Only `worker_health_unsafe` with a recognized health reason may recover.
Legacy generic locks require a matching contemporaneous hard health audit.
Three fresh checks 30 seconds apart are required; any failure resets the
streak. Other locks, manual stops, credentials, request budgets and backoff
remain intact. An unchanged old lock is archived and recovery events are
appended to `long-policy/health-stop-recovery.jsonl`.

The existing collector performs recovery/backfill with its existing budget.
This change adds no market-data requests. Missing data remains unverified.
Run the bundled offline tests before deployment. Verify task heartbeat and
cloud ACKs after deployment, and verify the next trading day's 08:40 start.
