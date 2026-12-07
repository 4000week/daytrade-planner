# CHANGELOG

## 2026-12-08（spec v1.2.6 / operations-spec v1.0.4）台股盤前資料備援補強

- 台股盤前必要資料取不到時：有上限的退避重試（每個資料集最多 3 次，總預算 600 秒或到台北 08:50），仍失敗才依規則沿用成功快照並發 `DATA_STALE_SNAPSHOT`，否則當日空手並發 `DATA_MISSING_DAILY`。
- **處置股名單不沿用快照**（使用者 2026-12-08 定案）：取不到就當日空手並發嚴重警示；注意股、除權息本來就不沿用；只有日線與當沖標的名單（限前一交易日）可沿用。
- **快照排序**：`RawCache.get_latest` 先依 `as_of` 再依 `fetched_at`；只在符合沿用規則的快照中挑，同日快照不會遮住前一交易日快照。
- **資料集子預算**：總預算內依權重 4:2:2:2:2 分配，一項逾時不會把整份預算用光。
- **警示原因**：預算用完（含預算為 0）時，`DATA_MISSING_DAILY` 訊息寫明原因（例如「已到 08:50 截止時間」）。
- 合併 `origin/main`（b4afd60）：保留 `target_multiplier` 與 `bump-target`（spec v1.2.4–v1.2.5、ops-spec v1.0.2–v1.0.3）。
- 新增測試 `tests/test_premarket_hardening.py`。

## 2026-12-08（spec v1.2.5）`bump-target`

- 新增 CLI `daytrade bump-target`，對既有資料庫套用 +2% 停利（預設預覽，需 `--apply`）。

## 2026-12-08（spec v1.2.4）停利改為 +2%

- 紙上模擬停利由 +1% 改為 +2%。
