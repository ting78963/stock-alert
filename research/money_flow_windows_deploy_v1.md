# Surface Pro 7 原生 Windows 試運行（研究機，不是正式 Worker）

硬體：i5-1035G4、8 GB RAM、Windows 11 Home x64、119 GB 內部 SSD、232 GB SDXC。
沿用研究分支，不需要 Docker、WSL、Oracle VM 或新付費服務。

## 安裝前
- 在重置之前備份私人資料；首次登入後確認 Windows Update、電源、磁碟剩餘空間。
- 以一般使用者執行。研究程式及活動 SQLite 庫放在內部 NTFS SSD；
  確認 `%LOCALAPPDATA%\MoneyFlowResearch` ACL 僅授權適當帳戶。
- SDXC 僅保存驗證完成的冷備份副本，不能作主庫。先確認檔案系統、
  可用空間及安全存取；不要自動格式化或刪除任何舊檔。
- 不開防火牆入站、不轉發路由器連接埠、不把 SQLite 或 token 上傳至 GitHub。

## 本機啟動測試
在研究分支根目錄的 PowerShell 執行（需已安裝 Python 3.10 x64 及取得研究程式）：

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\python.exe -m pip install tzdata
.\.venv\Scripts\python.exe research\money_flow_windows_v1.py init
.\.venv\Scripts\python.exe research\money_flow_windows_v1.py backup
.\.venv\Scripts\python.exe research\money_flow_windows_v1.py smoke-serve
```

首次 init 生成私有 read.token；重跑保留 token 和資料，沒有假帳戶。
smoke-serve 僅綁 localhost:8080，提供既有唯讀 API，預設拒絕訊號接收；
它是本機測試服務，不是正式網站，也不是長期 HTTP 生產服務。
不要將 token 或資料內容貼入聊天室。Ctrl+C 停止。
另一個 PowerShell 視窗可用：

```powershell
$root = Join-Path $env:LOCALAPPDATA "MoneyFlowResearch"
$token = (Get-Content (Join-Path $root "read.token") -Raw).Trim()
Invoke-RestMethod -Uri "http://127.0.0.1:8080/signals?day=2026-12-18" -Headers @{Authorization = "Bearer $token"}
Remove-Variable token
```

首次預期空陣列，這不是交易資料。備份存在 backups 下的獨立批次目錄，
含 research.sqlite 和 SHA256。備份總預算預設 5 GiB、最低餘量 1 GiB，
到門檻停止且不刪資料；此為初始測試保護，不是長期容量估算。
還原只寫新路徑，不覆蓋主庫。Windows 不作 POSIX 目錄 fsync；
檔案落盤、完整性檢查、雜湊及獨立目錄發佈仍保留。
完成批次再複製至 SDXC，核對 SHA256；另需異地私有備份。

## 尚未允許的工作
- 正式 Worker 訊號交付、富果真實 API 與 DOT 自動模擬均未啟用。
- 富果 600 RPM 方案不代表剩餘容量已核實；待額度範圍、尖峰、真實逐筆驗證。
- 等實機驗證後再設自動啟動、備份、故障重啟與私有連線。
- 試運行首五個有效交易日獨立標記；不得將事後回補時間冒充原本可用時間。
- 不修改正式 A/B/VCP/F15、不新增實際下單功能。

## 私有檔案交接備援（不開放網路入站）

研究分支提供單筆原始訊號匯出及 Surface 匯入；這是離線驗證的備援，
不是已部署的自動交付。來源須是真正保存的 B 成功事件，或 VCP/F15 成功
交付回執；不得重建歷史卡片。正式 main 尚未接入研究分支的 VCP/F15
回執保存，缺資料標 UNKNOWN，勿當作沒訊號。

在可信來源機以研究分支程式匯出（B 事件使用 B，VCP/F15 回執使用 DELIVERY）：

```powershell
.\.venv\Scripts\python.exe research\money_flow_file_transfer_v1.py export --kind B --source C:\private\original.json --destination C:\private\transfer.json
```

出口只接受既有原始回執，保留原檔，目的需新路徑且使用支援硬連結的本機 NTFS/ext4。
透過私有可信管道傳送完成的 transfer.json；不能放公開網站、GitHub 或聊天。
SHA-256 只核對完整性，不能證明來源身分。
Surface 已 init 後：

```powershell
.\.venv\Scripts\python.exe research\money_flow_file_transfer_v1.py import --source C:\private\transfer.json
```

收到 RECEIPT_IMPORT_ACK 才算該檔成功儲存。重複匯入不重複建立事件與股票日追蹤；
F15/VCP 盤後報告僅歸檔。資料可用時點以實際匯入為準，非歷史訊號時間。
匯入未啟用任何 API、輪詢、網站公開服務或 DOT 決策。

## 自動拉取協議（雲端信箱已配置，身份尚未啟用）
Surface 主動向私有信箱取件，不在家中開放入站服務。
`money_flow_pull_v1.pull_pending` 重用既有回執驗證及 inbox：
每回合最多 20 件（可設定 1–100），每件先寫入 SQLite，再確認雲端收件。
原始卡片的歷史事件時刻與實際匯入時刻分離；失去 ACK 重試不重建事件。
同一回合已確認卻再次收到同一 ID、下載中斷、驗證失敗或 ACK 不一致，都停止回合並保留狀態。
預設不會執行背景程序、呼叫富果或開放入站連線。
後續需選定私有持久信箱、限定寫入端／讀取端權限、端到端 HTTPS、
逾時與重試、保留期限／容量、實機權限與時鐘校準，才得啟用。

## Supabase 私有訊號信箱（已建立，尚未啟用帳號）
獨立 money-flow-research 專案，Tokyo；建立時 Supabase 報價為每月 0 USD。
不得使用勤務表專案。資料表 `public.money_flow_mailbox` 以 canonical JSON 原文保存，
避免 JSONB 的數值格式正規化破壞雜湊。RLS 及欄位權限禁止匿名訪問、修改原訊號、
刪除、由發布者確認收件或由接收者新增訊號；ACK 時刻由資料庫產生。
`money_flow_private.principals` 為明確的 UID 授權清單；目前空白。
需先透過正常 Supabase Auth 管理流程建立獨立發布與收件身分，安全保存憑證，
以管理權限設定對應 UID。不要在聊天、GitHub、程式碼或公開前端放入密碼、
Access Token、Refresh Token 或 Service Role Key。
`money_flow_mailbox_v1.MailboxHTTP` 必須使用指定專案 HTTPS、publishable key、
各自的已驗證使用者 access token 取得函數，禁止 HTTP 重導向、單次回應大小及逾時受限。
`Mailbox.publish` 接原有 Outbox.deliver_once；`Mailbox.fetch` 與
`Mailbox.acknowledge` 接 pull_pending。登入／續期已提供離線驗證版；尚無定時啟動或正式交付。
雲端 SQL 測試使用回滾交易及假身份，不算真實 Auth/HTTPS 端到端驗證。
啟用前需完成有效期、撤銷、容量與僅已確認資料的保留政策，以及實機驗證；
帳號未配置前保持不收發。

### 限權登入及實機一次性收件

使用 Supabase Dashboard Authentication > Users（或正式 Admin API）建立兩個獨立
帳號，UID 必須實際存在，禁止直接寫 auth.users。管理者只在研究專案將各 UID
加入 money_flow_private.principals，分別標記 publisher、consumer。
帳密不放 GitHub、聊天、命令列、日誌或公開網站。正式服務應使用各自受保護
的秘密儲存；Surface 先使用互動密碼提示，不需建立長期 token 檔案。
禁止共享 service-role key。未建立兩個帳號及未驗證權限前不啟用正式傳輸。

Surface 的 consumer 帳號授權完成並初始化後，可設定非秘密設定值
MONEY_FLOW_RELAY_URL、MONEY_FLOW_RELAY_PUBLISHABLE_KEY、MONEY_FLOW_RELAY_UID、
MONEY_FLOW_RELAY_EMAIL，再執行：

```powershell
.\.venv\Scripts\python.exe research\money_flow_relay_once_v1.py --limit 20
```

密碼由隱藏提示輸入。權杖僅在程序記憶體中保存，提前更新；
更新結果不確定或身份不符立即停止，禁止重用可能已輪替的 refresh token。
一次性執行沒有背景服務、富果 API 或實際下單。EMPTY 只證明本次查無待收件，
不代表雙端傳輸驗收。真實測試需確認隔離身份、HTTPS、原文、重送去重、
持久寫入後 ACK、實際可用時間，以及撤銷後不能存取。

### 真實 HTTPS 雙端隔離驗證（一次性）

僅在研究 Supabase 專案、兩個限權身分建立且正式傳輸未啟用時執行。
沿用 consumer 的四個 MONEY_FLOW_RELAY_* 環境變數；另外傳入 publisher UID
及 email（非密碼），以隱藏提示輸入兩個專用密碼。

```powershell
.\.venv\Scripts\python.exe research\money_flow_relay_smoke_v1.py --publisher-uid <UID> --publisher-email <EMAIL>
```

程式先確認沒有其他待收件，再透過真實 Auth/HTTPS 使用保留的測試 ID
F15:00000000-0000-4000-8000-000000000001 交付明確標示 SMOKE ONLY 的假 F15。
只寫臨時 SQLite，無股票追蹤；重送、重複匯入、持久 ACK 皆須一致。
正常 Mailbox.fetch 拒絕匯入此保留 ID。無論成功或失敗，先由專案管理者核對
並清理該精確測試 ID 及 digest，再允許普通收件程序。禁止刪除其他資料。
此驗證不代表 Render 正式環境、長時運行或富果資料驗收。

### Surface 常駐收件（需實機核准）

完成雙帳號驗證並由管理者清除測試列後，使用 consumer 的四個
MONEY_FLOW_RELAY_* 環境變數，執行 configure 並輸入 Surface 專用密碼：

```powershell
.\.venv\Scripts\python.exe research\money_flow_surface_agent_v1.py configure
.\.venv\Scripts\python.exe research\money_flow_surface_agent_v1.py install
```

configure 先查核 HTTPS/帳號，使用 Windows DPAPI 目前使用者範圍加密密碼，
保存於本機 SSD 的 MoneyFlowResearch/relay.profile.json，勿複製到 SDXC 或雲端。
程序使用時會在記憶體解密；同一 Windows 使用者的惡意程式仍可能取得秘密。
install 設定目前使用者登入時啟動的 MoneyFlowResearch-Relay 工作，不需儲存
Windows 密碼或以管理員權限運行；不會自動覆蓋已存在的工作。
登出或關機時不能收件。睡眠/網路中斷期間留待雲端回補，不冒充當時可用資訊。
每 30 秒檢查；每批最多 20 件，滿批 2 秒後續跑，失敗最長退避 5 分鐘；
只有資料庫持久寫入成功後才 ACK。OS 檔案鎖避免並行；正常狀態按回合覆蓋
relay.status.json，無無限增長的日誌或行情 API。登入後檢查：

```powershell
Get-ScheduledTask -TaskName MoneyFlowResearch-Relay
.\.venv\Scripts\python.exe research\money_flow_surface_agent_v1.py status
```

停止使用時 `Stop-ScheduledTask -TaskName MoneyFlowResearch-Relay` 並
`Disable-ScheduledTask -TaskName MoneyFlowResearch-Relay`；保持 SQLite、憑證與
原始訊號不變。停用後才可重新 configure。自動備份、電源防睡眠、
正式 Render 發布、富果資料收集與 DOT 策略均尚未啟用。
