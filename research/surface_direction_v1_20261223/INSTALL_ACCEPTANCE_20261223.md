# Surface 逐筆方向分離安裝驗收

2026-12-23 在 Surface 依 README 完成。

- 已備份兩個發布程式、Chart 任務 XML，並使用 SQLite backup API 備份發布帳本，integrity_check 通過。
- 現行與候選兩檔 UTF-8 LF SHA256 均符合 README。安裝後雜湊再次通過。
- 實際 Chart 任務經轉接檔載入 Surface pilot 發布器。僅停止及恢復該任務，保留原任務設定。
- 離線驗證 48/48 通過，舊嚴格欄位保持一致，最大 payload 347157 bytes。
- 既有 revision 機制自動重發。12/22 41/41、12/23 7/7 的 ACK 均與當前 revision 一致，失敗數為 0。
- 逐檔雲端讀回 48/48，完整 XQ 投影及 direction_v1 摘要與本機一致。5203、6148、6588 大單已知淨額及未知 gross 三組核對通過。
- Chart 任務驗收時為 Running。無新增富果、AI 或 LINE 請求。Collector、B、F15、E′、額度政策及原始研究資料未修改。
