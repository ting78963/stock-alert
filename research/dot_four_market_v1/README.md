# DOT 四帳戶加速市場

本模組為研究用離線模擬。沿用 money_flow_paper_v1 的帳本及
dot_trade_transparency_v1 的追加式討論。執行時只讀原始 SQLite，所有新資料寫入指定的新目錄。
不連線券商、富果、LINE 或正式 Worker。第一、二輪帳本保持不變。

## 規則與界線

A1/A2 共用初始自主策略，B1/B2 共用 Hamilton 條件。各帳戶本金 100 萬元。
只有 A2/B2 可讀取盤前簡報。沒有可信原文及開盤前可用時間時，不建立新倉。
B 同時最多五檔，首次含成本上限五萬元，每次持倉週期累計含成本上限十萬元。
D0 不因加碼重設，D7 開盤嘗試全數出場，無法成交時保留待出場並於次日重試。
五檔是上限，並非買進目標。A 的 3/5/7/10 檔敏感度使用記憶體中的研究情境，
不新增正式帳戶。其他交易規則保持一致。

已確認的 B 條件為 MA5/10/20 多頭排列、價格站上均線及 MA3/5/10/20 上揚。
上方 MA60/100 三百分比內壓力、MA10 風險五百分比、減碼一半等為
可解釋的探索代理，尚未經 Hamilton 核准。DOTA 初始以正向辨識漲幅、
資金名額及已知資料選擇，前輪有至少三次結算後才依自身淨損益提出
下一輪防守或趨勢續抱版本。這是有限的策略假設搜尋，尚未證明有效。
不得回頭改寫交易。不同帳戶的學習不互通。

共用成本沿用第二輪探索模型，買 15 bps、賣 45 bps、最低 20 元，
僅為成本代理。時間使用台北時區。歷史成交代理不代表真實成交。
無法確認零股、漲跌停、停牌及數量時不產生代理成交。

## 執行

在本目錄執行 Python 3，使用全新輸出目錄。原始資料庫永遠以唯讀模式開啟。

    python -B -m unittest discover -s . -p test_four.py -v
    python -B run_four.py --surface-db <research.sqlite> --days <依序交易日...> --bars <daily_ohlcv.json> --output <新目錄>
    python -B slot_study.py --surface-db <research.sqlite> --days <依序交易日...> --bars <daily_ohlcv.json> --output <新JSON>

可重複指定 --bars。需由操作者確認交易日曆完整；缺少交易日會影響 D7 判斷。
每日原始資料須有 symbol、day、close、source_ref、available_at。
完整日線的 available_at 不得早於當日 13:30。缺少實際可用時間的
歷史日線不會被當成當時已知資料。歷史原始檔不應為了通過檢查而補造時間。

可選 --proofs 提供有來源證據的成交代理 JSON 陣列。每筆需含 symbol、day、
phase（D0/OPEN/CLOSE）、action、market_at、available_at、price、lot_type
（ODD/REGULAR）、executable_shares、limit_locked、halted、source_ref。
D0 另需 signal_id。OPEN/CLOSE 分別對應 09:00/13:30。
證據須由既有資料核實。一般成交逐筆或分鐘量無法單獨證明零股與可成交狀態。
來源引用本身不等於驗證真實性，匯入前須核查。

可選 --briefs 提供以日期為鍵的原始簡報封存。每筆含 day、published_at、
available_at、source_ref、payload、sha256。payload.trend.waterline.target 為
實際簡報建議持股百分比。sha256 為 UTF-8 canonical JSON 的 SHA256。
僅接受開盤前實際可取得且雜湊相符的內容。不得用事後大盤資料重建簡報。
僅有發送成功日誌不足以證明原文內容。簡報只限制曝險，不能取代選股規則。
--index 可提供 day、close、source_ref、available_at 的大盤日線陣列。
--learning-from 可讀取較早已結束研究帳本中各 A 帳戶自己的下一輪假設。
前後研究期間不得重疊。歷史匯入仍屬探索，封存時間不可宣稱為歷史事前封存。

## 報告與討論

輸出包含四帳戶日誌、逐筆決策、資產快照、比較、雜湊及獨立 SQLite。
無證據成交會標記 UNKNOWN_OR_UNFILLED。未成熟或無法計算的績效保留空值。
機會成本僅在入場代理及 D7 價格均有證據時作事後研究，不參與決策。
相對大盤及漲跌期比較需要完整帶時間戳的大盤資料。
不同簡報覆蓋期間不得直接當成簡報效果。功能測試資料全部為合成資料。

    python -B discussion.py --ledger <帳本> --discussion <獨立討論庫> note --account A1 --decision <決策ID> --author Hamilton --kind opinion --message <意見>
    python -B discussion.py --ledger <帳本> --discussion <獨立討論庫> respond --account A1 --reply-to <意見ID>

討論追加保存，不改寫交易。討論不會自動流入交易策略。DOTB 核心變更需
Hamilton 明確核准。跨組討論應在該輪評估完成後進行。

## 2026-12-28 資料盤點

既有 Render 盤前發送紀錄可證明曾發送，尚未找到可核實的歷史原始簡報內容與
實際可用時間。原程式由盤前簡報資料組裝 Flex，現有 sent 檔僅保存日期。
因此歷史 A2/B2 不可作有效有簡報組。未新增 API 請求以重建內容。
現存歷史日線缺逐筆可驗證的 available_at，不能直接作為當時已知的特徵。
需從下一個有原始簡報、可用時間及成交代理證據的交易日起進行前瞻驗證。
本輪的實際結果摘要見 ACTUAL_RESULTS.md。


## 收盤事件政策 v2

正式入口使用 policy_close_v2.CloseMarket。個股與大盤均線一律在完整收盤
資料可取得後判斷，次日開盤代理執行。D7 開盤優先全出。5MA 與大盤均線
以持久化跨越事件管理，重新站回才重置。未成交保留原意圖，重試不重複下單。
個股盈虧使用本輪已實現淨額加剩餘部位扣預估出場成本的淨額。
部分賣出不恢復累計投入額度。大盤防守先於個股加碼。
汰弱留強僅在新訊號通過條件且舊持股相對走弱時提出，實際賣出確認後
才建立新買進意圖。這些主觀判斷屬探索代理，尚未經 Hamilton 驗證。

簡報封存另須 generated_at、version。每日只向 A2/B2 提供原文及可用時間。
同一持股及資金快照的對照只在策略知識仍乾淨時記錄；否則 UNKNOWN。
無法取得可信資料時不宣稱因果效果。

每個交易日結束保存原子檢查點。中斷後以相同輸入、相同參數及
--resume 接續原輸出目錄。輸入雜湊不符或已完成時拒絕執行。
未完成交易日的 SQLite 交易會回滾。完整回放不能覆寫。

報告包含固定數量價格 ±1% 及雙邊不利滑價敏感度，成本重算且檢查現金。
零分母指標為 N/A。持股產業與族群需有可信分類資料，目前標記 UNKNOWN。
benchmark.py 提供獨立記憶體內的固定全訊號五檔基準。此基準遵守同一
成交證據、成本與 D7 規則。無資金限制的單訊號結果需成熟且有證據，
不得與可執行帳戶報酬混用。

