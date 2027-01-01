# Surface private handoff to HW

The existing pinned Render SSH channel reads source files and daily history.
The Surface SQLite is opened read-only in a consistent transaction. Only the
listed source tables are exported. The private append-only batches carry
source keys, content hashes, and actual capture times. No credentials are
included in the command output. The index deduplicates unchanged records and
keeps revisions. No source deletion is inferred. Use the CLI only after the
existing post-close maintenance is complete. The first run stages a full
baseline; subsequent runs stage changes only.

The first baseline was staged privately on Surface. Its original captured_at
was the start of the operation; use the separate readback receipt's
verified_at as the conservative availability bound. Never backdate it.
A receipt proves file integrity, not the original market publication time.

Private delivery and HW readback are separate. An approved HW destination and
recipient verification are required before delivery. Do not attach raw data or
credentials to GitHub. The daily scheduler must not mark delivery complete
until HW acknowledges the batch hash. The source files, production tasks and
existing ledgers are unchanged by staging.
