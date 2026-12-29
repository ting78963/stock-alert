# DOT two-account operation

## Scope

A2 is DOTA and B2 is DOTB in both timelines. Each starts with the existing
one-million-TWD ledger. A1/B1 are retired and remain in the original databases.
The adapter filters runtime checkpoints and decisions to A2/B2. The activation
manifest records hashes and counts of retired rows. The history ledger is never
replayed. The separate cutover manifest records the actual restart boundary;
signals received before that boundary are not retrospectively traded.

The original sealed engine remains unchanged. The new adapter was sealed before
the 12/29 open; the live cutover was later that day. This is not evidence of
continuous operation from the open. Existing downtime and missing evidence remain
visible. The Windows task is research-only and now permits battery operation,
restarts on failure and has a five-minute recovery trigger.

## AI and budget

The opt-in runner uses the existing ChatGPT-login Codex CLI in read-only mode,
with web search and subagents disabled. It refuses API-key login, records
reservations, actual input plus output tokens, and scoped append-only proposals.
Cached and reasoning tokens are subsets and are not added twice. Failed calls
retain their reservation. A CLI call can exceed a reservation before actual
usage is returned, so an overrun blocks acceptance and is recorded.

Weekly local categories are brief 30k, intraday 160k, reflection 60k, history
40k, discussion 20k, reserve 30k. Exploration is capped at 32k within intraday.
The 450k ceiling is a safety limit, not an official subscription allowance.
The runner accepts a recent supported usage snapshot and defers lower-priority
work at 80% or all AI at 95%. Missing/stale snapshots are UNKNOWN and only the
local budget is available. The desktop usage tool is not a standalone scheduled
CLI endpoint, so automatic live quota refresh is not yet connected.

The 12/29 login probe consumed 10,900 tokens and the synthetic runner validation
consumed 11,189 tokens. The latter is a proposal-only test. Neither establishes
real trade performance. The runner is not yet connected to automatic trading
decisions or scheduled reflection. No extra paid API or credits were enabled.

## Evidence

Both active accounts require the same pre-open brief under the existing engine.
The original card, generation time, successful-send acknowledgement time, version,
source and hash can be archived by the capture adapter. The formal sender is not
yet connected. A send-date marker cannot reconstruct the original or send time.
Daily/index capture accepts existing local snapshots and records actual
observation time; the live source still needs a verified connection. Missing
odd-lot execution evidence remains UNKNOWN. Hard risk controls continue without
AI. No historical snapshot is backdated.

## HW contract

Continue reading the latest `DOT_DASHBOARD_V1` per timeline from
`dot_projection_v1` with the authenticated BRIEF reader. The payload retains
`dot.dashboard.v1` and adds `policy=dot-two-account-v1`,
`display_names={A2:DOTA,B2:DOTB}`, `archived_accounts=[A1,B1]`.
`accounts` and active arrays contain A2/B2 only. A1/B1 are audit history.
Keep the existing RLS, login, inbox and ACK contract. Do not infer fills from
signals or proposal records. Old snapshots remain immutable.
