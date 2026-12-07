# 台美股無盯盤當沖紙上模擬（Phase 1）

本專案依 `spec.md`（v1.1.0）實作「台美股無盯盤當沖規則」的**紙上模擬＋盤後真實行情對帳**系統。系統**永遠是紙上模擬**：不連券商、不下單、程式碼與相依套件清單沒有任何券商下單 SDK；Fugle、Finnhub、Alpaca 只以 `requests` 呼叫唯讀行情 API。

> **排程尚未啟用。** Phase 1 只提供各工作的進入點（CLI）與排程定義（`src/daytrade/scheduler.py`），不會建立 cron、systemd 或任何常駐程式。正式上線排程需另經核准。

## 安裝

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -e .          # 選用；不安裝時以 PYTHONPATH=src 執行
```

需求：Python 3.12 以上、SQLite（內建）。

## 環境變數

複製 `.env.example` 為 `.env` 後填值。程式只讀 `DAYTRADE_` 開頭的變數，且只在變數尚未設定時才從 `.env` 載入；任何輸出、紀錄、資料庫都不會出現 Token 或金鑰。

| 變數 | 說明 |
|---|---|
| `DAYTRADE_TELEGRAM_BOT_TOKEN` | Telegram Bot Token（祕密） |
| `DAYTRADE_TELEGRAM_CHAT_ID` | 既有群組的 `chat_id` |
| `DAYTRADE_TELEGRAM_THREAD_ID` | 本專案專屬主題的 `message_thread_id`；未設定時一律拒絕送出並寫入 `NOTIFY_THREAD_MISSING` 嚴重警示 |
| `DAYTRADE_FUGLE_API_KEY` | Fugle 行情（選用；未設定時台股分 K 改用 yfinance） |
| `DAYTRADE_FINNHUB_API_KEY` | Finnhub 報價、公司基本資料、新聞與財報日（選用；未設定時改用 yfinance 財報日與新聞關鍵字，仍無法判斷就保守排除並警示） |
| `DAYTRADE_ALPACA_API_KEY`／`DAYTRADE_ALPACA_API_SECRET` | Alpaca 行情（選用，只用 `https://data.alpaca.markets` 的免費資料；舊名 `DAYTRADE_ALPACA_API_KEY_ID`／`DAYTRADE_ALPACA_API_SECRET_KEY` 仍相容）。美股盤前量見下方「美股盤前成交量」 |
| `DAYTRADE_DB_PATH` | 資料庫路徑（預設 `data/daytrade.sqlite3`） |
| `DAYTRADE_LOG_DIR` | 本機紀錄目錄（預設 `logs/`） |

### 美股盤前成交量（US-H6）

- 資料來源順序：**Alpaca SIP 全市場資料**（免費方案延遲 15 分鐘，查詢結束時間自動設為「截止時間」與「現在 − 16 分鐘」較早者）→ **Alpaca IEX 即時資料**（只補 SIP 尚未涵蓋的尾段分鐘，同一分鐘不重複計量）→ **yfinance 盤前 1 分 K**（只補價格，其盤前成交量一律為 0，不採計）。SIP 若回 HTTP 403（方案不允許查詢近期 SIP 資料），會自動改用 IEX。
- 「SIP ＋ IEX」合計是全市場盤前量的**下限**：SIP 涵蓋終點早於 09:15（ET）時盤前量偏小，屬保守方向，US-H6 門檻（100,000 股）**不會放寬**。
- 候選的 `features_json` 記錄 `premarket_vol_source`（`sip`／`sip+iex`／`iex`／`none`）、`premarket_vol_covered_until`、`premarket_vol_partial`。
- 警示 `PREMARKET_VOLUME_UNAVAILABLE`：只有 SIP 與 IEX 都沒有成功回應（或只有 yfinance）時才會出現。未設定 Alpaca 金鑰時建議設定金鑰；已設定金鑰時改為提示檢查資料源狀態（可執行 `providers-check`）。SIP／IEX 成功回應但視窗內沒有成交，視為真的 0 股，依 US-H6 排除，不發此警示。
- 警示 `PREMARKET_VOLUME_PARTIAL`（資訊，不推播）：盤前量只累計到某個美東時間（SIP 延遲）時提醒為下限估計。

