# HW dashboard compatibility

The isolated projection table is public.dot_projection_v1 with forced RLS.
Read rows where body.payload.kind = DOT_DASHBOARD_V1, select the newest
inserted_at separately for each timeline. body.payload.payload is the
dot.dashboard.v1 object. Timeline is forward or history. The outer envelope
remains dot-projection-v1 with SHA-256, source_id, revision and timestamps.
Use authenticated server-side reader identity with reader_brief for full
snapshots. reader_public cannot read these BRIEF snapshots. Never put a
publisher credential or service role in a browser.

accounts is keyed by A1/A2/B1/B2. Monetary fields ending _cents are TWD cents;
equity[].return_pct is percentage points. Arrays include positions, trades,
decisions, candidates, rejections, unknowns, counterfactuals, messages,
hypotheses, cases and versions. Null means unavailable. market_time is null
unless the source supplies an explicit market timestamp. last_decision_at
is separate. as_of is projection capture time, heartbeat_at is Surface
heartbeat time. Trade fills are simulated only and require recorded evidence.

Publisher uses the already authenticated Surface relay identity, with an
additional INSERT/SELECT policy only on the new DOT projection. Its existing
money-flow permissions are unchanged. reader_public, reader_brief and
hamilton remain unassigned until HW verifies distinct actual Supabase Auth
subjects. Hamilton can append to dot_hamilton_inbox_v1 only; it cannot
modify projections. Do not map a site visitor or a service identity by guess.

The Surface task runs surface_dashboard_sync_v1.py in watch mode using the
current-user DPAPI profile, with a five-minute interval and readback hash
verification. Pending records survive failures. It never writes the source
ledgers. Only the DOT research task was changed. The standalone installer
requires explicit paths and never outputs credentials. The local status file
is dashboard-sync-status.json in DotResearchForward.

RLS was tested with rollback-only simulated roles. Surface publisher was
verified with a real Auth session and real insert/readback, repeated insert
and denied DELETE. Actual reader and Hamilton login tests remain pending
identity provisioning. Site rendering and Hamilton inbox ingestion remain
separate HW integration work.
