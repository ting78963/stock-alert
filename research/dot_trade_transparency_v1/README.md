# DOT 交易透明化

唯讀原帳本產生 DOTA、DOTB 各自每日與整輪白話報告。價格代理與未知來源依原帳本標示。所有決策、拒買與待處理明細另存 decisions.json。股票名稱及估值可由既有 F15 與日線提供，缺漏顯示 UNKNOWN。

```sh
python -B research/dot_trade_transparency_v1/ledger_report.py report --ledger <ledger.sqlite3> --out <new-report-dir> --prices <daily_ohlcv.json> --f15-root <f15-dir> --discussion <separate-notes.sqlite3>
python -B research/dot_trade_transparency_v1/ledger_report.py note --ledger <ledger.sqlite3> --discussion <separate-notes.sqlite3> --account DOTA --decision <decision-id> --author Hamilton --kind opinion --message <opinion>
```

回應需指定同一帳戶、決策及帳本雜湊的 `--reply-to`。意見、假設、回應與核准只追加保存。身分由操作者提供，工具不驗證本人身分。DOTB 核心變更需 Hamilton 核准及另開策略版本。工具不會自動修改策略或歷史交易。

Hamilton 留言後可使用 `respond --ledger <ledger> --discussion <notes> --account DOTA --reply-to <note-id>` 產生依帳本事實的回應。也可用 `--message` 保存實際提供的 DOT 回應。回應不會改寫帳本。
