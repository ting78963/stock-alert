# E′ 資金趨勢研究

獨立離線研究，版本 `eprime-1.0`。不連網、不寫入來源 SQLite、不呼叫行情或 LINE。正式 B、Frozen Early、Surface 收集器及 F15 快照保持原樣。

## 文法

以同一五分鐘完成點觀察股價、特大單、大單、中單、小單。首個有效點作固定錨點，之後以相鄰值的符號判定推動。方向取相對錨點的歷史位移。相同方向連續變動屬同一推動區段，平坦或反向使該區段停頓。曾有同方向推動、經停頓後再次推動，才記再推動。此區段突破前一次同方向區段極值時記局部突破，突破此前當日已知極值時另記全域突破。兩者各在真正跨越的觀測點記錄一次。

持續單向推動可以維持 pushing，無再推動時不宣稱突破文法已確認。缺口切斷區段配對，缺口後無法確定全日極值，故全域狀態維持不確定。相同觀測點的事件不排序。所有比較保留方向及尺度，無投票、分數或額外門檻。

## 時點與資料限制

`causal` 僅使用五分鐘完成點之前已取得的資料。股價若使用盤中報價，標為 sampled_price，保留來源市場時間與取得時間，代表該窗最後已知報價，並非保證的五分鐘收盤。四級資金必須有當時可用的覆蓋證據。

`reconstructed` 沿用現有 XQ 投影與盤後對帳，僅供描述。資料可用時間採投影的整體對帳時間上界。這些事件不可視為當時可執行的決策。XQ 投影是逐筆成交分類，方向來自既有報價判別，官方內外盤僅有累計快照。交易委託身分及逐筆官方方向無法確認。

現有資料沒有獨立逐分鐘 coverage proof。無成交觀測與買賣抵銷分開標記，`no_observed_trades` 不代表已獨立證實零成交。缺口與不可判定範圍列於 gaps.json。既有 XQ 投影截止於 13:25，最後五分鐘不補值。

## 輸出

每股 manifest 記錄來源指紋、分類程式雜湊與對帳時間。來源或程式變更時須指定新的輸出目錄，保留舊版結果。兩種模式各保存 observations、states、events、relations、event_order、activity、gaps、metrics 及五組走勢 SVG。事件先後僅比較相同類型、方向與尺度的首次已觀測事件。相同五分鐘點不判定先後。

原始資料仍存於既有 Surface SQLite 及每日 stage-control.sqlite。指紋可偵測來源變化，無法代替原始資料備份。請依既有備份政策保留這兩份來源及分類程式版本。歷史缺少的證據保留 UNKNOWN。

## 重播

使用具有既有 XQ 相依套件的 Python 環境。以下路徑依 Surface 安裝位置調整。

```powershell
$python = "$HOME\money-flow-research\.venv\Scripts\python.exe"
& $python -B -m unittest discover -s research\trend_eprime_20261223 -v
& $python -B research\trend_eprime_20261223\run_replay.py `
  --db "$HOME\AppData\Local\MoneyFlowResearch\research.sqlite" `
  --source "$HOME\money-flow-surface-pilot\research" `
  --day 2026-12-23 --symbols 6112 5388 5203 2006 6183 6588 6148 `
  --out research\trend_eprime_20261223\results
```

研究比較描述結構忠實度。翻轉次數、確認延遲、缺口比例及尺度分歧均不代表預測準確率。

## 既有資產核對

- stock-alert main 的 B、Frozen Early、trend_engine.py 與 GitHub 檔案雜湊一致。正式 Frozen Early 使用 A2 與首次成立停止，E′ 保留核心概念並依本次規格持續觀察。
- research/money-flow-v1 的 money_flow_v1.py 與 GitHub 雜湊一致。既有 Trend 使用雙五分鐘窗及比例條件，本研究保留其資料型別與因果思路，採本次指定的無額外門檻文法。
- PR #117 是 Surface 收集與發布分離的候選修補。現行 XQ 分類直接呼叫 Surface 的 money_flow_xq_v1.py；原始成交、16 分桶、官方內外盤快照均從既有檔案讀取。
- 既有 money_flow_dot_v1、money_flow_dot_round_v1 提供時點截面與研究帳本，未另建研究資料庫。F15 trajectory store 與 #102 的凍結前瞻口徑保持獨立。
- #107 比較進場時點，#108 描述早期轉弱，#109 稽核籌碼時點覆蓋。上述結果不作 E′ 預測效益證據。
