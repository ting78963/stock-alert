# DOT simplified research execution policy — 2026-12-25

User direction: D0 intraday entry after signal card availability; D1 onward daily-bar position management, no mandatory intraday holding collection or order book. Research only; retain prior strict quote adapter as optional separate model, not a prerequisite. No changes to main, production, API, #102 or #118.

## Implementation contract

- D0: use actual signal receipt/availability (not detection time), then first eligible subsequent ordinary-session trade print as a simulated price proxy. Preserve market and availability clocks; a later backfill cannot inform an earlier decision. Missing evidence is UNKNOWN. A print is not a guaranteed fill. Do not assume fills during known lock or halt; unknown liquidity is explicitly proxy-only.
- D1 onward: use existing F15 and daily bars, release each bar only at its verified availability. Position management (add/reduce/exit/hold) is daily. No mandatory order book or cross-day tick collection. Same-close proxy is permitted only for a decision committed before close without the final close/bar; if decision uses completed Dn bar, execute at next eligible session open proxy. This timing distinction is a conservative implementation assumption, not an additional user trading rule. Missing or unverified bars remain UNKNOWN; do not bridge gaps.
- Both accounts use identical price proxy, calendar, costs and capital rules; retain independent strategy/knowledge and cross-day cash/positions. Cost parameters and strategy versions must be sealed before replay; no invented values. Preserve immutable decisions and evidence, no hindsight revisions. Keep strict quote execution mode separate; do not relabel proxy as verified executable liquidity.
- Reuse Surface adapter commit 0cf118ed6adbaed5f3cf2d898aab186544f13379 and existing dual ledger, replay and tests. Retrieve existing F15/daily data read-only from its actual location. Do not fetch new Fugle data. Do not repeat prior studies. HAMILTONWANG uncommitted draft remains unavailable; reconcile if recovered.

## Next acceptance

Implement separate proxy mode and test D0 delayed receipt, future backfill exclusion, D1 daily release, same-close leakage rejection, next-open proxy, missing days, locked/halted evidence, duplicate decisions, cross-day cash/position accounting, equal account costs and deterministic replay. Report actual eligible sample coverage separately from synthetic tests. No formal strategy performance claim until source coverage and causal replay verified.

Status: policy recorded only; implementation and actual historical replay pending.
