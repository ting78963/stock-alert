# 月營收模組：10 檔真實資料試跑

## 範圍與安全

本試跑沿用 `research/month_revenue_pilot_v1.py`，對 FinMind `TaiwanStockMonthRevenue` 以逐檔、唯讀方式查詢 10 檔已核對屬於 F10 的股票。未讀取或使用 API token；沒有呼叫 SnowyOwl、LINE 或正式系統，沒有連接正式資料庫。試跑 SQLite 位於臨時目錄，輸出摘要後已清除。真實營收金額未輸出、未保存至本研究目錄。

F10 名單來源 `f10_symbols.json`：1447 檔、1447 個唯一代號；試跑 10 檔皆在名單中。所選股票為 `1101, 1301, 1303, 1304, 1305, 2308, 2317, 2330, 2412, 2454`。

## 實際結果

- API：10 次 sequential request，均成功；無 401、403、429 或傳輸錯誤。
- 完整有效期數：2981 筆，寫入與回讀均為 2981 筆、10 個股票。
- 歷史月份：10 檔均由 2002-01 起；9 檔至 2026-10，2317 至 2026-11。每檔期間無重複月份、缺月、非有限營收值或 provider date／年月不一致。
- 暫存 SQLite：237,568 bytes（約 232 KiB），交易提交成功；臨時資料庫已移除。
- 試跑程式量測耗時：2.141 秒；程序峰值 RSS：28,995,584 bytes（約 27.66 MiB）。這是本機 Windows 單次小樣本量測，不代表 Actions 或 Render 的資源數值。
- 本輪月營收離線測試：8/8 PASS；`py_compile` PASS。

先前同一工作階段共發出 33 次未認證 HTTP 請求，其中只有本報告列出的最後 10 檔構成「10 檔全為 F10」的完整 SQLite 實測。最後批次已在 FinMind 文件所述未認證 300 requests/hour 額度內；不得把 33 次以外的先前研究流量視為本程式控制的總帳。

## 欄位與指標處理

來源列按 `stock_id`, `revenue_year`, `revenue_month` 驗證；`date` 必須等於該營收期間下一個月的第一日。成長率只保存 YoY、MoM。`months_high` 記錄目前營收高於之前連續完整月序列的期數；遇到無法判定的月份缺口時回傳 NULL，不填 0。`create_time` 只作來源欄位，不視為官方公告時間。

## 全市場回補器

`research/month_revenue_backfill_v1.py` 新增全名單分批回補入口。程序只寫入呼叫端指定的隔離 SQLite：每檔完整驗證後，以單檔交易寫資料與 DONE checkpoint；中斷後重跑跳過 DONE 股票。F10 清單 hash、起始日或 schema 版本不同時拒絕混用資料。最近一小時請求時間存在 SQLite 並於一小時後清理，預設最多 250 次/小時；一般錯誤每檔最多 3 次，401/403/429 停止當批，錯誤重試須明確使用 `--retry-failed`。每批可用 `--max-requests` 限制，省略則續跑到完成或被中斷。輸出只含計數、錯誤代碼及雜湊，不輸出憑證或營收金額。

離線另以 1447 檔合成名單驗證完整走完 checkpoint 與 SQLite 寫入，該項測試約 22 秒。這是程式規模測試，不是真實全市場回補；沒有新增真實 API 請求。

## 配額與全市場規模

FinMind 官方文件列出未認證 300 次/小時、帶 token 600 次/小時。回補器預設 250 次/小時，1447 檔至少需 1447 次請求，理論限流時間約 5 小時 47 分鐘，另加 HTTP 耗時；這是估算，不是全市場實測。token 的可用權限及當前剩餘額度尚未驗證。全市場抓取尚未執行；10 檔樣本不能證明全市場沒有個別股票缺歷史或 API 例外。

全市場初始化目前只可在隔離目標執行，於逐檔成功後保存 checkpoint；沒有啟動全市場請求。尚未加入正式 Actions workflow 或 Render 傳輸接線。

## 授權限制

FinMind 公開定價文件允許個人、學術及其他非商業使用；商業／公司內部系統使用要求 Sponsor Pro，並要求來源標示；原始資料再散布或建立 mirror API 禁止。官方條款沒有明確逐字說明「私有 GitHub Artifact 傳至自有 Render SQLite 的長期儲存」是否屬個人非商業允許範圍。本輪沒有把資料提交至 GitHub，也未保存公開副本。若本系統確為個人非商業用途，公開方案文字支持該類使用；跨服務長期私存的精確適用仍有解釋空間。依需求，這個疑義不阻止程式及測試完成，但全市場真實抓取仍未啟動。

## 狀態

本輪全市場回補器與離線測試完成；既有 10 檔真實試跑結果如上，未重複重跑。16 項離線測試通過，其中包含 1447 檔合成規模回放；沒有新增真實 API 請求。尚未完成 1447 檔全歷史真實抓取、GitHub Actions artifact、Render SQLite 同步、21:00 例行流程或 FLEX。未合併 main、未部署 Render、未啟用正式排程。

## 依據

- [FinMind Quick Start：API 額度](https://finmind.github.io/en/quickstart/)
- [FinMind TaiwanStockMonthRevenue 欄位與歷史區間](https://finmind.github.io/tutor/TaiwanMarket/Fundamental/)
- [FinMind Pricing：使用授權與方案](https://finmind.github.io/en/Pricing/)
