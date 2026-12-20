# Surface 盤中大小單準備

此分支只提供研究端的選用接線。預設既有 #110 收件行為不變，沒有啟用行情請求、排程或正式服務。

## 資料流

- 使用既有私有信箱收件後的原始訊號；P1/A/B/C/VCP 各事件保留，同股同日只建立一個 FIFO 工作。
- Surface 以已驗證額度、交易日及單位的證據檔為前提，逐頁讀取；共用持久化 Budget、逾時 12 秒，429 退避。資料先存 SQLite 再推進游標，重啟可重播。
- 原始逐筆按既有 16 分桶彙整成逐分鐘版本。既有趨勢引擎分別處理大單與小單，候選門檻維持 100 萬及 10 萬元。缺分鐘、未完成分鐘及未取得的方向不補零。
- 分頁成功無法獨立證明每分鐘成交筆數或完整性。未取得獨立 Coverage 時，網站只可顯示 UNVERIFIED 暫估；PARTIAL、UNKNOWN 不產生趨勢。已驗證序列與暫估序列分開。未來補證據不可回填成當時已知。
- SQLite 位於 Surface 私有本機 SSD；保留至少 1 GiB 磁碟空間。逐筆資料可能大量成長，正式試跑前需依少量股票估算並設定保留策略。

## 網站讀取

既有唯讀介面 `GET /chart?day=YYYY-MM-DD&symbol=2330` 回傳 `items`（原本獨立核對序列）與新增 `observed_series`（暫估）。使用既有私有 Bearer 驗證，僅由本機網站後端代理讀取，勿將 token 放入瀏覽器。暫估點包含 minute、price、status、groups.large/small 的 net、observed_cumulative_net、trend、trend_status。缺值為 null；只在 UNVERIFIED 時顯示暫估及其趨勢，不能當作正式核對結果。舊網站版面不變。實際 Surface 網站程式未包含在此儲存庫，頁面掛接及瀏覽器實測仍待完成。

## 啟用前

1. 確認當日正式系統完整時段的 API 尖峰、同額度群組、預留額度及有限試跑總量；沿用 `money_flow_budget_v1.load_evidence` 所要求的私有證據檔。另需 `verified_trading_dates`，僅列已核實的交易日。600/min 不能直接視為剩餘額度。
2. 在 Surface 研究 checkout、既有私人資料目錄，以互動隱藏提示設定：`python research/money_flow_surface_agent_v1.py configure-collector --quota-evidence <私人證據檔絕對路徑>`。金鑰由目前 Windows 使用者 DPAPI 保護，勿放進 Git 或命令列。
3. 既有收件工作需先由操作者審核並加入 `run --collect`；不會自動改動已存在的排程。新安裝可用 `install --collect`，既有工作會拒絕覆蓋。只有額度和試跑獲核准後才啟用。
4. 讀取 `collector.status.json` 檢查狀態；資料缺失、額度耗盡或交易日未核實時停止行情請求。實際逐筆分頁穩定性、獨立完整性、即時負載及網站顯示需盤中驗證。

本準備不修改正式辨識、LINE、Render 或 #110 傳輸設定。
