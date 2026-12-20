# Private signal relay rollout

The bridge is disabled unless `MONEY_FLOW_PUBLISHER_ENABLED=1`.
No Fugle or LINE calls are made by the relay. Existing B success snapshots
and newly captured VCP/F15 successful HTTP 200 payloads are used; a 409 is
not proof of the original payload. The original send paths retain their
existing behavior. A crash between LINE acceptance and local receipt persistence
can still lose a VCP/EOD receipt; it cannot be reconstructed safely.

## Controlled activation

1. Review and deploy the isolated PR with the flag off. Keep the current
   production commit as the rollback target. Do not change the Worker command.
2. On Render, use the existing persistent production state disk. Configure
   `MONEY_FLOW_RELAY_URL`, `MONEY_FLOW_RELAY_PUBLISHABLE_KEY`,
   `MONEY_FLOW_PUBLISHER_UID`, `MONEY_FLOW_PUBLISHER_EMAIL`,
   `MONEY_FLOW_PUBLISHER_PASSWORD` using the scoped publisher account.
   Store the password only in Render secrets. Set `MONEY_FLOW_FROM_DAY`
   to the intended first Taiwan trading date. It is immutable for that spool.
   Do not set a service-role key or the consumer credentials on Render.
3. Enable `MONEY_FLOW_PUBLISHER_ENABLED=1` after reviewing the configuration.
   The Worker derives its private receipt and spool directories under
   `PRODUCTION_STATE_DIR/money_flow`. Do not override the receipt directory
   with a conflicting path. Startup must use the persistent disk.
4. On the private Surface, use the existing
   `research/money_flow_surface_agent_v1.py` with the consumer account,
   `MONEY_FLOW_RELAY_URL`, `MONEY_FLOW_RELAY_PUBLISHABLE_KEY`,
   `MONEY_FLOW_RELAY_UID`, `MONEY_FLOW_RELAY_EMAIL`. Run `configure`
   interactively to store its password with current-user DPAPI, then
   `install` to register the logon task. Use the same Windows user and
   private local research root. No inbound port or public database is needed.
   Check `status` and compare cloud pending/ACK counts with local inbox.
5. Verify an actual new successful signal end to end. Cloud acceptance means
   the mailbox has the payload; Surface ACK follows durable local import.
   Signal, LINE acceptance, cloud creation, and local receipt times are distinct.
   No historical timestamp is inferred from a later import.

The relay uses a bounded polling thread, durable SQLite outbox, idempotent
mailbox identities and a bounded unchanged-file cache. It does not gate A/B,
VCP or LINE. A failed authentication locks the relay until credentials are
reviewed and the process restarted. Disk-full/receipt failures are logged
without message contents; missing original receipts remain unknown.
Receipt files are moved to a private archive only after matching durable
outbox staging. Monitor disk usage and retain the outbox and archive.

## Rollback

Disable `MONEY_FLOW_PUBLISHER_ENABLED` and redeploy/restart through the normal
Render configuration process when approved. This stops the bridge and the
opt-in receipt hooks. If code rollback is necessary, revert only this PR to
the prior production commit, retaining the 750-lot threshold and B/F10
optimizations. Preserve the spool, receipt archive, cloud mailbox and Surface
database for later recovery. Disable the Surface scheduled task if needed;
it can resume from the existing inbox and pending cloud rows after recovery.
No automatic deletion or forced replay is required.
