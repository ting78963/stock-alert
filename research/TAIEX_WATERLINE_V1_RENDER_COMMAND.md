# Render Shell 執行指令

這只讀取既有 TAIEX JSON，並把研究輸出寫到 `/tmp/taiex_waterline_v1/`；不呼叫行情 API、不改正式檔案或資料。

```sh
cd /opt/render/project/src
git fetch --no-tags origin refs/heads/research/taiex-waterline-v1
git show FETCH_HEAD:research/taiex_waterline_research_v1.py > /tmp/taiex_waterline_research_v1.py
python /tmp/taiex_waterline_research_v1.py \
  --input /var/data/stock-alert/market_data/taiex_daily.json \
  --output /tmp/taiex_waterline_v1
cat /tmp/taiex_waterline_v1/REPORT.txt
cat /tmp/taiex_waterline_v1/regime_combinations.csv
cat /tmp/taiex_waterline_v1/regime_horizons.csv
cat /tmp/taiex_waterline_v1/crossing_summary.csv
```

Shell checkout 必須可唯讀 fetch GitHub 研究分支。若 fetch 權限或連線失敗，停止並以已審核的研究程式檔案方式提供，不要改 Render 設定或部署。`/tmp` 可能在程序/服務重啟後清除；要保留研究產物時，先由操作者在 Render Shell 下載到本機，不要改寫持久磁碟來源。

完整逐事件另存於 `crossing_events.csv`；終端 JSON 摘要包含資料列數、涵蓋日期、SHA256 及設限統計。需要列出逐事件時再執行 `cat /tmp/taiex_waterline_v1/crossing_events.csv`。

