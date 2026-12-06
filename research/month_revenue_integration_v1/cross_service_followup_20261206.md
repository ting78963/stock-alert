# 月營收跨服務驗證接續紀錄（2026-12-06）

## 執行範圍與結果

沿用分支 `research/month-revenue-v1`，基準 commit `71e9540a2bbf550687b02e3341cd9cd958877f33`。只補月營收首次取得日期、Day N 與個股 FLEX 研究原型，未重做前輪整合架構。

- 本輪實際重跑月營收與 SnowyOwl 合成回歸：**77/77 PASS、0 FAIL、0 ERROR**；unittest 3.157 秒，PowerShell 量測總牆鐘 3.606 秒。
- 其中新增日期／Day N／跨月／更正／歷史回補／舊 schema／FLEX／Artifact-to-SQLite 合併保留取得日測試：**8/8 PASS**。
- 本機合成整合測試涵蓋私有 Artifact 下載 mock、F10 roster 雜湊拒絕、SQLite 交易回滾、兩模組故障隔離及單一維護 FLEX。
- 本輪沒有執行 GitHub Actions，也沒有 Render Shell 或 Render 磁碟命令執行能力。因此**沒有完成真實 Actions → Render 跨服務傳輸**，亦未宣稱其通過。
- FinMind 真實請求數、真實資料筆數、真實跨服務資源用量：0／未執行。沒有 SnowyOwl 或 FinMind 套件安裝到 Render。

## 最小程式增補

1. `stock_month_revenue` 加入可為 NULL 的 `first_observed_date`，舊 schema 以 `ALTER TABLE ... ADD COLUMN` 增補，不替換或刪除既有資料。
2. 只有 pending 增量流程首次成功取得指定當月資料時，才將傳入的台灣日期記為取得日。歷史回補、較舊月份補洞及 correction 不會設定新取得日；重複更新或更正透過 `COALESCE(existing, incoming)` 保留最初日期。
3. Day N 使用自然日差 + 1；缺日期、格式錯誤或未來日期回傳 UNKNOWN（`None`），不填造日期。
4. `month_revenue_flex_prototype_v1.py` 只供研究預覽，呈現月份、系統首次取得日期及 Day N、YoY/MoM、實際月份新高標記、FinMind 來源與非官方公告日說明；沒有接入正式買進卡片。

## 測試證據

執行命令：

```text
python -m unittest tests.test_month_revenue_pilot_v1 tests.test_month_revenue_backfill_v1 tests.test_month_revenue_integration_v1 tests.test_month_revenue_observation_day_v1 tests.test_snowyowl_chip_sync_v1 tests.test_snowyowl_chip_daily_v1 tests.test_snowyowl_chip_artifact_transport_v1
```

驗證情境包括 Day 1／Day N、缺漏與未來日期、歷史回補不冒充 Day 1、下月重新 Day 1、營收更正保留首次日期、舊 SQLite schema 無損增欄、FLEX 顯示完整日期與來源，以及先前 69 項合成整合與集中度回歸。這些是離線測試，不能代表真實 GitHub/Render 連線成功。

資源：本輪本機測得峰值 RSS **44,630,016 bytes（42.57 MiB）**；測試使用的暫存目錄由測試清理，未留下持久資料增量。未取得 Actions／Render RSS 或磁碟實測值。前輪 1447 檔合成端到端本機測量為 37,814,272 bytes 峰值 RSS、SQLite 1,368,064 bytes、Artifact ZIP 339,831 bytes、建檔 0.325 秒。以上都不是本輪 Render 或 Actions 實測。

## 尚未完成與阻擋

### F10 動態名單

現有 Render 合併端會從本機正式 F10 SQLite 讀名單，並以數量／SHA 驗證 artifact，避免舊名單寫入；GitHub Actions 端仍需拿到同一版 roster 才能產生相符快照。目前正式 F10 roster 只有 Render DB 可作權威來源，Actions 無法讀該磁碟。沒有實作 Render 向 Actions 傳送 roster 的安全流程，因此名單動態變更端到端仍 BLOCKED。不能用固定 1447 個代號或僅放寬 SHA 驗證替代。

### 真實跨服務驗證

現有連線沒有可 dispatch 私有 repo workflow 的 GitHub Actions 工具，也沒有 Render Shell／exec 能力。本輪無法從 Actions 真正上傳私有 Artifact，再由 Render 程序下載至暫存 DB。實際部署和服務連接仍需另行授權與操作；此輪未觸發。

### FinMind 儲存授權

已公開文件能確認方案類型與一般資料使用條款，但不能從公開說明確認「自動抓取後，透過私有 GitHub Artifact 長期同步至自有 Render SQLite」是否完全符合該帳戶方案及資料來源條款。FinMind 官方[Disclaimer](https://finmind.github.io/Disclaimer/)與[Pricing](https://finmind.github.io/Pricing/)應作參考，但此特定持久化用途仍需 FinMind 明確確認或取得相符授權。因此本輪未啟動 F10 全市場真實歷史回補。

## 安全狀態

只在隔離研究分支的 checkout 修改檔案。未修改 main，未合併、部署、重啟、啟用排程或發送 LINE，未寫入正式 SQLite，未呼叫 FinMind／SnowyOwl API。
