# 雙時間線與資料盤點（2026-12-28）

歷史時間線沿用 run_four.py、slot_study.py、benchmark.py，僅在指定新輸出目錄
建立帳本。前瞻時間線使用 forward.py，另建獨立 SQLite。兩者各有
A1/A2/B1/B2 四個邏輯帳本，共八份獨立資金與策略狀態。兩者共用 CloseMarket，
不互相等待或共用學習記憶。歷史結果不作前瞻績效。僅能將明確選取的前輪
學習來源封存後帶入後續新版本。現有正式 Worker、LINE、F15、VCP 均未修改。

forward.py 以現場時鐘讀取 Surface SQLite 的 B 訊號，唯讀且低頻。
決策時間是程式實際處理時間。只能使用決策後且已取得的成交代理。
開盤前未真正封存的簡報不可事後補認。重啟沿用同一意圖與事件鎖。
收盤資料不足時保留 UNKNOWN，缺乏成交證據時保留待處理或未成交。
日曆使用既有凍結的 TWSE 2026 日曆，特殊停市仍需核對。2027 起須提供
有來源、完整性、雜湊及實際可用時間的日曆 JSON，以 --extend-calendar
追加；沒有驗證的日期不運作。

## 資料盤點

盤前 build_market_brief 以既有來源組成 Flex。deliver_premarket_once
在成功發送後僅寫 sent_date，sender 以 retry key 發送。現有 Render
發送紀錄可確認發送，未找到原文及接收時間。不能重建歷史簡報。
F15 的 built_at_taipei 是建檔時間，live_known_time 是辨識快照時間，
均不能取代 LINE received_at。此次核查 61 個 F15 檔，其中 58 個有
建檔及 live_known_time，沒有 received_at。既有日線 7,794 列及大盤
58 列沒有逐列 available_at 或 source_ref。fetch_status 的
last_success_utc 是股票層級，無法直接證明每一根日線的首次可用時間。

Surface 唯讀盤點 288,749 筆逐筆都有 traded/observed，1,569 筆
flow_live_quotes 有 market_at/observed_at。其 payload 為 bid/ask/total
等計數，缺可執行價格、零股別與鎖價證據。flow_raw_quotes 與 minute_proofs
目前為零。逐筆及分鐘量不證明零股成交。D0 與次日開盤均須符合既有
proofs.json 契約，包含來源、股別、可執行股數、停牌及鎖價證據；
前瞻另要求 sequence_complete=true。缺少時不製造成交。

## 最小保存建議，尚未部署

在既有盤前發送協調器成功取得 card 且 sender 確認後，另以 append-only
方式保存當次實際送出 Flex、生成時間、發送確認時間、來源版本與雜湊。
LINE 重試沿用既有 retry key，以日期及雜湊去重；保存失敗明確記錄，
不重送、不增加 API。若需區分分割訊息，保存實際 split 後的 payload。
日線及大盤在既有資料成功落地時，以來源時間、實際取得時間及內容雜湊
記錄版本；不可用資料日期冒充取得時間。報價若來源不提供零股與鎖價證據，
維持 UNKNOWN，不要求新增 API。這些是候選最小改動，正式部署前需另行驗收。

## 執行與限制

先使用既有 FORWARD_SEAL_20261228.json，開盤前建立新的前瞻帳本。
inputs 目錄可提供 bars.json、index.json、briefs.json、proofs.json；
格式沿用 README 的契約。沒有來源時可留空，系統只記錄拒單或 UNKNOWN。
簡報必須在開盤前由前瞻程序實際讀到，事後補檔不會成為當日簡報。

    python -B forward.py --ledger <新前瞻SQLite> --surface-db <唯讀來源> --inputs <資料目錄> --init-2026 --seal <封存JSON>
    python -B forward.py --ledger <前瞻SQLite> --surface-db <唯讀來源> --inputs <資料目錄> --watch

本機輪詢每 30 秒，只讀本機來源，不呼叫外部服務。資料不齊時不能宣稱
完成真實成交或有效簡報比較。下一個證據完整的交易日才可完成端到端驗收。
歷史回放使用新資料及新目錄執行；不重跑已完成的 110 筆訊號。


## 增量歷史

extend_history.py 從既有歷史帳本唯讀備份至新目錄，只處理新增且已收盤的
連續交易日。原帳本保留，拒絕使用前瞻帳本當歷史來源。
12/28 已增量處理 7 筆 B 訊號，A1 有 5 筆未成交候選及 2 筆拒買，
其餘三帳戶各 7 筆未交易。缺乏可成交證據與完整簡報，沒有實際代理成交。
原 110 筆沒有重播。結果保存在本機 dot_four_increment_20261228。
