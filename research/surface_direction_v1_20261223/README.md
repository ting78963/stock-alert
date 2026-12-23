# Surface 逐筆方向分離補丁（2026-12-23）

僅替換既有 XQ 投影與圖表發布器兩個檔案。Collector、正式 B、F15、E′、原始 SQLite、富果限流與排程不改。新資料仍為 xq-fill-v2，原有每級四欄完全保留。新增 direction_v1（known-unknown-v1）及只在方向不明分鐘出現的 direction_unknown。金額均新台幣元十進位字串；未知成交 gross 不推定方向；無已知成交的 known_net 為 null；無任何成交的 unknown_gross 為 null。摘要直接複製 direction_v1。版本識別加入原有發布修訂雜湊，自然重發 12/22 起既有保存資料，不改 ACK 規則，不調整速率。

## 已完成（唯讀 Surface 原始資料）
- 12/22 與 12/23 共 48 檔逐筆離線重播，舊嚴格資料逐項完全相同。
- 新欄位分鐘／總額對帳，原發布 revision 只影響 12/22 起，最大序列化 payload 347157 bytes（既有上限 400000）。
- 12/23：5203 大單已知淨額 18792900、未知 gross 1438000；6148 28000050、4162400；6588 2369200、1627200。
- 零富果／AI／LINE 請求。本機目前唯讀，未安裝。

## Surface 本機 Codex 安裝順序（以現有執行檔為準）
1. 確認目前實際 Chart 排程入口及載入的 research 目錄，既有 `C:\Users\ting7\money-flow-surface-pilot\research`。確認兩份現行程式的 UTF-8 LF 正規化 SHA256（Python Path.read_text(encoding="utf-8").encode("utf-8")）分別為：
   - money_flow_xq_v1.py: `f1450766e6f0826a01f44b0bcf9097e58470fd3f0d90b6e59c8c40933a603dd1`
   - money_flow_chart_cloud_v1.py: `77b96c25aaeaa0bf3b1ee0e927235175b54bc95c522d5cd3b1380a15fe99a926`
   若不同，先比對並局部移植，只允許本補丁的差異，不可覆蓋更新的功能。
2. 將本資料夾三個 Python 檔下載到獨立暫存資料夾（不是執行目錄）；檢查候選 LF SHA256：
   - money_flow_xq_v1.py: `767c4c0496bc6cc11728c354291173604c21465412fd16f2c35f973714838c72`
   - money_flow_chart_cloud_v1.py: `21135a1651598d4c4e2e02fc03af629c4ba4614ebbbdf1bca4d58d91e2cbee50`
3. 使用既有 `C:\Users\ting7\money-flow-research\.venv\Scripts\python.exe` 執行 `-B verify_direction_v1.py C:\Users\ting7\money-flow-surface-pilot\research C:\Users\ting7\AppData\Local\MoneyFlowResearch\research.sqlite`，必須通過 48 檔（若自然新增交易日，這項仍只驗 12/22 和 12/23）。此測試以記憶體載入候選，不啟動發布、不發網路請求。
4. 先備份現行兩程式與 Chart 任務 XML；使用 SQLite 安全備份 API 備份 chart-publication.sqlite，不清空任何帳本。僅暫停既有 Chart Publisher 任務，確認其程序已退出，Collector 與 Relay 繼續執行。以已驗證檔案替換兩程式，確認雜湊，保持其他檔案、Task 命令、身分、DPAPI 組態不變。
5. 僅恢復既有 Chart Publisher。既有 revision 機制會自動補發 12/22 以後已保存行情，依舊發布並雲端讀回核對 ACK。勿清除 ACK 或人工改寫雲端。核對 12/22 41 檔、12/23 7 檔的新 direction_v1、無失敗、嚴格日內原始欄位不變；確認 3 檔實際摘要數字與上文一致。失敗則停止 Chart、還原原始兩檔、恢復舊 Chart；保存錯誤原因。不能宣告實際雲端驗收成功直到讀回。
6. 將實際驗收結果回寫本分支。無新增正式辨識請求、無陌生憑證、無新增 API 看盤額度。
