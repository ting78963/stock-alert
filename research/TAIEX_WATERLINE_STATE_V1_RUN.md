# 大盤持股水位狀態版：Render 唯讀核對

本機不持有 Render 的 `/var/data/stock-alert/market_data/taiex_daily.json`，因此不可在本機宣稱最新實際水位或最近 20 日變化。以下命令只 fetch 研究分支程式到 `/tmp`，再唯讀讀取現有 TAIEX JSON；不呼叫 Fugle、不寫入持久磁碟、不送 LINE。

```sh
cd /opt/render/project/src
git fetch --no-tags origin refs/heads/codex/taiex-waterline-stateful-v1
git show FETCH_HEAD:taiex_waterline_state_v1.py > /tmp/taiex_waterline_state_v1.py
PYTHONPATH=/opt/render/project/src python /tmp/taiex_waterline_state_v1.py \
  --input /var/data/stock-alert/market_data/taiex_daily.json \
  --as-of "$(TZ=Asia/Taipei date +%F)" \
  --recent 20
```

輸出包含輸入 SHA256、`covered_through`、資料日期範圍、初始水位日期、最新已完成交易日的最終持股/現金比例，以及最近 20 個輸入交易觀測日的水位與調整原因。若輸入 schema 不符、日線/週線歷史不足或最新資料缺失，結果會是待確認，不會產生新的調整。

## 首次初始化與恢復

- 不新增持久化檔案。每次盤前從既有 TAIEX 歷史 JSON 確定性重播，重啟後會得到相同結果；重複讀取同一交易日不會累加確認日。
- 初始水位定義為保留歷史中，日 MA5/10/20/100 與已完成週 MA20 都可計算且收盤不等於任一均線的第一個交易日，以當日基準表直接初始化；之後才依規則確認調整。
- 若第一個可用樣本收盤恰等於均線，因沒有原有側別可沿用，保持待確認，直到取得可判定初始側別的有效日。這避免替使用者猜測初始均線方向。
- 既有 TAIEX store 目前保留 105 週；若首次啟用的實際建議需要沿用 105 週起點之前的水位，現有資料無法還原，需先以 Shell 核對結果及投資人當前水位另行決策。本功能不寫入或覆蓋任何狀態。

## 本輪邊界

此命令只驗證 Render 上實際數字，不是部署步驟。最新水位與最近 20 日的真實結果仍待持久磁碟唯讀執行後才能回報。
