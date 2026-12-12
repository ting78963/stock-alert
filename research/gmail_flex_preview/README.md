# Gmail 即時辨識通知｜僅離線研究
以股票辨識專案現行 LINE FLEX 為唯一版面資料來源。不改 LINE、不送信、不用金鑰、不使用富果 API。郵件為 `multipart/alternative`，含 UTF-8 純文字備援與 HTML 正文。樣本中的股票、籌碼與營收均為測試資料。

## 驗收入口
```sh
python -m unittest -v research.gmail_flex_preview.test_preview
python -m research.gmail_flex_preview.preview ./gmail-local-preview
```
用瀏覽器開啟 `FLEX_vs_Email.html`，左欄是依同一份 LINE FLEX JSON 重繪的參考圖，右欄是待寄的 HTML 正文。ZIP 內含 P1、A、B、C、V 的 HTML 與 MIME `.eml`；地址使用保留的 `example.invalid`。程式沒有 Gmail 呼叫或寄送功能。PNG/PDF 轉圖工具不屬於執行依賴。

## 如何在核准後接入，且不拖慢 LINE
1. 先做實際 Gmail 客戶端驗收（手機、桌機、深色模式、長股名、送達時間），獨立批准才使用測試信箱。
2. 使用單一輕量消費者**唯讀讀取 LINE 已確認的本地回執**，不攔截原本流程、不等待 Gmail 回應、不另外抓行情。P1/A/B/C 直接讀 `line_flex_v3_snapshot`；V 的正式回執目前保存事件，不保存 FLEX JSON，使用相同 `build_vcp_flex` 重繪。歷史 V 回執若缺原始價／突破價等必要欄位，跳過並記原因，不推估。正式啟用時只讀啟用時間後收到的事件，不補寄舊通知。
3. 寄送擬採 Gmail API HTTPS + 最小 `gmail.send` 授權，沿用現有資源，不買新主機；Google 個人帳戶有每日發信限額，不能把免費額度視為保證。External OAuth 專案若維持 Testing，Gmail 範圍的 refresh token 通常七天到期，正式啟用前另行確認授權模式。服務不把憑證、收件地址或信件內容印在日誌。
4. 真正的消費者用自己的小型持久化狀態，記錄事件鍵、送信狀態與退避；一次處理一筆，不全量載入歷史。可明確判定尚未受理的暫時性錯誤才退避重試；傳輸結果不明不盲目重送，標為待確認。Gmail 擁塞可讓 Email 晚到，但不讓 LINE 等待。以單一消費者為目標的隔離實驗已完成；正式回執輪詢、崩潰復原、去重、OAuth 及實際 Gmail 送達尚未部署或驗證。
5. Gmail 會忽略部分 CSS，因此 HTML 用表格欄位與內嵌樣式，不依賴 JavaScript、圖片或遠端字型。字型、換行、圓角、深色模式及 Gmail 內實際顯示仍要實機確認；不能承諾像素完全一致。

官方參考：[HTML 郵件 CSS](https://developers.google.com/workspace/gmail/design/css?hl=zh-tw)、[送信 MIME/API](https://developers.google.com/workspace/gmail/api/guides/sending)、[Gmail 用量限制](https://support.google.com/mail/answer/22839)、[OAuth token 到期](https://developers.google.com/identity/protocols/oauth2)。

## 盤後辨識統計
```sh
python -m unittest -v research.gmail_flex_preview.test_eod_preview
python -m research.gmail_flex_preview.eod_preview ./gmail-eod-preview
```
直接使用現行 F15 的 `flex_messages`，不重建資料或重算統計。既有 LINE 若分頁，Email 預覽沿用同一順序，一頁一封，且只在原本的最後一頁顯示總計。無訊號日不產生郵件，與原 LINE 一致。此分支尚未讀取正式狀態、接排程或寄信。
