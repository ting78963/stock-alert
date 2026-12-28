# 12/29 前瞻資料與留言接線

- DOT 投影排程每五分鐘讀取 Hamilton 專用 inbox。收到後先寫入獨立、僅追加的
  `hamilton-received-v1.sqlite3`，再經既有 outbox 發布 ACK。ACK 表示已保存，
  不表示 DOT 已回答或策略已核准。原文不廣播給無簡報帳戶。
- HW 以 BRIEF reader 查 `dot_projection_v1` 的 FORWARD discussion 事件，
  `body.payload.kind=HAMILTON_ACK_V1`，以 `inbox_id` 對應留言 UUID。
  只使用 Hamilton 身分新增 inbox；不可使用 publisher 身分代寫。
- `record_delivery` 供已授權的發送端在成功後保存原始卡片及實際時鐘。
  尚未接入正式發送程序，不能將舊 sent_date 當原文或發送時間。
- `market_capture_v1.capture` 可封存既有本機日線／大盤快照，
  保留來源、檔案雜湊、版本與本機實際取得時間。來源自身可用時間另存，
  無法證實時不回填。由受信任來源接線後，使用 `export_inputs` 原子更新
  bars/index/briefs；不改寫 proofs。尚未設定每日來源或正式發送端接線。
- 零股成交證據仍須由可核實的來源提供。普通逐筆成交不等於零股可成交，
  缺證據維持 UNKNOWN。
- 目前沒有已確認的無人值守 AI runner／模型授權。反思佇列維持 BLOCKED，
  不生成假討論。預算上限不等於模型額度授權。
