# Original FLEX history extension (candidate)

The existing #110 mailbox, Surface inbox, ACK and local SQLite remain the
transport and storage. B/VCP/F15 formats remain accepted. AI is a per-stock
archive event, not a new tracking intent. RPT is a report page with a
validated report_type. No LINE recipient or credentials are archived.

## Compatibility and activation

Do not enable MONEY_FLOW_EXTRA_RECEIPTS_ENABLED until the updated Surface
consumer and publisher are deployed together and the private AI producer is
ready. The flag defaults off. #110 itself and its first trading-day audit
remain independent. Old Surface versions cannot acknowledge AI/RPT.
No historical cards are reconstructed. Missing evidence remains absent.
The existing success-to-fsync crash window still applies.

The new report hooks cover market maintenance, premarket and daily data
maintenance. Additional senders can call capture_report after a confirmed
HTTP 200 using the original messages and a stable UUID. A 409 alone cannot
prove the original content.

## Existing website integration

Mount make_history_wsgi(HistoryReader(private_surface_root / 'research.sqlite'),
authenticated=existing_auth_check) under the existing authenticated History
tab. The callback must validate the site's actual session on every request.
No listener or new public route is started by this module. GET /days,
 /events?day=YYYY-MM-DD&offset=0 and /cards?day=YYYY-MM-DD&symbol=2330
return original JSON. Fetch all /events pages using next_offset. Use /days
before= for older dates. The host supplies its existing FLEX renderer to
showHistory, and forwards stock-row clicks via onStockSelect(symbol).
The panel and CSS only occupy the existing History tab. Do not add a main
navigation entry. The host website source was not included in this repository;
integration with its actual renderer/session must be verified on Surface.

## Rollback

Turn off MONEY_FLOW_EXTRA_RECEIPTS_ENABLED and the private AI archive flag.
Retain all inbox/outbox/receipt files. Do not alter #110 publisher, its
credentials, or its start date. Roll back the candidate code separately if
needed. Original messages continue to be sent if a receipt fails.
