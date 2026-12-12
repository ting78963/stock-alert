# Gmail 通知整合：隔離驗收分支

- P1/A/B/C 只讀 LINE 已確認的正式收據及原樣保存的 FLEX；獨立 V 使用 LINE 同一個產卡函式與成功收據。F15 必須等全部頁面 LINE 成功寫入 registry，直接讀既有報告，按照原本三欄與分頁產出相同的卡片。不重新跑 F15 或呼叫 Fugle。Email 附十項結果欄位，沒資料顯示 —；從環境變數指定的固定 Gmail 帳號寄給自己，沒有 CC、BCC、附件或完整事件 JSON。
- 正式 Worker 入口只在明確開啟時啟動獨立背景執行緒。它不加入 A/B 佇列、不持有 LINE 鎖、不由 LINE 發送程序呼叫；每輪最多四封，網路逾時八秒。關閉時不匯入 Gmail 模組，不建立 Gmail 檔案。
- 以獨立持久 SQLite 及單一程序鎖防重，訊號以日期／股票／等級／辨識分鐘為識別，盤後以日期／頁碼為識別。初次啟用在持久台帳記錄實際起點；就算配置了一個較早日期，也不補寄歷史。只看台北當天及前一天，且 LINE 成功時間不得超過 36 小時。既有已記錄的辨識時間也必須不早於啟用點。長時間停機超過範圍不補寄。
- 明確被拒絕的 401/429 可退避重試，至多五次。送出前先寫入持久台帳。重啟發現處於 sending、或遇到 POST 逾時、5xx、回應不完整，一律記為 uncertain，避免同一封被寄出兩次。Google Gmail send API 不是可保證 exactly-once 的 API；這種情況須先人工核對 Gmail 寄件備份與台帳，不主動重寄。Sent 代表 API 回傳郵件 ID，不代表對方已閱讀或一定進入收件匣。
- 使用既有 Worker、磁碟及 Python 標準函式庫；不新增執行個體、第三方服務、行情 API 或背景排程。不要上傳任何私有行情、OAuth 憑證或真正的郵件 MIME 到 GitHub。

## 上線前的剩餘驗收（本分支不執行）

1. 從自己的 Google Cloud 專案啟用 Gmail API。OAuth 同意畫面必須確認 **In production**（不是 Testing）；個人用途是否適用豁免／警示、授權帳號資格，依該專案實際畫面查核。只以 `gmail.send`、offline access 授權固定寄件帳號。不要沿用 Testing 階段的 refresh token，也不要透過聊天或 GitHub 傳送憑證。
2. 透過私密的環境變數設定 `GMAIL_MAILBOX`、`GMAIL_CLIENT_ID`、`GMAIL_CLIENT_SECRET`、`GMAIL_REFRESH_TOKEN`，保持 `GMAIL_NOTIFICATIONS_ENABLED=0`。在隔離環境先驗證真實 token refresh，再用固定帳號完成一封已核准的 Gmail **API** 測試；先前透過 Gmail 網頁寄的信只證明收件／版面。確認 OAuth 權限和發布狀態，並對持久磁碟及完整 Worker 資源餘裕做最終核對。建議留一個超過七天的 refresh 複驗，確認沒有誤用 Testing token。正常無需每幾天登入；撤銷、改密碼或長期未使用等仍可能要求重新授權。
3. 正式啟用須另外批准。在確認與現有 LINE 資料使用同一個 `PRODUCTION_STATE_DIR`、持久磁碟掛在 `/var/data` 後，設定含時區的 `GMAIL_START_AFTER` 及開關。回退只關 Gmail 開關，保留台帳；不要刪台帳後以舊時間重啟。沒有設定或持久磁碟無法辨認時，Gmail 不啟動，LINE 維持原流程。

官方：[OAuth refresh token 失效與 Testing 七天限制](https://developers.google.com/identity/protocols/oauth2#expiration) · [Gmail send API](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/send) · [OAuth 個人用途政策](https://developers.google.com/identity/protocols/oauth2/policies)。

## 離線重現

`python -m unittest -q research.gmail_notifications.test_integration research.gmail_flex_preview.test_recognition_banner research.gmail_flex_preview.test_eod_recognition_times research.gmail_flex_preview.test_eod_preview research.gmail_flex_preview.test_preview tests.test_f15_zero_signal_restart`

使用既有 requirements 的環境，`python -m research.gmail_notifications.benchmark fixture <新暫存目錄> 30 24` 建立合成已發送收據，接著 `python -m research.gmail_notifications.benchmark run <同一目錄> 30`。每次重測要新暫存目錄或刪除該次的合成測試台帳。基準載入原 Worker 入口但不啟動市場交易流程；報告 Gmail 路徑前後 RSS/PSS，API 回應全為 stub，非 Render 全系統容量驗收。
