# #122 雙時間線治理與同步 v1

## 實際邊界

既有 forward.py 與已封存交易核心保持原樣。research_loop_v1.py 唯讀前瞻帳本，
在獨立目錄追加投影、五交易日反思待辦與心跳。歷史帳本可用 project_v1.py
project 指定 HISTORICAL 投影，不重播。四帳戶分別以 A1/A2/B1/B2 識別。
原始八帳本仍由原交易引擎持有，投影不可反寫。

AI 執行授權及可用的無人值守 runner 尚未確認。待辦標為 BLOCKED，
不產生假對話、不花模型額度。治理 CLI 接受外部經授權的研究產物，
不代表已驗證 Hamilton 身分。預算為本機共同帳本，含每週 4 假設、
每日 2 場每週 10 場、每場 6 則、每週 100000 tokens 的事前預留。
Hamilton 額外場次需授權憑據，仍受 token 上限。執行器須以實際用量核對
預留並拒絕超額，現階段未接 AI 執行器。

## 研究與資訊

governance_cli.py 以時間線及帳戶隔離本機研究庫。hypothesis 登記須附
來源、版本、對照、反證、門檻及連續至少 20 個已核實交易日。
validate 需要雜湊核對的證據文件；前瞻另須事前封存及未見樣本佐證。
僅 E3 PASS 允許產生下一週期晉級紀錄，B 另需 Hamilton 核准。
晉級紀錄不會直接改動交易引擎；部署新策略版本前須另行封存。
I1/I2 分享需滿一個週期，無簡報帳戶不可接收簡報經驗。
證據檔與身分授權需由受信任操作方核實。程式不會把來源字串當作密碼驗證。
討論須先預留，限制訊息數，無產出冷卻 30 日，三輪相同結論亦封存。

## 盤前與行情保存

capture_adapter_v1.capture_delivery 可由既有盤前發送協調器在確認整合後使用。
只保存實際成功送出的 Flex，失敗不重送，錯誤只記類型。需由產生端提供
已核實的 target_of 與來源版本。此候選尚未接至正式發送程序。
evidence_archive_v1.Archive 可在既有日線及大盤落地後追加來源、版本、
實際 available_at；export(cutoff) 只輸出當時可用版本。不得把舊資料日期
填作首次取得時間。尚未連接正式來源，不補造舊簡報或零股證據。

## 雲端契約

dot_contract_v1.sql 是待審查遷移，尚未套用。需由管理員核實並配置專用
publisher、reader_public、reader_brief、hamilton 身分。網站只讀投影，
Hamilton 僅能追加留言；無公開寫入、無帳本更新權限。既有
money_flow_mailbox 與圖表表格不修改。留言佇列接入本機研究知識仍待驗收。
資料契約使用 dot-projection-v1、來源 ID、revision、雙時間戳、SHA-256。
先寫入再讀回比對才 ACK，失敗保留待送；依內容版本去重。

project_v1.py publish 僅在明確指定 --authorize-cloud-write 時執行。
環境配置需使用專用使用者 JWT、公開專案 key 及 HTTPS 專案網址，
不得使用 service-role key 或將任何憑證寫入程式與報告。未配置時不連雲端。
本機角色檢查屬測試能力，正式權限由 Supabase RLS 及身分驗證提供。

## 驗收

新增離線測試由既有 DOT CI 的 test_*.py 探索執行。沒有新增富果、LINE
或 AI 請求。心跳及合成測試不能證明真實成交、簡報已保存或正式前瞻績效。
原始資料不足維持 UNKNOWN。實際整合、雲端權限及 AI runner 各自驗收。
