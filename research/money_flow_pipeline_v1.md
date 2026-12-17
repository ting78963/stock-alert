# Money-flow offline pipeline

Research-only adapter. No live requests, LINE sends, orders or production startup changes.

1. Import actual B success records with capture_b_success, and accepted VCP/EOD receipts with import_receipt. Preserve original message JSON. A late import uses its actual received_at, never a fabricated earlier time. EOD never creates a tracking intent.
2. Use Archive and Pipeline on the same private SQLite file. enqueue reconciles durable stock/day intents. claim leases FIFO by availability. A crash after a possible external operation leaves UNKNOWN; do not retry until independently verified. No exactly-once guarantee across an external provider is assumed.
3. ingest_batch consumes already-observed, ordered pages into ResearchStore, deduplicates trade revisions, and advances the cursor only after writes. A replay after a crash is idempotent. Supply independently verified minute proofs; absent proof remains unknown. Use Trend with complete closed minutes only.
4. Paper decisions use only received snapshots and quotes available at decision time. BUY/SELL/SKIP are explicit simulations, fees are supplied by the experiment. A matching full exit realizes net proceeds less both fees. No broker integration or strategy performance claim.
5. make_read_app exposes authenticated GET signals/jobs/paper by day and optional symbol with bounded limit. Bind only behind private HTTPS and supply a strong bearer outside source control. No server is started by this module.

Run offline tests with python -m unittest discover -s research -p 'test_money_flow*.py' -v.
Real collection, source completeness, provider budget and private deployment remain pending Issue #96. No live collector is enabled. An accepted LINE response followed by a crash before receipt persistence can lose a card; do not reconstruct missing receipts. Production receipt capture is default-off and requires separate review of I/O overhead before activation.
