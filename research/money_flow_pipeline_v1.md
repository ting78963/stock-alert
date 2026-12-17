# Money-flow offline pipeline

Research-only adapter. No live requests, LINE sends, orders or production startup changes.

1. Import actual B success records with capture_b_success, and accepted VCP/EOD receipts with import_receipt. Preserve original message JSON. A late import uses its actual received_at, never a fabricated earlier time. EOD never creates a tracking intent.
2. Use Archive and Pipeline on the same private SQLite file. enqueue reconciles durable stock/day intents. claim leases FIFO by availability. A crash after a possible external operation leaves UNKNOWN; do not retry until independently verified. No exactly-once guarantee across an external provider is assumed.
3. ingest_batch consumes already-observed, ordered pages into ResearchStore, deduplicates trade revisions, and advances the cursor only after writes. A replay after a crash is idempotent. Supply independently verified minute proofs; absent proof remains unknown. Use Trend with complete closed minutes only.
4. Use the existing PaperLedger in money_flow_paper_v1 for causal simulation, execution assumptions and costs. The read interface reads its decisions and results. No broker integration.
5. make_read_app exposes authenticated GET signals/jobs/paper by day and optional symbol with bounded limit. Bind only behind private HTTPS and supply a strong bearer outside source control. No server is started by this module.

Run offline tests with python -m unittest discover -s research -p 'test_money_flow*.py' -v.
Real collection, source completeness, provider budget and private deployment remain pending Issue #96. No live collector is enabled. An accepted LINE response followed by a crash before receipt persistence can lose a card; do not reconstruct missing receipts. Production receipt capture is default-off and requires separate review of I/O overhead before activation.

## Candidate group chart

GET /chart?day=YYYY-MM-DD&symbol=2330 accepts an optional timezone-aware cutoff.
The first recorded closed-minute observation is used, with its known_at shown.
Missing minutes and incomplete cumulative series are UNKNOWN. The 13:30
closing-auction minute is included only once closed and evidenced.
Large = amount >= TWD 1,000,000; small = amount < TWD 100,000.
These are candidate-amount-v1 research thresholds, not validated trading rules.
Each group reuses Trend independently. Raw Fugle bid/ask totals must be supplied
through record_quote with actual observation time, source and units. They are
not inferred from trade sides and remain null when unavailable. No API is called.