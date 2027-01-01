# Recognition history candidate

Based on the existing DOT research candidate. Opt-in only: supply a HistoryReader to
tick_gated(history_provider=...) in the isolated scheduler candidate. No installed task,
production recognition rule, ledger or budget is changed. Both accounts receive the same
objective snapshot at the signal's actual received_at, while their decisions remain separate.
The existing risk gate remains authoritative. No model, market API or new paid call is made.

The private content-addressed cache contains a one-time read-only archive extract and existing
daily OHLC. It is not committed. B records require the archived LINE-success flag; the original
dry-run marker is retained as provenance. Formal VCP is sourced from F15's VCP report rows;
V_INDEX booleans are deduplication markers, not extra events. Suppressed VCP is a separate
SILENT series. A cache is available only from its actual local capture time. Source publication
and recognition timestamps remain separate and may be unknown. Do not backdate a cache.

The reader combines the cache with existing Surface relay events. Counts are distinct stock
days, including the current day, with all observed types retained. Five/ten/twenty sessions use
the existing exchange calendar. Coverage remains UNVERIFIED: archive gaps do not prove no
signal. Prices are raw, unadjusted and corporate actions are not verified. The pullback marker
uses the approved descriptive rule and is UNKNOWN when the price path is incomplete; it
is not a buy signal or a weight. Prior daily bars exclude the current session.

Dispatch records the snapshot and decision separately per account, including risk rejection.
Mature D3/D7/D15 outcomes can be appended from existing verified #125 evidence using
record_mature; missing evidence stays unrecorded. A future integration must invoke this
on the existing outcome ingestion path. No historical strategy replay is performed.
Cache refresh from existing archives remains an explicit private operation; it does not
require an API, AI search or a new scheduled task. No live deployment or trade is authorized
by these offline tests.

F15 proxy prices and their basis are separate from original prices. The original-price
pullback result stays UNKNOWN if original prices are missing.