## CLI

```bash
PY=".venv/bin/python -m daytrade"      # 未安裝套件時：PYTHONPATH=src .venv/bin/python -m daytrade

$PY init-db --start-date 2026-12-07 --status shadow     # 建表、策略參數 v1（台股）／v2（美股）、資金池
$PY bump-target --multiplier 1.02                    # 預覽為既有資料庫新增 +2% 停利版本（不寫入）
$PY bump-target --multiplier 1.02 --apply            # 確認後寫入；自各市場下一個交易日起生效
$PY providers                                           # 資料源與推播設定狀態（不顯示任何金鑰）
$PY providers-check                                     # 連線檢查五個唯讀行情來源
$PY schedule                                            # 列出排程定義與下一次觸發時間（不啟動）

$PY run-job --market TW --job prepare --dry-run         # 盤前選股
$PY run-job --market TW --job lock --dry-run            # 鎖定掛單（已鎖定就不會再改）
$PY run-job --market TW --job notify_pre --dry-run      # 盤前推播預覽
$PY reconcile --market TW --date 2026-12-07 --dry-run   # 盤後對帳、結算、統計
$PY run-job --market TW --job notify_post --dry-run     # 盤後推播預覽
$PY run-job --market ALL --job weekly --dry-run         # 週報預覽

$PY notify --dry-run                                    # 預覽外送匣中所有待送推播
$PY notify --retry-failed                               # 修正設定後重送失敗推播
$PY recompute-from --market TW --date 2026-12-07        # 從某日起重算（先自動備份資料庫）
$PY review --order-id US:2026-12-07:AAA --sell-price 100.00 --reviewer 美股情報員 --note "暫停交易前最後成交價"
$PY replay --days 7 --dry-run                           # 近 7 天真實 1 分 K 回放
```

### dry-run

`--dry-run` 只預覽 Telegram 推播，不向 Telegram 發出任何 HTTP 請求，也不會把推播標成已送出。`chat_id`、`message_thread_id`、Token 一律以 `<已設定（遮蔽）>`／`<未設定>` 顯示；缺少主題 ID 時會顯示 `would_send: false` 與阻斷原因。盤前選股、對帳及回放仍會查詢行情。

### 行情連線檢查

`providers-check` 依序檢查 TWSE 盤後行情、yfinance 台美股 1 分 K、Fugle 當日及歷史 1 分 K、Finnhub 報價與公司基本資料、Alpaca SIP 1 分 K（延遲 15 分鐘，查詢結束時間自動提前 16 分鐘）、Alpaca IEX 1 分 K（即時）和日 K。SIP 若因方案不允許查詢近期資料而被拒，會顯示「無法使用」，盤前量改用 IEX，不算檢查失敗。每列顯示端點簡稱、狀態、筆數、最早及最晚樣本時間與限制說明。未設定金鑰的端點會略過，請求或資料解析失敗時結束碼為 1。休市、尚未公布行情或方案權限可能影響可取得的筆數。

### 回放

`replay --days 7 --dry-run` 以證交所、yfinance 與已啟用的行情來源，把近 7 天每個交易日依序跑完「選股 → 鎖定 → 對帳 → 結算 → 推播預覽」，寫入獨立的測試資料庫 `data/replay/replay-YYYYMMDD.sqlite3`。可在 `replay` 子指令後用 `--db` 指定測試資料庫。歷史盤前資料（美股盤前掃描、當時市值、催化劑新聞）無法完整重建。回放同時跑「引擎檢查模式」（台股 2330、2317、2454；美股 AAPL、MSFT、NVDA，寫入 `...-engine.sqlite3`），用來驗證對帳、成本、複利與推播在真實資料上的運作。啟用 Alpaca 時，摘要會標示資料源狀態（SIP 延遲 15 分鐘＋IEX 即時；盤前量為下限）。摘要輸出到畫面並存成 `replay-output/summary.json`，推播預覽存成 `replay-output/previews.jsonl`。

