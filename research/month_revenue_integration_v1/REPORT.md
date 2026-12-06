# SnowyOwl 集中度＋FinMind 月營收隔離整合

## 結果

研究分支 `research/month-revenue-v1` 已補上月營收增量資料流及集中度共用維護卡片。只用合成資料測試，沒有呼叫 FinMind、SnowyOwl、GitHub Artifact 真端點、Render、LINE 或正式資料庫。

- 本輪相關回歸：69/69 PASS，0 FAIL，0 ERROR，2.411 秒。
- AST 語法檢查：PASS；`git diff --check`：PASS。
- 1447 檔合成流程：18,811 筆月資料，SQLite 1,368,064 bytes，Artifact ZIP 339,831 bytes，0.325 秒，程序峰值 RSS 37,814,272 bytes（本機 Windows 單次量測）。不是 Actions 或 Render 資源保證。
- 真實行情/API請求：0；正式資料庫寫入：0；真實 LINE：0。

## 實作內容

1. `month_revenue_daily_v1.py`
   - 依明確目標月份形成待更新名單，只取尚未有該月資料的股票；請求從該股票最後月份之後開始，補齊中間缺月後到達目標月；下一月份會自然開始新週期。
   - 每輪最多250次、每小時最多250次，逐檔交易及持久化限流紀錄；401/403/429停止該批。
   - 待更新檢查游標按最久未檢查排序，讓多日分批不會每天重查同一批股票。
   - 每90天低頻更正檢查有逐檔 checkpoint；每次 correction window 最多24個月。
   - 指標只有YoY、MoM及連續月高 `months_high`；缺月時為NULL，不填0。
   - Artifact 匯入前驗證來源、日期、F10名單數量與 SHA、月份不得超前；Render 用既有 SQLite 的單一交易 upsert。失敗 rollback，舊有效資料保留；不刪除舊月份。
2. `month_revenue_artifact_v1.py`
   - 私有 GitHub Actions Artifact 下載、精確檔案清單、ZIP大小/壓縮比、SQLite SHA及資料類別驗證。
   - Actions 可從前一份私有 Artifact 原子恢復 staging SQLite；Render 端只合併到既有 DB。
3. `month_revenue_actions_v1.py`
   - Actions producer 入口有 `synthetic` 與 `provider` 模式。provider 需明確 F10 roster、既有 snapshot、FINMIND_TOKEN 與 GitHub token；此輪沒有執行 provider 模式。
   - provider 部分更新仍可形成已標記 PARTIAL 的私有快照；Render 卡片顯示部分更新及待更新數，不會把缺漏當0或冒充完整。
4. `monthly_maintenance_report_v1.py` 及 Worker 的單一 hook
   - 使用現有盤後維護迴圈，在台北21:00後呼叫；無新執行緒/排程器。
   - 集中度和營收各自更新、各自捕捉錯誤；失敗模組最多3次、間隔5分鐘。日曆查詢失敗也最多3次；假日或日曆不明時略過。
   - 兩模組終結後只組一張維護 FLEX，月營收標明「資料來源：FinMind」。LINE發送前先保存 attempted；逾時或失敗不盲目重送。
   - 新旗標 `SNOWYOWL_MARKET_DATA_SYNC_ENABLED` 預設0。研究 Worker hook 只在此旗標設為1時選新整合；原 `SNOWYOWL_CHIP_SYNC_ENABLED` 路徑保留為 fallback。未改 scanner、A/B/VCP/F15辨識或 LINE 買進卡片。
5. `research/workflows/*.yml.template`
   - 放在 research 下，不是啟用中的 GitHub workflow。合成 Artifact 範本只有手動觸發，私有 repository guard，沒有排程；provider 範本也手動觸發，沒有排程。

## 本輪測試覆蓋

- 月營收原 pilot 公式/欄位測試、歷史回補器 checkpoint/rate limit 測試。
- 目標月份切換、待更新輪替、最多250請求、HTTP 429停批、90天更正與跨輪續跑。
- 1447檔合成月資料、私有 Artifact mock 下載、前一 Artifact 恢復、F10 hash 不符拒絕、SHA錯誤拒絕、過期月份拒絕。
- SQLite trigger 故障時 rollback，既有資料不被部分覆蓋。
- 21:00流程、假日不更新、單一模組失敗不擋另一模組、重試上限、重啟後不重複通知、LINE失敗不重送。
- 既有 SnowyOwl chip sync/daily/artifact 測試及 Worker 核心路徑隔離測試。

## 尚未完成／BLOCKED

1. **目前 F10 roster 沒有 Actions 可讀的可信來源。** 正式1447名單只在 Render F10 SQLite；Actions runner 不共用 Render 磁碟。程式使用 roster SHA，Render 僅接受與即時 F10 完全一致的 Artifact，防止舊名單寫入；但尚未建立安全名單供應流程，因此不能宣稱每日正式同步已可自動完成。
2. **正式全市場歷史月營收 snapshot 尚未建立。** Actions provider 模式需要一份前次完整歷史 SQLite Artifact 才能續跑。此輪按要求未做全市場真實回補。
3. FinMind 對個人非商業使用的公開說明已在 pilot 研究記錄，但「私有 Artifact 跨服務長期儲存到 Render SQLite」的具體授權適用仍未明確。故本輪只有合成資料。
4. Actions workflow 尚未複製到私有 repo `ting78963/snowyowl-chip-probe-test`，沒有上傳/下載真 Artifact；Render 沒有執行此研究 hook。
5. 21:00 Render hook 需要另行審核並設定旗標；本輪沒有修改 Render 環境或正式 Worker 部署。GitHub 每日自動抓取排程未啟用。

## 安全狀態

未修改 `main`、未 push、未部署、未重啟、未啟用排程，未使用真實 token/API/LINE，未修改正式資料庫。本文件只記錄隔離候選及合成驗證。
