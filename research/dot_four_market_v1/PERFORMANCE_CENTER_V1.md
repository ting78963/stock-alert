# #125 offline performance center

HW owns the derived results. Surface owns original records and its running ledger.
This candidate has no scheduler, network client, production writes or trading path.
Do not commit private inputs, result snapshots, SQLite files or credentials.

## Inputs and time

`performance.inputs.v1` is an authorized local copy: `calendar_source`, ordered
`sessions`, `events`, `bars`. Events require `event_id`, `version`, `symbol`, `kind`
(`P1/A/B/C/VCP`), `recognition_at`, `available_at`, `source_ref`, and an original
`recognition_price` or null. VCP also requires `vcp_status=FORMAL/SILENT`.
Use timezone-aware timestamps. Corrections retain the same event ID, a new version,
and `supersedes` equal to the prior version. Separate source events must not be
silently merged. Bars require symbol, day, version, source_ref, available_at and
high/low/close. A correction requires `supersedes` and a later available_at.
Use the verified exchange calendar; never infer sessions from missing bars.

Feature values carry `source_ref`, `available_at`, `mode`, `value`; OBSERVED also
requires `observed_at` at or before recognition, and RECONSTRUCTED requires an
`input_cutoff` no later than recognition. Reconstruction is not live evidence.
Unknown values are not false or zero. `d0_segments` are optional certified
post-recognition segments with start/end/available timestamps and source refs.
No full-day D0 high/low is used. Same-bar +/-10% ordering is ambiguous.
Daily OHLC is a descriptive proxy, never evidence of an executable fill.
Unadjusted/corporate-action uncertainty remains; do not compare mixed price bases.

Matching, verified #125 outcome envelopes may be supplied in `verified_outcomes`;
the method, anchor, target date, source, availability and result hash must match.
Older #102/#118 aggregates are not individual outcomes and must not be pooled.

## Run locally

```text
python performance_center_v1.py --input PRIVATE_EXPORT.json --as-of 2027-01-01T17:00:00+08:00 --state PRIVATE_HW/input.sqlite3 --output PRIVATE_HW/results
```

Initial export is the authorized baseline; subsequent exports contain only new or
corrected records and the relevant verified calendar. `--state` retains immutable
source revisions. Repeated identical input is a no-op; conflicting revisions fail.
The derived cache reuses unchanged window results; a revised bar invalidates only
affected windows. Output is content-addressed snapshots plus aggregate-only briefs.
Keep all paths on the private disk. Never send these files to public GitHub.

To reuse the existing private #122 archive locally:

```text
python performance_archive_adapter_v1.py --archive PRIVATE/history-SHA.json.gz --calendar PRIVATE/calendar.json --f15-root PRIVATE/f15_eod/trajectory_v1 --as-of 2027-01-01T17:00:00+08:00 --output PRIVATE_HW/results
```

Calendar JSON has `source` and `sessions`. The archive filename and content hash
are verified. Its capture time is the earliest known availability of the copied
archive, not the original receipt time. Missing identity/time is counted as
unresolved; F15 indicator values without proven source timing remain UNKNOWN.
For subsequent incremental delivery use the normalized input ledger interface;
do not treat a newly captured full archive as a correction without reconciliation.

`brief-<sha>.json` contains canonical_json and sha256, no event rows. After private
verification, the authorized existing Surface projection may include this envelope
as `performance_center` in `dot.dashboard.v1`. The site validates its hash and
renders it in DOT only. No publishing credential or RLS change is needed in the
browser. The Surface bridge and authorized real baseline are not yet verified.
SHA-256 verifies integrity, not authorship: use the existing authenticated relay
and verify writer identity before inserting a brief. Preserve the previous good
projection on failure. Never treat the brief as an order or strategy update.