## 主要規則落實

- 資金：台股 NT$1,000,000、美股 US$30,000，各自獨立每日複利；台股不足 2 檔空手，美股 1 檔半倉（50%）、2 檔各 50%、3 檔各 1/3、0 檔空手。
- 主帳一律保守成本（台股來回 0.40%、美股 0.15%），細算成本（台股手續費 3 折）並列對照。
- 對帳：1 分 K → 5 分 K → 日線保守降級；嚴格穿價；同根分 K 不同時認列買賣；收盤出場用官方收盤價。
- 台股評分完整依 `input-tw-scoring.md`（`strategy_config.params_json` 的 `tw.scoring`，數值以字串存）；啟動時驗證權重和為 1.00。
- 驗證門檻：過關判定只看 P1–P5；P6 左尾比照常計算，但僅供參考（`reference_only: true`）。系統**不設結束日期**，第 20／40／60 個交易日及之後每 20 個交易日為檢查節點，任何判定結果都不會讓系統停止。
- Telegram：每則訊息必帶 `message_thread_id`；美股盤後一律靜音；台北 00:00–07:30 靜音；超過 4,096 字自動分段「（1／2）」；外送匣以 `dedupe_key` 確保只送一次。

## 測試

```bash
.venv/bin/pytest -q
```

測試完全離線（網路連線會被擋下），涵蓋 `spec.md` 第 13.1 節 A1–A25、第 13.2 節 B1–B6、行情連線檢查、回放推播預覽、輸出金鑰遮蔽與繁體中文用語檢查。測試名稱帶案例編號，例如 `test_A05_same_bar_no_buy_and_sell`。

## 目錄

```
src/daytrade/
  cli.py, __main__.py        指令列進入點
  config.py                  策略參數預設值、Decimal 載入、驗證
  env.py                     .env 載入（只填未設定的變數）與遮蔽
  money.py, types.py         Decimal 工具、資料型別
  calendar.py                台股休市日、NYSE 休市與半日市、時區工具
  db/schema.sql, db/store.py 資料表（Cloudflare D1 相容語法）、交易、租約、備份
  providers/                 twse、yf、fugle、finnhub、alpaca、ratelimit、service（備援組合）
  tw/                        升降單位、選股、評分、掛單
  us/                        選股、掛單
  allocation.py              資金切分 w(N)、B_i、R_t
  reconciler.py              對帳撮合引擎（純函式）
  costs.py                   細算與保守成本
  ledger.py                  每日結算、修訂、重算
  stats.py                   統計指標、門檻、提前警示
  alerts.py                  警示與本機紀錄
  notify/                    介面、排版、Telegram、Console、File、外送匣
  jobs.py                    各排程工作（冪等鍵與租約）
  scheduler.py               排程定義（不啟動）
  replay.py                  近 7 天回放
  api/readonly.py            Dashboard 預留的唯讀查詢
tests/                       pytest
```

## 已知限制

- 台股內建休市日清單目前涵蓋 2025–2026 年（2027 年只列元旦），新年度須依證交所公告補齊；也可寫入 `trading_calendar` 資料表覆寫。回放時若證交所當日沒有行情，會自動視為休市。
- 美股選股母體為設定檔中的大型股種子清單；市值、產業取自 yfinance 目前資料，回放歷史日期時不是當時的數值。
- 自算漲跌停價尚未與官方漲跌停價比對（`LIMIT_PRICE_MISMATCH` 尚未實作）。
