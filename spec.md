# 台美股無盯盤當沖紙上模擬：程式需求規劃（spec.md）

- **文件版本**：v1.2.6（Phase 1 實作版；已納入 2026-12-01 使用者確認的決策 D1–D8 與台股評分係數定稿，見 `plan.md` 第 8 章）
- **修訂紀錄**：v1.0.0 初稿（已經支語警察審查）→ v1.1.0 納入 D1–D7 → v1.2.0 納入 D8（取消過關線 P6、改為無限期持續執行）與 `input-tw-scoring.md` 台股評分函式細部係數（第 5.1.2、5.1.3、13.1、14.3、15 章）→ v1.2.1（2026-12-02）美股盤前量資料來源改為 Alpaca SIP（延遲 15 分鐘）＋IEX 補尾段，盤前量為下限估計，並區分「無法取得」警示的兩種情況（第 3.5、6.1.1 節）；不改任何策略參數 → v1.2.3（2026-12-04）台股 1 分 K 完整度判定方式於 2026-12-04 改為依官方成交量對帳（取代 260 根門檻），DATA_MISSING_1M_STREAK 改以同一檔股票計算；12/03、12/04 已依新規則重新對帳（第 7.4 節）；不改任何策略參數 → v1.2.4（2026-12-08）紙上模擬停利由 +1% 改為 +2%（台股、美股 `target_multiplier` 由 1.01 改為 1.02）；買價、停損（仍不設盤中停損）、部位與排程不變。既有資料庫的 `strategy_config` 列仍為 1.01，需另開新版本後才生效。 → v1.2.5（2026-12-08）新增 CLI `bump-target`：對既有資料庫為台股、美股各寫入一筆新的 `strategy_config`（只改 `target_multiplier` 為 1.02，其餘參數沿用現行版本），`effective_from` 為執行當下各市場日曆的下一個交易日；預設只預覽，需 `--apply` 才寫入，重複執行不會新增重複版本。已鎖定掛單與歷史成交不會被改寫。盤前推播必須帶入當日設定的 `target_multiplier`，不得預設 +2%。 → v1.2.6（2026-12-08）台股盤前必要資料取不到時，先依第 5.1.1 節做有上限的退避重試；仍失敗則在規則允許時改用成功快照並發嚴重警示，沒有可用快照才空手；重試受 600 秒時間預算限制，名單快照僅限前一交易日、注意股與除權息不沿用快照；不改任何策略參數
- **建立日期**：2026-12-01（Asia/Taipei）
- **撰寫**：Engineering Lead
- **輸入來源**：`input-feasibility.md`、`input-tw-rules.md`、`input-us-rules.md`、`input-tw-scoring.md`
- **姊妹文件**：`plan.md`（目標、分工、驗證門檻、路線圖）
- **操作規格**：實際從觸發到推播的流程、分工與例外處理見 `docs/operations-spec.md`。
- **本階段狀態**：Phase 1 實作中（私有 repo `4000week/daytrade-planner`）；不接券商下單 API、不啟用正式排程、不發真推播、不動原有台／美股波段排程。

---

## 目錄

1. 範圍與設計原則
2. 名詞與狀態定義
3. 系統架構
4. 資金池與複利規則（兩市場共通）
5. 台股交易規則
6. 美股交易規則
7. 盤後對帳撮合規格
8. 交易成本公式
9. 排程規格
10. 推播訊息規格與 Notifier 介面
11. 資料模型（SQLite／Cloudflare D1 schema）
12. Web Dashboard 預留 API 邊界
13. 驗收條件
14. 非功能需求
15. 策略參數總表（`strategy_config`）
16. 已知限制與尚待確認事項

---

## 1. 範圍與設計原則

### 1.1 系統要做的事

1. 每個交易日盤前，依規則替台股、美股各挑 0–3 檔標的：台股少於 2 檔即空手；美股 0 檔空手、1 檔時半倉（單檔上限為期初淨值 50%）（定案 D1）。
2. 計算並**鎖定**每檔的限價買價、+2% 目標賣價與整股數量，寫入帳本後不可再改。
3. 推播盤前掛單建議表。
4. 盤後取得真實 1 分 K 與官方收盤價，依保守撮合規則判定成交、停利或收盤出場。
5. 計算稅費與滑價、更新資金池淨值（每日複利），推播盤後成交明細與累計報表。
6. 累積驗證門檻所需統計，供各檢查節點判定；系統**無限期持續執行**，不設固定結束期限，判定結果不會讓系統自動停止（定案 D8）。

### 1.2 系統絕對不做的事

- 不下單、不連券商、不持有任何券商憑證。
- 不在盤中做任何判斷或改單（盤中不盯盤）。
- 不留倉：每筆已成交部位當日一定結案。
- 不讀寫原有台／美股波段排程的資料庫與設定；Telegram 只發到既有群組中本專案專屬的主題，不在其他主題發言、不讀取群組訊息（定案 D5）。

### 1.3 設計原則

| 原則 | 說明 |
|---|---|
| 保守優先 | 任何無法確定先後順序或成交與否的情況，一律選對策略**最不利**的判定 |
| 不偷看未來 | 盤前計算只能使用鎖定時點以前可取得的資料；對帳只能使用當日真實行情 |
| 純函式核心 | 選股、價位、撮合、成本、複利都寫成無副作用的純函式，方便單元測試與重算 |
| 介面可抽換 | 資料源、推播、儲存層都透過介面存取，不綁定單一供應商 |
| 冪等與可重算 | 每個排程工作重複執行結果一致；過去日期可用保存的原始行情完整重算 |
| 設定版本化 | 所有參數放在 `strategy_config`，有版本號；每筆紀錄都標記使用的版本 |

---

## 2. 名詞與狀態定義

### 2.1 名詞

| 名詞 | 定義 |
|---|---|
| 市場 `market` | `TW`（台股）或 `US`（美股） |
| 交易日 `trade_date` | 該市場當地日期（台股以 `Asia/Taipei`，美股以 `America/New_York`），格式 `YYYY-MM-DD` |
| 資金池 `pool` | 每個市場一條，彼此獨立、不互相調撥、不換匯 |
| 期初淨值 `E_{t-1}` | 前一個已結算交易日的期末淨值；第一天為起始本金 |
| 期末淨值 `E_t` | `E_{t-1}` ＋ 當日所有標的淨損益總和 |
| 掛單 `order` | 盤前鎖定的一組「買價、目標賣價、數量」 |
| 成交 `fill` | 對帳後的模擬成交結果（一筆掛單對應一筆對帳結果） |
| 分 K | 1 分鐘 K 線；時間標記一律正規化為**該根 K 棒的起始時間**（例如 `09:31` 代表 09:31:00–09:31:59） |
| 嚴格穿價 | 買單需 `L_k < 買價`、賣單需 `H_k > 賣價` 才算成交；只剛好碰到不算 |

### 2.2 對帳結果狀態（`fill_status`）

| 狀態 | 意義 | 適用市場 |
|---|---|---|
| `NO_FILL` | 買單全天未成交，損益 0、成本 0 | 兩者 |
| `TAKE_PROFIT` | 買進後於之後的分 K 嚴格穿過目標賣價 | 兩者 |
| `CLOSE_OUT` | 買進後未觸停利，以官方收盤價強制平倉（美股輸入檔稱 `MOC_CLOSE`，本系統統一名稱，美股顯示時可標 MOC） | 兩者 |
| `SKIPPED_ZERO_QTY` | 預算買不起 1 張（台股）或 1 股（美股），不掛單 | 兩者 |
| `PENDING_REVIEW` | 停牌等異常，暫不入帳，待人工覆核 | 兩者 |

### 2.3 對帳旗標（`flags`，可多選）

| 旗標 | 意義 |
|---|---|
| `FALLBACK_5M` | 缺 1 分 K，改用 5 分 K 對帳 |
| `FALLBACK_DAILY` | 缺分 K，只用官方日線保守判定 |
| `AMBIGUOUS_CONSERVATIVE` | 日線無法判斷先後，保守改判為收盤出場 |
| `LIMIT_DOWN_LOCK` | 台股收盤價等於跌停價（實盤可能無法平倉） |
| `TARGET_AT_LIMIT_UP` | 台股目標賣價被漲停價截斷 |
| `HALT_ANOMALY` | 美股（或台股暫停交易）收盤時處於停牌、無收盤價 |
| `CLOSE_MISMATCH` | 分 K 最後收盤與官方收盤價差異超過門檻 |
| `DATA_REVISED` | 重新對帳時原始行情與前次不同 |

---

## 3. 系統架構

### 3.1 架構總覽

```mermaid
flowchart TB
  subgraph SCHED["排程器（時區感知）"]
    TWJ["台股工作<br/>Asia/Taipei"]
    USJ["美股工作<br/>America/New_York"]
  end

  subgraph CORE["核心引擎（純函式）"]
    SEL["選股模組"]
    PRICE["掛單價位與整股切分"]
    REC["盤後對帳撮合引擎"]
    COST["成本計算"]
    LEDGER["複利結算"]
    STATS["策略統計與門檻"]
  end

  subgraph DATA["資料介接層（可抽換）"]
    TWSRC["台股：證交所 OpenAPI／Fugle／yfinance／FinMind"]
    USSRC["美股：yfinance／Finnhub／Alpaca<br/>（Polygon 於 Phase 2 第 20 個交易日評估）"]
    CAL["交易日曆（休市、半日市）"]
  end

  DB[("帳本資料庫<br/>SQLite（Cloudflare D1 相容）")]
  RAW[("原始行情保存<br/>分 K 快照")]
  NOTI["Notifier 介面<br/>Telegram 既有群組專屬主題（預設）／Console／未來其他"]
  API["唯讀 API（Phase 3 預留）"]

  TWJ --> SEL
  USJ --> SEL
  SEL --> PRICE --> DB
  TWJ --> REC
  USJ --> REC
  TWSRC --> SEL
  USSRC --> SEL
  CAL --> SCHED
  TWSRC --> RAW
  USSRC --> RAW
  RAW --> REC --> COST --> LEDGER --> DB
  LEDGER --> STATS --> DB
  DB --> NOTI
  DB --> API
```

### 3.2 模組職責

| 模組 | 輸入 | 輸出 | 備註 |
|---|---|---|---|
| 交易日曆 `calendar` | 市場、日期 | 是否交易日、是否半日市、開收盤時間 | 台股依證交所休市日公告；美股依 NYSE 交易曆 |
| 資料介接 `providers` | 代號、日期、區間 | 正規化後的日線、分 K、盤前報價、名單、新聞 | 每個供應商一個轉接器，統一輸出格式 |
| 選股 `screener` | 候選資料、`strategy_config` | 候選池（含分數與排除原因）、入選清單 | 每檔候選都留紀錄，方便事後檢討 |
| 掛單計算 `order_builder` | 入選清單、期初淨值 | 買價、目標賣價、數量、預算 | 鎖定後不可改 |
| 對帳引擎 `reconciler` | 掛單、分 K、官方日線 | `fill_status`、成交價、成交時間、旗標、MAE／MFE | 本系統最核心的模組 |
| 成本 `cost_model` | 成交結果、成本參數 | 細算成本、保守成本 | 兩者都保存 |
| 結算 `ledger` | 當日所有成交結果 | 期末淨值、閒置現金 | 寫入 `pool_daily` |
| 統計 `stats` | 帳本歷史 | 勝率、獲利因子、MDD、左尾指標（僅供參考）、門檻判定 | 寫入 `strategy_stats_daily` |
| 推播 `notifier` | 訊息物件 | 送出結果 | 經 `notification_outbox` 送出，確保不重複 |
| 監控 `alerts` | 工作結果、資料品質 | 警示事件 | 寫入 `alert` 並推播 |

### 3.3 執行環境（定案 D4）

| 事項 | Phase 1 定案 | 理由 |
|---|---|---|
| 執行位置 | **現有主機**，常駐一個 Python 行程，由系統服務管理工具負責開機自動啟動與異常重啟 | 使用者 2026-12-01 定案；不需新增雲端資源 |
| 語言 | Python 3.12 以上 | `yfinance`、FinMind、Fugle 都有成熟的 Python 套件 |
| 資料庫 | **SQLite 單一檔案**（例如 `<專案目錄>/data/daytrade.sqlite3`），開啟 WAL 模式；只使用 SQLite 與 Cloudflare D1 共同支援的語法 | 單機穩定、好備份；Phase 3 若搬到 Cloudflare D1 不需改 schema |
| 排程 | 行程內的時區感知排程器（例如 APScheduler，每個工作指定 `timezone`）；台股工作綁 `Asia/Taipei`、美股工作綁 `America/New_York` | 美股自動處理夏令／冬令 |
| 部署隔離 | 與原有波段系統**不同目錄、不同資料庫檔、不同排程名稱**（一律 `daytrade-` 開頭） | 硬邊界：不動原有排程 |
| 祕密資訊 | Telegram Bot Token、Fugle／Finnhub／Alpaca 金鑰只放環境變數（第 10.5 節），不寫進設定檔與資料庫 | 安全 |
| Cloudflare | **Phase 1、Phase 2 不使用**；Phase 3 才評估是否搬到 Workers＋Cloudflare D1 | 定案 D4 |

> Phase 3 評估搬到 Cloudflare Workers 時須注意：Cron Triggers 以 UTC 設定，必須改成「固定頻率喚醒＋程式內換算市場時區」的做法，不可寫死 UTC 時間，否則夏令／冬令切換會錯。

### 3.4 每日資料流（以單一市場為例）

```mermaid
sequenceDiagram
  participant S as 排程器
  participant P as 資料介接
  participant E as 核心引擎
  participant D as 帳本資料庫
  participant N as Notifier

  S->>P: 盤前：抓前日日線、名單、盤前報價
  P->>E: 正規化資料
  E->>D: 寫入候選池與分數
  S->>E: 鎖定時點：計算掛單
  E->>D: 寫入掛單（locked）
  D->>N: 盤前掛單建議表
  Note over S: 盤中不做任何事
  S->>P: 盤後：抓 1 分 K 與官方收盤價
  P->>D: 原始行情存檔
  E->>E: 對帳撮合、成本、複利結算、統計
  E->>D: 寫入成交明細、期末淨值、統計
  D->>N: 盤後成交明細＋累計報表
```

### 3.5 資料源規劃與升級評估（定案 D7）

| 市場 | 用途 | Phase 1／Phase 2 採用 | 備援 |
|---|---|---|---|
| 台股 | 盤前選股、官方日線、當沖名單、法人、處置／注意股 | 證交所 OpenAPI／盤後 JSON（免費） | FinMind |
| 台股 | 盤後 1 分 K | Fugle MarketData API（免費方案） | `yfinance`（`XXXX.TW`，近 7 天 1 分 K） |
| 美股 | 盤前選股、盤前報價、盤後 1 分 K | `yfinance`（免費） | Alpaca Basic（IEX 價格） |
| 美股 | 盤前成交量（US-H6） | Alpaca Basic：SIP 全市場資料（延遲 15 分鐘）＋IEX 即時資料補尾段 | `yfinance` 盤前 1 分 K（只補價格，成交量視為未知） |
| 美股 | 催化劑（新聞、財報日曆） | Finnhub Free Tier | — |
| 美股 | 官方收盤價交叉核對 | Alpaca Basic | Polygon 免費方案 |
| 美股 | 進階 1 分 K 與官方收盤（付費，約 USD 29／月） | **暫不採用** | Phase 2 第 20 個交易日評估 |

**美股盤前成交量資料來源與備援順序**（不改 US-H6 門檻，只規範資料怎麼取）：

1. **Alpaca SIP（全市場，延遲 15 分鐘）**：免費方案只能查詢結束時間早於「現在 − 15 分鐘」的 SIP 資料，程式把查詢結束時間設為 `min(截止時間, 現在 UTC 時間 − 16 分鐘)`；查得太新時 Alpaca 回 HTTP 403（不允許查詢近期 SIP 資料），此時不讓整檔失敗，改由 IEX 補上。
2. **Alpaca IEX（即時但稀疏）**：只補 SIP 尚未涵蓋的尾段分鐘（SIP 涵蓋終點之後），同一分鐘不重複計量。IEX 只占全市場成交量的一小部分。
3. **`yfinance` 盤前 1 分 K**：只補價格；其盤前成交量一律為 0，不採計。
4. 同一分鐘的優先順序：SIP > IEX > `yfinance`。

- 「SIP ＋ IEX」合計是全市場盤前量的**下限**，屬保守方向；SIP 涵蓋終點早於 09:15 時，盤前量會偏小，**不會因此放寬門檻**。
- 每檔候選的 `features_json` 記錄 `premarket_vol_source`（`sip`／`sip+iex`／`iex`／`none`）、`premarket_vol_covered_until`（全市場資料涵蓋終點；只有 IEX 時為 IEX 查詢終點）與 `premarket_vol_partial`（涵蓋終點早於 09:15 時為 true）。
- **無法取得**的定義：SIP 與 IEX 都沒有成功回應（`none`，含未設定 Alpaca 金鑰而只有 `yfinance`）。SIP 或 IEX 成功回應但視窗內沒有成交，視為真的 0 股（依 US-H6 排除，不算無法取得）。
- 警示：
  - `PREMARKET_VOLUME_UNAVAILABLE`（注意）：未設定 Alpaca 金鑰時建議設定金鑰；已設定金鑰但 SIP 與 IEX 皆回報為 0 或請求失敗時，提示檢查資料源狀態，不再要求設定金鑰。
  - `PREMARKET_VOLUME_PARTIAL`（資訊，不推播）：說明 SIP 延遲 15 分鐘、盤前量只累計到美東幾點、為下限估計、不會放寬 US-H6 門檻；內容附標的代號與涵蓋終點。

**Polygon.io 升級評估規則**：

- **時點**：Phase 2 跑滿 4 週（第 20 個交易日）結算後，由 `daytrade-gate-check` 計算並列入當週週報。
- **資料缺漏比例**（每市場分開計算，只有美股用於升級判斷）：

  ```text
  data_gap_ratio = 有 FALLBACK_5M、FALLBACK_DAILY 或 CLOSE_MISMATCH 任一旗標的已鎖定掛單數
                   ÷ 已鎖定掛單總數（含 NO_FILL，不含 SKIPPED_ZERO_QTY）
  ```

- **判斷**：美股 `data_gap_ratio ≥ 5%` → 建議升級 Polygon.io；`< 5%` → 維持免費資料源，Phase 2 結束時再檢查一次。
- **核准**：升級涉及付費，須由 Tony Stark 轉交使用者同意後才執行。
- **切換影響**：資料源升級不改變任何交易規則，**不需要重新起算樣本**；但須寫入 `audit_log` 並在週報與判定報告註記切換日。
- **判定信心**：Phase 2 判定時若美股 `data_gap_ratio` 仍 ≥ 5%，判定報告須註明「資料品質不足，結論信心較低」。

---

## 4. 資金池與複利規則（兩市場共通）

### 4.1 資金池

| 市場 | 幣別 | 起始本金 `E_0` | 金額最小單位 |
|---|---|---|---|
| `TW` | TWD | 1,000,000 | 1 元（稅費依規定無條件捨去至元） |
| `US` | USD | 30,000 | 0.01 美元 |

- 兩條資金池完全獨立：不換匯、不互相補貼、各自計算報酬與門檻。
- 帳本只有現金；每日收盤後一定沒有持股（嚴格不留倉）。

### 4.2 每日複利

1. 第 `t` 個交易日的可用資金 = 前一個**已結算**交易日的期末淨值 `E_{t-1}`（含前一日閒置的零頭現金）。
2. 當日入選檔數 `N` 與資金切分（定案 D1）：

   | 市場 | `N = 0` | `N = 1` | `N = 2` | `N = 3` |
   |---|---|---|---|---|
   | 台股 `TW`（`min_picks = 2`） | 空手 | **空手** | 各 1/2 | 各 1/3 |
   | 美股 `US`（`min_picks = 1`） | 空手 | **半倉：單檔 50%，其餘 50% 保留現金** | 各 1/2 | 各 1/3 |

   - `N < min_picks` 即空手，`E_t = E_{t-1}`。
3. 單檔資金比例 `w(N) = min(1 ÷ N, max_position_ratio)`，兩市場的 `max_position_ratio` 皆為 0.5：
   - `N = 1` → `w = 0.5`（只有美股會出現）；`N = 2` → `w = 0.5`；`N = 3` → `w = 1/3`。
   - 美股只有 1 檔時，單檔風險等同 2 檔分散日的單檔風險。
4. 單檔預算 `B_i = floor(E_{t-1} × w(N))`（以該幣別最小單位捨去）。
5. 保留現金 `R_t = E_{t-1} − N × B_i`（美股 1 檔時約為 50%；其餘情況只有捨去造成的零數），當日不投入，收盤結算時加回期末淨值。
6. 依各市場規則換算整股數量；買不起 1 個交易單位的標的記為 `SKIPPED_ZERO_QTY`，**不把它的預算再分給其他檔**。
7. 每檔未用完的零頭現金當日閒置，收盤結算時加回期末淨值。
8. 期末淨值：`E_t = E_{t-1} + Σ 淨損益_i`（`NO_FILL`、`SKIPPED_ZERO_QTY` 的淨損益為 0；保留現金與零頭現金本來就包含在 `E_{t-1}` 內）。
9. **主帳一律採用保守成本**（第 8.3 節，定案 D2）；細算成本的淨值另存為對照欄位，不影響複利主線與過關判定。

### 4.3 已結算判定與異常

- 當日所有掛單都已有非 `PENDING_REVIEW` 的結果，該日才算「已結算」。
- 若前一交易日尚未結算（例如有 `PENDING_REVIEW`）而下一個鎖定時點已到：該市場**當日空手**、推播警示，等人工覆核完成再恢復。
- 過去日期重新對帳造成淨損益改變時：
  - 已鎖定的掛單數量**不變**（模擬當時真實下單的狀態）。
  - 從該日起往後依序重算期末淨值與統計，並寫入異動紀錄。

---

## 5. 台股交易規則

> 來源：`input-tw-rules.md`。所有價格計算一律使用十進位定點運算，不可使用浮點數。

### 5.1 盤前選股

- **時點**：盤前（最晚 08:30）完成；使用前一交易日以前的證交所盤後資料。
- **範圍**：Phase 1 先做**上市普通股**，上櫃保留擴充。
- **歷史長度**：計算 20 日線與 5 日均量，需取得至少 20 個交易日日線。

#### 5.1.1 硬性排除門檻（全部符合才進候選池）

| 編號 | 事項 | 條件 | 資料來源 |
|---|---|---|---|
| TW-H1 | 現股當沖資格 | 列於證交所「現股當沖交易標的」名單（`TWTB4U`） | 證交所 |
| TW-H2 | 風險標的排除 | 排除處置股、注意股、全額交割股（變更交易方法）、當日除權息股、ETF、權證、KY 股 | 證交所公告與證券基本資料；KY 股以名稱含 `-KY` 判定 |
| TW-H3 | 股價區間 | 前一交易日收盤價 30 元 ～ 300 元（含） | `STOCK_DAY_ALL`／`STOCK_DAY` |
| TW-H4 | 流動性 | 前 3 日均量 ≥ 5,000 張、前 1 日成交量 ≥ 3,000 張、前 3 日均成交值 ≥ 3 億元 | 同上 |
| TW-H5 | 波動度 | 前 3 日平均日振幅 `(高 − 低) ÷ 前收` 介於 2.5% ～ 7.5%；前 1 日未收漲停或跌停 | 同上 |

- 若當沖名單、處置／注意股、除權息或盤前日線等必要資料當日取不到：先在時間預算內做資料層重試，再依各資料集的快照規則決定沿用或空手（2026-12-08 使用者定案，取代「一律不用過期名單」）。
  - **時間預算（硬上限）**：台股 `prepare` 抓資料的所有請求、退避等待與資料層重試，合計必須在「開始後 600 秒」與「台北 08:50」兩者較早者之前結束，讓 `lock`、`notify_pre` 在 09:00 開盤前仍有 10 分鐘。預算在 `job_prepare` 開始時算出，向下傳給證交所 `HttpClient`：預算用完後不再發出新請求、不再睡眠；每次請求的逾時以剩餘預算為上限（`min(30 秒, 剩餘)`）；預算用完立即改走快照或空手路徑。預算為 0（例如 08:55 才開始）就完全不連線。工作租約為 900 秒，大於預算 600 秒加 300 秒緩衝（選股運算與寫入資料庫），租約不會在工作仍執行時到期，同一工作不會被第二次觸發重疊執行。若單一請求卡在底層連線，requests 的逾時是連線與讀取各自計時，極端時可能略超過預算，這個差距由 300 秒緩衝吸收。
  - **最壞耗時**：無預算時（舊行為）一個資料集在 5xx／429／連線失敗下約 1260 秒、請求逾時下約 4090 秒（資料層 3 次嘗試疊在每次請求最多 5 次、退避 4 × 2^(n−1) 秒之上）；有預算後上述情況皆不超過 600 秒（測試以真實 `TwseProvider` 與 `HttpClient`、假時鐘、假傳輸驗證：5xx／429／連線失敗約 599 秒，逾時 600 秒）。
  - **重試政策**（疊加在證交所 `HttpClient` 既有的每次請求最多 5 次、退避 4 × 2^(n−1) 秒之上，且受上述預算限制）：每個必要資料集（日線、當沖標的名單 `TWTB4U`、處置股、注意股、除權息）最多嘗試 3 次（含首次）；失敗後分別等待 5 秒、15 秒再試（指數退避）；若剩餘預算不夠睡完這段等待，就不再重試、直接改走快照或空手。傳輸錯誤（`ProviderError`）與回傳空值／尚未公布／日期不符／`stat` 不是 `OK` 都要重試；這類不可用的回應會從記憶體與 `raw_source_snapshot` 快取中移除，重試一定重新向證交所請求，不會重播同一份回應。法人買賣超（`T86`）與產業別仍走既有降級路徑，不套用本節快照備援。
  - **快照規則**：每次成功取得日線、當沖標的名單、處置股，就存成該資料集的最近一次成功快照並記下取得時間 `fetched_at`（`raw_source_snapshot`，provider 為 `tw_premarket`）。注意股與除權息資料不存也不沿用快照（前一日的公告對今天的意義不同）。
    - 日線：快照須已含前一交易日收盤（同一天取得，或快照內最新一筆日期等於前一交易日）才可沿用。
    - 當沖標的名單、處置股：快照須屬於「緊鄰的前一交易日」（以台股交易日曆判定，例如週一只接受上週五）才可沿用；更舊的（例如 30 天前）一律不用，同一天的快照也不當作「前一交易日」。
    - 注意股、除權息：重試後仍取不到，維持原本的降級行為：該資料集為空值，台股當日空手並推播 `DATA_MISSING_DAILY`，訊息會寫明這兩項不沿用快照。
  - 3 次都失敗且全部缺的資料集都有可用快照：沿用快照，並推播嚴重警示 `DATA_STALE_SNAPSHOT`（現有警示 → 外送匣 → Telegram 路徑）。文案須寫明資料可能過期，並標出各資料集快照時間（台北）；多個資料集同時過期時，合併成一則。只要仍有任何一項必要資料沒有可用快照（當日空手），就只發 `DATA_MISSING_DAILY`，不發 `DATA_STALE_SNAPSHOT`。
  - 沒有可用快照：**台股當日空手**，推播既有嚴重警示 `DATA_MISSING_DAILY`。

#### 5.1.2 排序評分（滿分 100，細部係數已定稿）

> 來源：`input-tw-scoring.md`（台股情報員，2026-12-01 定稿）。評分函式為純函式，所有係數放在 `strategy_config.params_json` 的 `tw.scoring`（第 15 章）。

**共通約定**

1. 一律使用十進位定點數（Python `Decimal`），禁止浮點數；中間運算至少保留 6 位小數；各因子得分與總分以 `ROUND_HALF_UP` 四捨五入至小數第 4 位（不可使用銀行家捨入）。
2. 時間索引：當日為 `t`，盤前只能讀 `t−1` 以前的已收盤資料；歷史交易日由近到遠編號 `d1 = t−1`、`d2 = t−2`、…、`d20 = t−20`。
3. 量比一律以證交所原始**股數**（`volume_shares`）計算。
4. 只有通過第 5.1.1 節硬性門檻（TW-H1～TW-H5）的候選股才進入評分。

**總分**：`S_total = round_half_up(S_vol + S_range + S_trend_inst, 4)`，區間 `[0.0000, 100.0000]`。權重 `w_vol = 0.40`、`w_range = 0.30`、`w_trend_inst = 0.30`，三者和必須為 `1.00`（載入設定時校驗）。

| 因子 | 滿分 | 精確公式 |
|---|---|---|
| 量能動能 `S_vol` | 40 | `MAV5 = (V_d1 + … + V_d5) ÷ 5`；`R_vol = V_d1 ÷ MAV5`；`u_vol = min(max(R_vol ÷ 2.0, 0), 1)`；`R_vol ≥ 1.2` 時 `S_vol = 100 × w_vol × u_vol`，`R_vol < 1.2` 時再乘 `0.5`（`R_vol = 1.2000` 不折減，得 24.0000） |
| 振幅適中度 `S_range` | 30 | `A_di = (H_di − L_di) ÷ C_d(i+1)`，`i = 1, 2, 3`（`A_d3` 需要 `C_d4`）；`Ā3 = (A_d1 + A_d2 + A_d3) ÷ 3`；距離 `d_range` 在 `Ā3 < 0.040` 時為 `0.040 − Ā3`、落在 `[0.040, 0.050]` 為 0、`Ā3 > 0.050` 時為 `Ā3 − 0.050`；`u_range = max(0, 1 − d_range ÷ 0.025)`；`S_range = 100 × w_range × u_range`（2.5% 得 12.0000、7.5% 得 0.0000） |
| 趨勢與籌碼 `S_trend_inst` | 30 | 三個等權子項相加：`S_ma5`：`C_d1 ≥ MA5` 得 10，否則 0；`S_ma20`：`C_d1 ≥ MA20` 得 10，否則 0；`S_inst`：見下表。若日後調整 `w_trend_inst`，子項實得分 = 子項原始分 × `(w_trend_inst ÷ 0.30)` |

法人籌碼子項 `S_inst`（資料來源證交所 `T86`，單位股數）：`foreign_net_shares = 外陸資買賣超股數(不含外資自營商) + 外資自營商買賣超股數`、`trust_net_shares = 投信買賣超股數`；`F3`、`I3` 為 `d1`～`d3` 合計。

| 條件 | 得分 |
|---|---|
| `F3 > 0` 且 `I3 > 0`（外資與投信同步買超） | 10.0000 |
| 只有一方買超，且 `F3 + I3 > 0` | 7.0000 |
| 只有一方買超，且 `F3 + I3 ≤ 0` | 3.0000 |
| `F3 ≤ 0` 且 `I3 ≤ 0` | 0.0000 |

**邊界處理與異常**

| 情況 | 處理 | 旗標 |
|---|---|---|
| 歷史日線不足 20 個交易日 | 不進評分，直接排除 | `EXCLUDED_INSUFFICIENT_HISTORY` |
| `MAV5 ≤ 0` 或近 5 日任一日成交量缺失 | 直接排除 | `EXCLUDED_INSUFFICIENT_HISTORY` |
| `C_d2`、`C_d3`、`C_d4` 任一 `≤ 0`，或 `H_di < L_di` | 直接排除 | `EXCLUDED_INVALID_OHLC` |
| `R_vol < 0`（異常資料） | 直接排除 | `EXCLUDED_INVALID_OHLC` |
| 當日全市場 `T86` 抓取失敗 | 不空手；全部候選股 `S_inst = 0`，其餘照常評分並推播警示 | `T86_MISSING_DEGRADED` |
| 全市場 `T86` 正常、某檔某日不在名單中 | 視為當日法人無進出，補 0 | 無 |
| `R_vol > 2.0` | `u_vol` 截斷於 1.0 | 無 |

**驗算範例**（必須寫進單元測試，見 A24）：

| 案例 | 輸入摘要 | `S_vol` | `S_range` | `S_trend_inst` | `S_total` |
|---|---|---|---|---|---|
| A（強勢標準股） | `R_vol = 1.6`；`Ā3 = 0.045`；站上 5／20 日線；`F3 > 0`、`I3 > 0` | 32.0000 | 30.0000 | 30.0000 | **92.0000** |
| B（量縮偏過熱） | `R_vol = 1.0`；`Ā3 = 0.065`；站上 5 日線、跌破 20 日線；`I3 = +200,000`、`F3 = −1,000,000` | 10.0000 | 12.0000 | 13.0000 | **35.0000** |
| C（爆量達上限、下緣振幅、雙賣） | `R_vol = 2.5`；`Ā3 = 0.025`；站上 5／20 日線；`F3 ≤ 0`、`I3 ≤ 0` | 40.0000 | 12.0000 | 20.0000 | **72.0000** |

#### 5.1.3 入選

1. 依下列排序鍵決定順序（確保 100% 決定性），相等時再比下一項：① `S_total` 降冪（比到小數第 4 位）；② 前 3 日平均成交值 `avg_value_3d` 降冪；③ 量比 `R_vol` 降冪；④ 證券代號字典序升冪（例 `"2317" < "2330"`）。
2. **族群分散**：依序掃描，同一產業最多 `tw.max_per_group`（預設 2）檔，超過上限就跳過、繼續看下一名。Phase 1 以證交所產業別代號作為族群代理，若日後取得更細的族群分類再替換。
3. 集滿 3 檔即停止；只剩 2 檔就選 2 檔；不足 2 檔（`tw.min_picks = 2`）**當日空手**，空手原因 `EMPTY_DAY_INSUFFICIENT_PICKS`（定案 D1：台股維持不足 2 檔空手）。

### 5.2 升降單位（Tick Size）

| 股價區間 | 升降單位 |
|---|---|
| 未滿 10 元 | 0.01 |
| 10 元 ～ 未滿 50 元 | 0.05 |
| 50 元 ～ 未滿 100 元 | 0.1 |
| 100 元 ～ 未滿 500 元 | 0.5 |
| 500 元 ～ 未滿 1,000 元 | 1 |
| 1,000 元以上 | 5 |

輔助函式定義：

- `tick(p)`：依上表回傳價格 `p` 所在區間的升降單位。
- `floor_to_tick(x)`：`floor(x ÷ tick(x)) × tick(x)`。
- `ceil_to_tick(x)`：`ceil(x ÷ tick(x)) × tick(x)`；若結果剛好跨進下一個區間的下緣（例如 49.97 → 50.00），結果仍是合法價格，直接採用。

### 5.3 漲跌停價

- 漲停價 `P_up = floor_to_tick(P_ref × 1.10)`；跌停價 `P_down = ceil_to_tick(P_ref × 0.90)`。
- `P_ref` 為平盤參考價（前一交易日收盤價；除權息股已在 TW-H2 排除）。
- 若官方資料能直接取得當日漲跌停價，以官方為準，並與自算值比對，不一致時寫入警示。

### 5.4 掛單價位

| 事項 | 公式 | 說明 |
|---|---|---|
| 買價（模式 A，預設） | `P_buy = floor_to_tick(P_ref × (1 − 0.005))` | 等開盤回測平盤下方約 0.5% 承接 |
| 買價（模式 B，備選） | `P_buy = P_ref` | 成交率較高、少了回測緩衝 |
| 目標賣價 | `P_target = min(ceil_to_tick(P_buy × 1.02), P_up)` | 無條件進位確保毛報酬 ≥ +2%；被漲停截斷時加註 `TARGET_AT_LIMIT_UP` |

- 參數：`tw.buy_mode`（`A`／`B`）、`tw.buy_discount`（預設 0.005）、`tw.target_multiplier`（預設 1.02）。
- 目標賣價以**掛單買價**計算，即使開盤以較低的開盤價成交，目標賣價也不變（盤前已掛好）。

### 5.5 整股切分

- 1 張 = 1,000 股；不做零股當沖。
- `r_fee = 0.001425 × d`（`d` 為手續費折數，定案 **0.3（3 折）**，定案 D3）。
- 單檔預算 `B_i` 依第 4.2 節計算（台股只會有 `N = 2` 或 `3`）。
- 單張預估成本 = `P_buy × 1,000 × (1 + r_fee)`。
- 買進張數 `lots = floor(B_i ÷ 單張預估成本)`；`lots = 0` 記為 `SKIPPED_ZERO_QTY`。
- 註：若開盤價低於買價而以開盤價成交，實際投入金額會小於預估，差額同樣留作閒置現金。

---

## 6. 美股交易規則

> 來源：`input-us-rules.md`。

### 6.1 盤前選股

#### 6.1.1 硬性門檻（全部符合才進候選池）

| 編號 | 事項 | 條件 |
|---|---|---|
| US-H1 | 市場與類型 | NYSE／Nasdaq 普通股；排除 ETF、SPAC、市值 < USD 10B 的小型生技股 |
| US-H2 | 市值 | ≥ USD 10B（當日候選不足 2 檔時可放寬至 USD 5B，放寬時加註） |
| US-H3 | 股價區間 | 前收盤價 USD 20 ～ 500 |
| US-H4 | 成交量與成交值 | 近 20 日均量 ≥ 2,000,000 股，且近 20 日均成交值 ≥ USD 100M |
| US-H5 | 波動度 | `ATR(14) ÷ 前收` 介於 1.8% ～ 5.5% |
| US-H6 | 盤前成交量 | 美東 08:45–09:15 累計盤前量 ≥ 100,000 股 |
| US-H7 | 盤前漲跌幅 | 相對前收盤 +0.8% 至 +4.5% |

> US-H6 盤前量的資料來源：Alpaca SIP 全市場資料（免費方案延遲 15 分鐘）＋IEX 即時資料補尾段，`yfinance` 只補價格（見第 3.5 節）。所得盤前量為全市場的下限估計，門檻維持 100,000 股不放寬；SIP 與 IEX 都沒有成功回應時視為「無法取得」並保守排除。

#### 6.1.2 催化劑（至少符合 1 項）

1. 盤前或前日盤後公布財報優於預期或上修財測。
2. 公司重大利多公告，或主要券商調升評等／目標價。
3. 產業類股整體領漲（同業財報或政策題材帶動）。
4. 加分項（不可單獨成立、不可取代量能門檻）：Capitol Trades 近期國會議員買進揭露，或 X 社群近 3 日交易情緒明顯升溫。

> Phase 1 以 Finnhub 新聞與財報日曆做催化劑的自動判斷（關鍵字＋財報日）；第 4 項加分資料源如無穩定 API，Phase 1 可先不做，於 `strategy_config` 設為關閉。

#### 6.1.3 強制排除（黑名單）

- 盤中有結果尚未揭曉的重大二元事件（FDA 審查結果、國會聽證、重大訴訟宣判等）。
- 美東 09:00–09:15 期間股價已回吐盤前漲幅超過 50%。
- 當日為除息日或股票分割生效日。
- 美股休市日直接跳過；**半日市（美東 13:00 提前收盤）預設不交易**。

#### 6.1.4 排序與入選

1. 依「盤前相對成交量 = 盤前量 ÷ 20 日均量」由高到低排序；同級時以有財報或評等明確催化劑者優先。
2. 同一 GICS 產業類別（Sector）當日最多 1 檔。
3. 取前 3 檔；只有 2 檔就做 2 檔；**只有 1 檔就做 1 檔但採半倉**（單檔資金上限 = 當日期初淨值 × 50%，其餘 50% 保留現金）；0 檔空手（`us.min_picks = 1`，定案 D1）。
   - 市值放寬（US-H2）先於決定檔數：候選不足 2 檔時先放寬到 USD 5B 再排序，放寬後仍只有 1 檔才採半倉。

### 6.2 掛單價位（美東 09:20 鎖定）

最小跳動單位 USD 0.01。

| 事項 | 公式 | 說明 |
|---|---|---|
| 基準價 | `P_pre` = 美東 09:20 盤前最新成交價 | — |
| 買價 | `P_buy = round(P_pre × 0.998, 2)` | 參數 `us.buy_multiplier`，預設 0.998，可調 1.000 |
| 目標賣價 | `P_target = ceil(P_buy × 1.02, 2)` | 以 0.01 無條件進位，確保毛報酬 ≥ +2.00% |

- `round` 採四捨五入（half-up）；不可使用銀行家捨入。
- 開盤跳空低於 `P_buy` 而以開盤價成交時，`P_target` 不變。

### 6.3 整股切分

- 單檔預算 `B = floor(E_{t-1} × w(N))`（捨去至 0.01；`w(1) = 0.5`、`w(2) = 0.5`、`w(3) = 1/3`，見第 4.2 節）。
  - 例：期初 USD 30,000，只有 1 檔 → `B = 15,000.00`，保留現金 15,000.00；2 檔 → 各 15,000.00；3 檔 → 各 10,000.00。
- 股數 `Q_i = floor(B ÷ (P_buy × 1.001))`；`1.001` 為 0.1% 費用緩衝。
- `Q_i = 0` 記為 `SKIPPED_ZERO_QTY`；零頭現金不併入其他標的。

---

## 7. 盤後對帳撮合規格

### 7.1 共通原則

1. **嚴禁只用日 K 判定停利。** 一律以當日正規盤 1 分 K 依時間逐根回放。
2. **嚴格穿價**：買單需 `L_k < P_buy`、目標賣單需 `H_k > P_target` 才成交（至少穿過 1 個跳動單位），只碰到不算。
3. **同根分 K 禁止同買同賣**：買單在第 `k_buy` 根成交，賣單從第 `k_buy + 1` 根才開始檢查。
4. **收盤出場價一律用官方收盤價**（台股：證交所；美股：Alpaca 或 Polygon 交叉核對的官方收盤）。
5. **資料降級順序**：1 分 K → 5 分 K → 只有官方日線；每降一級都要加旗標並更保守。
6. **原始行情先存檔再對帳**：對帳只讀 `raw_bar_snapshot`，確保日後可完整重算。

### 7.2 台股對帳流程（有分 K）

| 步驟 | 時間範圍 | 規則 |
|---|---|---|
| 1. 開盤集合競價 | 09:00 | 以官方開盤價 `O` 判定：`O ≤ P_buy` → 買單成交，`P_buy_exec = O`，`t_buy = 09:00`，賣單從 09:01 起檢查；`O > P_buy` → 進入步驟 2 |
| 2. 盤中買單 | 09:01 ～ 13:24 | 逐根掃描，第一根 `L_k < P_buy` → 成交，`P_buy_exec = P_buy`，記下 `k_buy`；13:24 前未觸發 → `NO_FILL` |
| 3. 目標賣單 | `k_buy + 1` ～ 13:24 | 第一根 `H_k > P_target` → `TAKE_PROFIT`，`P_sell_exec = P_target` |
| 4. 收盤出場 | 13:30 | 未觸停利 → `CLOSE_OUT`，`P_sell_exec = C`（證交所官方收盤價）；13:25–13:30 收盤集合競價期間不做買賣判定 |

台股特例：

- **目標賣價等於漲停價**（`TARGET_AT_LIMIT_UP`）：漲停價無法被「嚴格穿過」，因此盤中不認列停利，改以收盤價出場（若收在漲停，`C = P_target`，結果相同）。
- **跌停鎖死**：`C = P_down` 時仍以 `C` 計損益，加註 `LIMIT_DOWN_LOCK`；統計時另計「實盤無法平倉異常」次數。
- **09:00 那一根分 K**：步驟 1 只用官方開盤價判定，不用 09:00 分 K 的最低價補判買單成交（保守簡化，日後可由台股情報員評估是否放寬）。

### 7.3 美股對帳流程（有分 K）

僅看正規盤 09:30–15:59 ET 共 390 根 1 分 K（`k = 1 … 390`）。

| 步驟 | 規則 |
|---|---|
| 1. 開盤成交 | 第 1 根 `O_1 ≤ P_buy` → 開盤成交，`P_buy_exec = O_1`，`k_buy = 1` |
| 2. 盤中拉回 | 否則從第 1 根起找第一根 `L_k < P_buy` → 成交，`P_buy_exec = P_buy`，`k_buy = k`；390 根都沒有 → `NO_FILL` |
| 3. 目標賣單 | 從 `k_buy + 1` 起找第一根 `H_k > P_target` → `TAKE_PROFIT`，`P_sell_exec = P_target`，記錄出場時間 |
| 4. 收盤出場 | 掃到第 390 根仍未停利 → `CLOSE_OUT`（MOC），`P_sell_exec = C_official`；資料源沒有獨立官方收盤欄位時取 15:59 分 K 收盤價，並加註 `CLOSE_MISMATCH` 檢查 |

> 開盤價說明：`O_1` 以 09:30 分 K 的開盤價為準；若有官方開盤價（opening print）且與 `O_1` 不同，以較不利者（較高者）判定是否開盤成交，並記錄兩者差異。

### 7.4 缺分 K 的保守降級

#### 7.4.1 改用 5 分 K（`FALLBACK_5M`）

規則同 7.2／7.3，只是 K 棒單位改為 5 分鐘；同根禁止同買同賣的範圍因此擴大到 5 分鐘，結果自然更保守。

何時改用 5 分 K：台股依第 7.4.3 節判定 1 分 K 確實缺漏（或無法驗證且根數不足）時；美股 1 分 K 根數低於 `min_bar_count`（370 根）時。5 分 K 本身也要通過完整度檢查（台股見第 7.4.3 節；美股為根數 ≥ `min_bar_count ÷ 5`），不通過才降為日線。

#### 7.4.2 只有官方日線（`FALLBACK_DAILY`）

| 市場 | 條件 | 判定 |
|---|---|---|
| 台股 | `L_day > P_buy` 且 `O > P_buy` | `NO_FILL` |
| 台股 | `O ≤ P_buy` 且 `H_day > P_target` | 開盤成交（`P_buy_exec = O`）＋ `TAKE_PROFIT`（開盤先成交、之後才可能創高，順序可確定） |
| 台股 | `O ≤ P_buy` 且 `H_day ≤ P_target` | 開盤成交＋`CLOSE_OUT` |
| 台股 | `O > P_buy` 且 `L_day < P_buy`（不論 `H_day`） | 盤中成交（`P_buy_exec = P_buy`）＋**一律 `CLOSE_OUT`**；若 `H_day > P_target` 再加註 `AMBIGUOUS_CONSERVATIVE` |
| 台股 | `O > P_buy` 且 `L_day = P_buy` | 只碰到不算穿價 → `NO_FILL` |
| 美股 | `O ≤ P_buy` | 開盤成交（`P_buy_exec = O`）＋**一律 `CLOSE_OUT`**（美股輸入檔規定日線備援不認列盤中停利） |
| 美股 | `O > P_buy` 且 `L < P_buy` | 盤中成交（`P_buy_exec = P_buy`）＋**一律 `CLOSE_OUT`** |
| 美股 | 其餘 | `NO_FILL` |

> 台股與美股的日線備援規則依各自輸入檔保留差異：台股允許「開盤成交且最高價穿過目標」認列停利，美股一律不認列。Phase 2 統計時，`FALLBACK_DAILY` 筆數占比超過 5% 即推播警示。

#### 7.4.3 台股 1 分 K 完整度判定（2026-12-04 起，依官方成交量對帳）

**為什麼不能只看根數**：富果（Fugle）在某一分鐘完全沒有成交時**不會產生 K 棒**，這不是資料缺漏。冷門股一天可能只有 180–240 根（例：2026-12-03 的 2492 只有 184 根、2026-12-04 的 1504 只有 234 根），原本的 260 根門檻會把它們誤判為不完整而降級為 5 分 K，並觸發缺漏警示（兩天是不同股票，卻被算成市場層級的「連續 2 天」）。已用逐筆成交資料查證：缺 K 棒的分鐘確實沒有任何成交。因此台股改以「1 分 K 成交量合計是否等於證交所官方成交量」判定。

**官方量拆解公式**（已對 2026-12-03 九檔股票驗證完全相等）：

```
富果 1 分 K 成交量合計（09:00–13:30，含 13:30 收盤集合競價那根，排除 14:30 盤後定價）× 1000
  = MI_INDEX 成交股數
  − 鉅額交易成交股數（BFIAUU）
  − 盤後定價交易成交數量（BFT41U，單位「張」，要 × 1000）
  − 盤中零股成交股數（TWTC7U）
  − 盤後零股成交股數（TWT53U）
```

- **股／張換算**：富果台股 K 棒的 `volume` 單位是**張**（1 張 = 1,000 股）；證交所 MI_INDEX、BFIAUU、TWTC7U、TWT53U 的單位是**股**；BFT41U 的「成交數量」單位是**張**。`yfinance` 的成交量單位是股且不可靠，**不做成交量對帳**。
- 例：1504（2026-12-03）：MI_INDEX 4,282,443 − 鉅額 0 − 盤後定價 4 × 1,000 − 盤中零股 47,251 − 盤後零股 1,192 = 4,230,000 股 = 1 分 K 合計 4,230 張。2883（同日）：35,618,944 − 4,466,000 − 29,000 − 148,536 − 4,408 = 30,971,000 股。
- 同一證券在 BFIAUU 可能有多列，要加總；某證券不在**已公布**的表內 → 該項為 0。
- **已公布／尚未公布的分辨**：回應 `stat = OK` 且有含「證券代號」與成交量欄位的表格，就算**已公布**，即使資料列是空的（例：2026-12-04 全市場沒有任何鉅額交易，BFIAUU 回 `stat = OK`、`data` 為空陣列）也代表「全部為 0」；只有回應不是 JSON 物件、`stat` 不是 `OK`、或沒有欄位定義時，才視為**尚未公布**（不是 0），不得當成 0 扣除，也不沿用快取中「尚未公布」的舊回應（會重新查詢）。

**MI_INDEX 初版／完整版時間差**：證交所 MI_INDEX 收盤後的初版（約 14:40–14:47）只含一般交易，之後才更新為含零股、盤後定價、鉅額交易的完整版（實測 12/02 在 14:50 已是完整版；12/03、12/04 在 14:42、14:47 仍是初版），而初版發布時其他四個資料集可能都還沒公布。因此同時接受兩種參考值：

| 參考值 | 定義 | 何時可用 |
|---|---|---|
| `raw` | MI_INDEX 成交股數（不論初版或完整版） | MI_INDEX 有該股票即可 |
| `regular` | `raw` 扣除上述四項 | 四項都已公布時才計算 |

量的判定分三種結果：

| 量的判定 | 條件 |
|---|---|
| 吻合 | 1 分 K 合計（換算成股）與 `regular`（可用時）或 `raw` 的相對差距 ≤ `tw.volume_match_tolerance` |
| 確定不符 | `regular` 可用，但與 `regular`、`raw` 都不吻合；或 1 分 K 合計比 `raw` 多出超過容許值（K 棒量不可能大於全部成交量，代表有重複資料） |
| 無法確定 | `regular` 無法計算（四項尚未全部公布），而 `raw` 不吻合。此時 MI_INDEX 可能已是含零股、盤後定價、鉅額交易的完整版，對不上不代表 K 棒缺漏（實例：1504 在 2026-12-04 的 1 分 K 合計 2,470 張，`raw` 為 2,521,283 股，差 2.0%，扣除四項後完全吻合） |

**容許值 0.5% 的理由**：實測 12/03 九檔、12/04 多檔，扣除四項後的差距都是 0；而初版與完整版之間的差距從 0.2% 到 13% 不等，主要來自盤中零股與鉅額交易。若用單一寬鬆容許值直接和完整版比對，會把真正缺 K 棒的情況也放過，所以採「兩個參考值＋嚴格容許值」。

**判定規則**（只適用台股；美股維持 370 根門檻不變）：

| 情況 | 條件 | 結果 |
|---|---|---|
| 可驗證 | K 棒來源為 `fugle`（量單位確定是張）**且**官方參考值至少一個可用**且**有官方收盤價 | 依下列三項判定 |
| 1 分 K 完整 | ① 量吻合 **且** ② 最後一根正規盤 K 棒（含 13:30）收盤價與官方收盤價差距 ≤ `close_mismatch_threshold`（0.5%）**且** ③ 09:00–13:24 之間最長連續無 K 棒分鐘數 ≤ `tw.max_gap_minutes_1m`（15 分鐘） | 用 1 分 K，**不論根數多少**；不產生警示 |
| 1 分 K 確實缺漏 | 量確定不符，或收盤不符，或空白過長（收盤與空白規則在只有 `raw` 時也照樣判定） | 改用 5 分 K（`FALLBACK_5M`），警示 `DATA_MISSING_1M`，訊息寫明哪一項不符與數字（例：「1 分 K 合計 2,300 張，官方一般交易 2,470 張，差 6.9%」） |
| 量無法確定 | 量的判定為「無法確定」，且收盤與空白規則都通過 | 視為**不可驗證**，走下方根數退路；`BAR_COUNT_LOW` 訊息註明「官方一般交易量尚未齊全，暫以根數判定」；**不產生 `DATA_MISSING_1M`，也不升級為 critical** |
| 5 分 K 判定 | 同樣做量＋收盤吻合檢查（**不套**空白分鐘規則；量無法確定時同樣視為不可驗證） | 吻合就用 5 分 K；不吻合或不可驗證，才退回「5 分 K 根數 ≥ `min_bar_count ÷ 5`（52 根）」；再不行才用日線。冷門股不會因 5 分 K 少於 52 根而被誤降為日線 |
| 不可驗證（安全退路） | 官方參考值取不到，或 K 棒來源不是 `fugle`，或量無法確定 | 沿用 `min_bar_count`（260 根）門檻；根數足夠直接用 1 分 K；根數不足時改用 5 分 K，只發一般警示 `BAR_COUNT_LOW`（warning），訊息註明「無法取得官方成交量，暫以根數判定」（或上述「官方一般交易量尚未齊全」）；**不產生 `DATA_MISSING_1M`，也不升級為 critical** |
| 完全取不到 1 分 K | 0 根 | `DATA_MISSING_1M`（維持原規則） |

只要 1 分 K 可能不完整（0 根、根數低於 `min_bar_count`，或官方量檢查已判定缺漏），盤後對帳就會順便抓 5 分 K 備用（抓了不一定用）。

**空白 15 分鐘規則的理由**：量吻合只能證明「總量對得上」，無法排除供應商把某一段時間的成交併進相鄰 K 棒；一般股票盤中連續 15 分鐘以上完全無成交極少見，超過即視為資料異常，寧可保守降級。

**連續缺漏警示**：`DATA_MISSING_1M` 每檔股票一筆（`alert_id = DATA_MISSING_1M:TW:{交易日}:{股票代號}`）。`DATA_MISSING_1M_STREAK`（critical）只在**同一檔股票**前一個交易日也有 `DATA_MISSING_1M` 時產生（`key` 為股票代號）；不同股票各缺一天不升級。舊版市場層級（`key` 為空）的紀錄不列入計算。

**可重現性**：每檔股票的官方參考值（`raw`、`regular` 與四項扣除數）存入 `raw_source_snapshot`（`dataset = tw_volume_reference:{股票代號}`），證交所原始回應也經由原始回應快取保存；判定依據（`completeness`：`volume_match_regular`／`volume_match_raw`／`verified_missing`／`bar_count_fallback`／`no_bars`、1 分 K 根數與量合計、最長空白分鐘、參考值）寫入 `sim_fill.review_note`。

**重新對帳與警示處理**：規則變更後可用 `daytrade reconcile --market TW --date YYYY-MM-DD --rerun` 對已完成的交易日重跑（先自動備份資料庫；結果不同才寫入新版本 `revision`，舊版本保留；同一交易日同一種原始資料沒有變動時不加註 `DATA_REVISED`）。處理完的警示用 `daytrade resolve-alert --alert-id … --by … --note …` 標記為已處理（寫入 `audit_log`，說明併入警示的 `resolution_note`）。

### 7.5 停牌與其他例外

| 情況 | 處理 |
|---|---|
| 美股盤中停牌，收盤時仍停牌、無收盤價（`HALT_ANOMALY`） | `fill_status = PENDING_REVIEW`，不入帳；推播警示；由美股情報員人工決定平倉價（建議用停牌前最後成交價，並另記實盤風險） |
| 美股盤中停牌但收盤前恢復交易 | 照常對帳；停牌期間沒有分 K 不影響判定 |
| 台股個股當日暫停交易 | 同 `HALT_ANOMALY` 處理 |
| 台股收盤鎖跌停 | 照常以 `C` 入帳，加註 `LIMIT_DOWN_LOCK` |
| 分 K 最後一根收盤與官方收盤價差異 > 0.5% | 以官方收盤為準，加註 `CLOSE_MISMATCH` 並警示 |
| 分 K 根數明顯不足（台股少於 260 根、美股少於 370 根，參數可調） | 視為資料不完整：先重抓、換備援源；仍不足則降級 |
| 臨時休市（颱風假、國殤日等） | 交易日曆判定非交易日 → 不產生掛單；若掛單已鎖定才宣布休市，所有掛單記為 `NO_FILL` 並加註 |

### 7.6 未成交標的追蹤（逆向選擇檢查）

對每一筆 `NO_FILL`，另外計算並保存（不影響帳本）：

| 欄位 | 定義 |
|---|---|
| `cf_open_to_close_pct` | 若改以開盤價買進、收盤賣出的報酬率 `(C − O) ÷ O` |
| `cf_open_hit_target` | 若以開盤價買進，之後的分 K 是否嚴格穿過 `O × target_multiplier`（預設 1.02） |
| `cf_gap_pct` | 開盤跳空幅度 `(O − P_ref) ÷ P_ref`（美股 `P_ref` 用前收） |

用途：比較「已成交」與「未成交」兩群的當日表現，若未成交群明顯較強，代表逆向選擇存在。

### 7.7 每筆成交的盤中風險紀錄

對每一筆已成交部位，以成交後的分 K 計算：

- `mae_pct`：最大不利偏移（成交後最低價相對 `P_buy_exec` 的跌幅）。
- `mfe_pct`：最大有利偏移（成交後最高價相對 `P_buy_exec` 的漲幅）。
- `bars_to_exit`：從成交到出場經過的 K 棒數。

### 7.8 對帳引擎介面（規格層級）

```text
reconcile(order, bars, official_daily, market_rules) -> ReconcileResult

ReconcileResult:
  fill_status       NO_FILL | TAKE_PROFIT | CLOSE_OUT | PENDING_REVIEW
  buy_price_exec    十進位，NO_FILL 時為空
  buy_time          當地時間
  sell_price_exec   十進位
  sell_time         當地時間
  bar_source        1m | 5m | daily
  flags             旗標清單
  mae_pct, mfe_pct, bars_to_exit
  counterfactual    第 7.6 節欄位（僅 NO_FILL）
```

`reconcile` 必須是純函式：同樣輸入永遠得到同樣輸出，不得讀取時間、網路或資料庫。

---

## 8. 交易成本公式

### 8.1 台股（細算成本 `cost_rule`）

- 買進價金 `V_buy = P_buy_exec × 1,000 × lots`
- 賣出價金 `V_sell = P_sell_exec × 1,000 × lots`
- 手續費折數 `d = 0.3`（3 折，定案 D3；僅影響細算對照，主帳以第 8.3 節保守成本為準）
- 買進手續費 = `max(20, floor(V_buy × 0.001425 × d))`
- 賣出手續費 = `max(20, floor(V_sell × 0.001425 × d))`
- 現股當沖證交稅 = `floor(V_sell × 0.0015)`（僅賣出課徵；優惠稅率適用至 2027/12/31，參數 `tw.daytrade_tax_rate` 須設生效期間，過期自動改回 0.003 並警示）
- `cost_rule = 買進手續費 + 賣出手續費 + 證交稅`
- 參考：3 折下來回約 0.2355%；6 折約 0.321%。

### 8.2 美股（細算成本 `cost_rule`）

| 出場狀態 | 成本 |
|---|---|
| `TAKE_PROFIT` | `P_sell_exec × Q × 0.00003`（賣出法定規費，保守涵蓋 SEC 規費與 FINRA TAF） |
| `CLOSE_OUT` | `P_sell_exec × Q × 0.00053`（法定規費 3 bps＋收盤撮合滑價 5 bps） |
| `NO_FILL` | 0 |

- 佣金預設 USD 0；可切換 IBKR Pro 模式：買賣各 `max(1.00, Q × 0.005)`。
- 最簡替代模式（參數 `us.cost_mode = flat`）：`(V_buy + V_sell) × 0.0003`。

### 8.3 保守摩擦下限（主帳採用，`cost_conservative`，定案 D2）

依 `input-feasibility.md`，紙上模擬必須套用保守固定摩擦，避免結果過度樂觀：

```text
cost_conservative = max(cost_rule, V_buy × min_roundtrip_cost_rate)
```

| 市場 | `min_roundtrip_cost_rate`（定案） | 涵蓋內容 |
|---|---|---|
| `TW` | 0.0040（0.40%） | 0.15% 稅＋手續費＋估計滑價 |
| `US` | 0.0015（0.15%） | 價差與滑價 |

- 帳本兩個成本都保存；**複利主線、驗證門檻與推播的損益一律使用 `cost_conservative`**。
- 推播與報表中可附註「細算成本下的淨值」作為對照，但對照數字不得用於任何過關或淘汰判定。

### 8.4 單筆損益

```text
gross_pnl = (P_sell_exec − P_buy_exec) × 股數
net_pnl   = gross_pnl − cost_conservative
net_pnl_rule = gross_pnl − cost_rule        （對照用）
net_return_pct = net_pnl ÷ (P_buy_exec × 股數)
```

台股股數 = `lots × 1,000`；美股股數 = `Q`。

---

## 9. 排程規格

### 9.1 原則

- 每個工作綁定所屬市場的 IANA 時區：台股 `Asia/Taipei`、美股 `America/New_York`。**不可寫死 UTC 或台北時間換算值**，夏令／冬令由時區資料庫自動處理。
- 每個工作都以 `(market, trade_date, job_type)` 為冪等鍵（第 14.1 節）。
- 非交易日不執行；美股半日市預設不交易（只推播「今日半日市，空手」）。
- 所有排程名稱以 `daytrade-` 開頭，不與原有波段排程共用。

### 9.2 台股排程（`Asia/Taipei`）

| 工作 | 時間 | 內容 | 失敗重試 |
|---|---|---|---|
| `daytrade-tw-prepare` | 07:30 | 確認交易日；抓前日日線、當沖名單、處置／注意股、法人買賣超；產生候選池與分數 | 每 10 分鐘重試至 08:20；單次執行抓資料另有 600 秒時間預算（第 5.1.1 節） |
| `daytrade-tw-lock` | 08:30 | 取期初淨值、計算掛單、鎖定寫入 | 08:45 前重試；仍失敗則當日空手＋警示 |
| `daytrade-tw-notify-pre` | 08:35 | 推播盤前掛單建議表 | 至 08:55 前重試 |
| （盤中） | 09:00–13:30 | 不做任何事 | — |
| `daytrade-tw-reconcile` | 14:30 | 抓官方日線與 1 分 K、存檔、對帳、結算、統計 | 每 30 分鐘重試至 18:00；仍缺分 K 則降級 |
| `daytrade-tw-notify-post` | 對帳完成後立即 | 推播盤後成交明細與累計報表 | 至 21:00 前重試 |

> 證交所各項盤後資料發布時間不一，Phase 1 由台股情報員實測後微調上述時間；請求間隔 2–3 秒避免速率限制。

### 9.3 美股排程（`America/New_York`）

| 工作 | 美東時間 | 台北時間（夏令 EDT） | 台北時間（冬令 EST） | 內容 |
|---|---|---|---|---|
| `daytrade-us-prepare` | 08:45 | 20:45 | 21:45 | 確認非休市／非半日市；抓前日日線、ATR、20 日均量、盤前量價、催化劑；產生候選池 |
| `daytrade-us-lock` | 09:20 | 21:20 | 22:20 | 檢查 09:00–09:15 回吐條件與盤前量；取 09:20 盤前價；計算並鎖定掛單 |
| `daytrade-us-notify-pre` | 09:21 | 21:21 | 22:21 | 推播盤前掛單建議表（必須在 09:30 開盤前送達） |
| （正規盤） | 09:30–16:00 | 21:30–04:00（次日） | 22:30–05:00（次日） | 不做任何事 |
| `daytrade-us-reconcile` | 16:20 | 04:20（次日） | 05:20（次日） | 抓 1 分 K 與官方收盤價、存檔、對帳、結算、統計 |
| `daytrade-us-notify-post` | 對帳完成後 | 約 04:25 | 約 05:25 | 推播盤後成交明細與累計報表；**一律靜音推播**（`disable_notification: true`，定案 D6），重試時也維持靜音 |

- 夏令：3 月第二個週日 ～ 11 月第一個週日（與台北差 12 小時）；冬令：其餘期間（差 13 小時）。上表台北時間僅供人看，程式不得使用。
- `daytrade-us-reconcile` 失敗時每 30 分鐘重試至美東 20:00；`yfinance` 1 分 K 只保留近 7 天，**連續 2 個交易日抓不到分 K 即升級警示**。

### 9.4 週報與月報

| 工作 | 時間 | 內容 |
|---|---|---|
| `daytrade-weekly-report` | 每週六 10:00（`Asia/Taipei`） | 兩市場本週與累計統計、驗證門檻進度、異常次數 |
| `daytrade-gate-check` | 每次結算後 | 檢查第 20／40／60 個交易日及之後每 20 個交易日的檢查節點與提前警示條件（`plan.md` 第 4.6 節）；判定結果只寫入統計與警示，**不會停止任何排程**（定案 D8） |

---

## 10. 推播訊息規格與 Notifier 介面

### 10.1 Notifier 介面（可抽換）

```text
interface Notifier:
  send(message: NotificationMessage) -> DeliveryResult

NotificationMessage:
  dedupe_key     例：TW:2026-12-02:pre_market（同一鍵只送一次）
  kind           pre_market | post_market | weekly | alert | no_trade
  market         TW | US | ALL
  title          標題
  body_blocks    結構化內容（表格列、文字區塊），不含平台專屬語法
  silent         是否靜音推播（由第 10.5 節靜音規則決定，呼叫端不可自行覆寫為 false）
  priority       normal | high

（推播目標 chat_id 與 message_thread_id 不放在訊息物件裡，由 TelegramNotifier 從第 10.5 節設定讀取，確保所有訊息只會進到本專案專屬主題。）

DeliveryResult:
  ok, provider_message_id, error, retryable
```

- 實作：`TelegramNotifier`（預設）、`ConsoleNotifier`（測試）、`FileNotifier`（影子試跑留存）。日後可加 Slack、LINE、Email 而不動核心。
- 由「訊息排版器」把 `body_blocks` 轉成各平台格式；Telegram 採 HTML 解析模式（跳脫 `<`、`>`、`&`），單則上限 4,096 字元，超過自動分段並標「（1／2）」。
- 所有訊息先寫入 `notification_outbox`，再由送出器處理；失敗依指數退避重試最多 5 次，仍失敗寫入警示。
- 訊息範本須經支語警察審查後才可上線。

### 10.2 盤前掛單建議表（`pre_market`）

必要欄位：市場、交易日、策略版本、期初淨值、入選檔數、每檔（代號、名稱、參考價、買價、目標賣價、數量、預估投入金額、入選理由摘要）、閒置現金、資料品質提醒。

範例（台股）：

```text
【台股｜盤前掛單】2026-12-02（二）
策略版本 v1｜期初淨值 NT$1,000,000

1. XXXX 範例股 A
   參考價 250.0｜買價 248.5｜目標 253.5
   1 張｜預估投入 NT$248,500
   理由：量比 1.6、振幅 4.3%、外資買超
2. ……

閒置現金（三檔合計）NT$……
規則：開盤前掛好買單與 +2% 賣單，盤中不盯盤，未達標以收盤價平倉。
```

範例（美股只有 1 檔、半倉）：

```text
【美股｜盤前掛單】2026-12-02（美東）
策略版本 v1｜期初淨值 US$30,000.00
本日只有 1 檔符合條件，採半倉：投入上限 50%，保留現金 US$15,000.00

1. AAA（範例）
   盤前價 120.00｜買價 119.76｜目標 122.16
   125 股｜預估投入 US$14,970.00
```

> 範例中的股票與價格僅示意排版，非真實建議。

當日空手時改送 `no_trade` 訊息，說明原因（候選不足、資料缺漏、前日未結算、半日市等）。

### 10.3 盤後成交明細與累計報表（`post_market`）

必要區塊：

1. **當日明細**：每檔的狀態（停利／收盤平倉／未成交／略過）、成交價、成交時間、數量、毛損益、成本、淨損益、淨報酬率、旗標。所有成本與損益數字一律為保守成本主帳（定案 D2）；細算成本的對照淨值只在累計報表附註一行。
2. **當日彙總**：期初淨值、當日淨損益金額與報酬率、期末淨值。
3. **累計報表**：起始本金、累計期初淨值（起算日）、目前期末淨值、累計淨報酬率、已跑交易日數、已成交筆數、達標率、獲利因子、最大資金回落、單日最大虧損。
4. **驗證門檻進度**：P1–P5 各指標的目前數值與是否達標（以 ✅／⚠️ 表示）；P6 左尾比只列參考值、不標示達標與否（定案 D8）；顯示下一個檢查節點（第 N 個交易日）還有幾個交易日，不顯示任何結束倒數。
5. **異常提醒**：跌停鎖死、停牌、日線備援、收盤價不一致等。

範例（美股）：

```text
【美股｜盤後結算】2026-12-02（美東）
期初 US$30,000.00 → 期末 US$29,989.62（−0.03%）

1. AAA 停利 ✅ 買 100.00（09:30）賣 102.00（10:42）
   99 股｜淨損益 +US$84.15
2. BBB 收盤平倉 ⚠️ 買 50.00（09:47）賣 49.60
   199 股｜淨損益 −US$94.53
3. CCC 未成交（開盤跳空 +2.1%）

累計｜第 1 個交易日｜成交 2 筆｜達標率 50.0%
獲利因子 —｜最大資金回落 0.00%
門檻：下一個檢查節點為第 20 個交易日（還有 19 個交易日）
```

> 範例數字僅示意排版。

### 10.4 週報（`weekly`）與警示（`alert`）

- 週報：兩市場本週淨損益、累計淨值曲線摘要、門檻表、成交與未成交兩群的表現比較（逆向選擇檢查）、異常統計。
- 警示：分級 `info`／`warning`／`critical`；`critical`（例如當日無法鎖定掛單、連續 2 天抓不到分 K、`PENDING_REVIEW`）以高優先送出，靜音與否依第 10.5 節規則（台北靜音時段內一律靜音）。

### 10.5 Telegram 推播設定（定案 D5、D6）

**目標**：不新開聊天室；推播發到使用者既有 Telegram 群組中，為本專案新開的論壇主題（Topic）。該群組須為已開啟「主題」功能的超級群組，推播用 Bot 須已加入並有發言權限。

**環境變數**（只放在現有主機的環境設定，不進資料庫與版本控制）：

| 變數 | 必填 | 說明 |
|---|---|---|
| `DAYTRADE_TELEGRAM_BOT_TOKEN` | 是 | Bot Token（祕密資訊）；可沿用既有 Bot，但本系統只讀這個變數 |
| `DAYTRADE_TELEGRAM_CHAT_ID` | 是 | 既有群組的 `chat_id`（超級群組為 `-100` 開頭） |
| `DAYTRADE_TELEGRAM_THREAD_ID` | 是 | 本專案專屬主題的 `message_thread_id`（整數） |

**設定表 `app_setting`（非祕密行為設定，第 11.2 節）**：

| 鍵 | 預設值 | 說明 |
|---|---|---|
| `notify.parse_mode` | `HTML` | Telegram 解析模式 |
| `notify.quiet_hours` | `00:00-07:30@Asia/Taipei` | 台北靜音時段 |
| `notify.us_post_market_silent` | `true` | 美股盤後推播一律靜音（定案 D6，不可改為 `false`，除非使用者重新決策） |
| `notify.require_thread_id` | `true` | 沒有 `message_thread_id` 時拒絕送出 |

**靜音規則**（依序判斷，第一個符合即採用）：

1. `market = US` 且 `kind = post_market` → `disable_notification: true`（定案 D6）。
2. 送出當下落在台北靜音時段 `00:00–07:30` → `disable_notification: true`（含 `critical` 警示）。
3. 其他 → `disable_notification: false`。

**Bot API 送出內容範例**（`sendMessage`）：

```json
{
  "chat_id": -1001234567890,
  "message_thread_id": 42,
  "text": "<b>【美股｜盤後結算】</b>2026-12-02（美東）\n期初 US$30,000.00 → 期末 US$29,989.62（−0.03%）",
  "parse_mode": "HTML",
  "disable_notification": true,
  "link_preview_options": { "is_disabled": true }
}
```

> `chat_id`、`message_thread_id` 為示意值。

**防誤發規則**：

- 每則訊息**必須**帶 `message_thread_id`；設定缺漏時拒絕送出、寫入本機紀錄與 `alert`（`NOTIFY_THREAD_MISSING`），**絕不退回群組主頻道或其他主題**。
- Telegram 回傳主題不存在或權限不足時，不重試到其他目標，直接記為 `NOTIFY_FAILED` 並保留在外送匣，修正設定後可重新送出。
- 分段訊息（超過 4,096 字元）每一段都帶相同的 `message_thread_id` 與 `disable_notification`。

---

## 11. 資料模型（SQLite／Cloudflare D1 schema）

### 11.1 慣例

- 只使用 SQLite 與 Cloudflare D1 共同支援的語法；不使用觸發器以外的進階特性。
- **價格**以 `TEXT` 存十進位字串（例如 `"248.50"`），避免浮點誤差；**金額**以 `INTEGER` 存「最小單位 × 100」（台幣與美元都存到 0.01，欄位名以 `_x100` 結尾）。
- 時間一律存 ISO 8601 含時區偏移的字串（例如 `2026-12-02T09:00:00+08:00`），另存 `trade_date`（市場當地日期）。
- 每張表都有 `created_at`、`updated_at`；需要給 Web Dashboard 用的表預留 `owner_id`（預設 `'owner'`）、`tags`（JSON）、`note`。
- 所有可重算的結果表都帶 `config_version` 與 `revision`。

### 11.2 Schema

```sql
-- 策略設定版本（參數凍結）
CREATE TABLE strategy_config (
  config_version   INTEGER PRIMARY KEY,
  market           TEXT NOT NULL CHECK (market IN ('TW','US')),
  params_json      TEXT NOT NULL,              -- 第 15 章所有參數
  effective_from   TEXT NOT NULL,              -- 起算交易日
  effective_to     TEXT,                       -- 停用日，NULL 為使用中
  approved_by      TEXT NOT NULL,              -- 核准者
  change_reason    TEXT,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);

-- 資金池
CREATE TABLE pool (
  pool_id               TEXT PRIMARY KEY,       -- 'TW-MAIN'、'US-MAIN'
  market                TEXT NOT NULL CHECK (market IN ('TW','US')),
  currency              TEXT NOT NULL CHECK (currency IN ('TWD','USD')),
  initial_capital_x100  INTEGER NOT NULL,       -- TW 100000000、US 3000000
  start_trade_date      TEXT NOT NULL,
  status                TEXT NOT NULL DEFAULT 'active'
                        CHECK (status IN ('shadow','active','paused','closed')),
  owner_id              TEXT NOT NULL DEFAULT 'owner',
  display_name          TEXT,                   -- Dashboard 顯示名稱
  note                  TEXT,
  created_at            TEXT NOT NULL,
  updated_at            TEXT NOT NULL
);

-- 每日資金池帳本（複利主線）
CREATE TABLE pool_daily (
  pool_id                  TEXT NOT NULL REFERENCES pool(pool_id),
  trade_date               TEXT NOT NULL,
  config_version           INTEGER NOT NULL REFERENCES strategy_config(config_version),
  day_index                INTEGER NOT NULL,     -- 起算後第幾個交易日（1 起算）
  status                   TEXT NOT NULL
                           CHECK (status IN ('planned','locked','settled','no_trade','pending_review')),
  no_trade_reason          TEXT,
  equity_open_x100         INTEGER NOT NULL,     -- E_{t-1}
  picks_count              INTEGER NOT NULL DEFAULT 0,
  filled_count             INTEGER NOT NULL DEFAULT 0,
  idle_cash_x100           INTEGER NOT NULL DEFAULT 0, -- 整股切分後的零頭現金
  allocation_ratio         TEXT,                 -- 當日 w(N)；空手日為 NULL（定案 D1）
  reserved_cash_x100       INTEGER NOT NULL DEFAULT 0, -- 未投入的保留現金 R_t（美股 1 檔半倉時約 50%）
  gross_pnl_x100           INTEGER,
  cost_conservative_x100   INTEGER,
  cost_rule_x100           INTEGER,
  net_pnl_x100             INTEGER,              -- 主帳
  net_pnl_rule_x100        INTEGER,              -- 對照
  equity_close_x100        INTEGER,              -- E_t
  equity_close_rule_x100   INTEGER,              -- 細算成本下的對照淨值
  daily_return_pct         TEXT,
  peak_equity_x100         INTEGER,              -- 計算 MDD 用
  drawdown_pct             TEXT,
  revision                 INTEGER NOT NULL DEFAULT 1,
  settled_at               TEXT,
  note                     TEXT,
  created_at               TEXT NOT NULL,
  updated_at               TEXT NOT NULL,
  PRIMARY KEY (pool_id, trade_date)
);

-- 候選池（每檔候選都留紀錄，含排除原因與分數）
CREATE TABLE candidate (
  market           TEXT NOT NULL,
  trade_date       TEXT NOT NULL,
  symbol           TEXT NOT NULL,              -- 台股 '2330'、美股 'AAPL'
  name             TEXT,
  config_version   INTEGER NOT NULL,
  passed_hard      INTEGER NOT NULL CHECK (passed_hard IN (0,1)),
  reject_reasons   TEXT,                       -- JSON 陣列，例如 ["TW-H4"]
  features_json    TEXT NOT NULL,              -- 量比、振幅、ATR%、盤前漲幅、催化劑等
  score            TEXT,
  rank             INTEGER,
  group_key        TEXT,                       -- 台股族群／美股 GICS Sector
  selected         INTEGER NOT NULL DEFAULT 0 CHECK (selected IN (0,1)),
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL,
  PRIMARY KEY (market, trade_date, symbol)
);

-- 每日推薦與掛單（鎖定後不可改）
CREATE TABLE daily_order (
  order_id               TEXT PRIMARY KEY,     -- '{market}:{trade_date}:{symbol}'
  pool_id                TEXT NOT NULL REFERENCES pool(pool_id),
  market                 TEXT NOT NULL,
  trade_date             TEXT NOT NULL,
  symbol                 TEXT NOT NULL,
  name                   TEXT,
  config_version         INTEGER NOT NULL,
  pick_rank              INTEGER NOT NULL,
  ref_price              TEXT NOT NULL,        -- 台股 P_ref；美股 P_pre
  prev_close             TEXT NOT NULL,
  limit_up_price         TEXT,                 -- 僅台股
  limit_down_price       TEXT,                 -- 僅台股
  buy_limit_price        TEXT NOT NULL,
  target_sell_price      TEXT NOT NULL,
  target_capped          INTEGER NOT NULL DEFAULT 0, -- TARGET_AT_LIMIT_UP
  quantity_shares        INTEGER NOT NULL,     -- 台股 = 張數 × 1000
  quantity_lots          INTEGER,              -- 僅台股
  budget_x100            INTEGER NOT NULL,
  position_ratio         TEXT NOT NULL,        -- 單檔資金比例 w(N)：'0.5' 或 '0.333333'（定案 D1）
  est_cost_x100          INTEGER NOT NULL,
  order_status           TEXT NOT NULL
                         CHECK (order_status IN ('locked','skipped_zero_qty','cancelled_holiday')),
  pick_reason            TEXT,                 -- 推播用理由摘要
  locked_at              TEXT NOT NULL,
  note                   TEXT,
  tags                   TEXT,                 -- JSON，Dashboard 用
  created_at             TEXT NOT NULL,
  updated_at             TEXT NOT NULL,
  UNIQUE (market, trade_date, symbol)
);

-- 模擬成交明細（每筆掛單一列，可多次修訂）
CREATE TABLE sim_fill (
  order_id               TEXT NOT NULL REFERENCES daily_order(order_id),
  revision               INTEGER NOT NULL DEFAULT 1,
  is_current             INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0,1)),
  fill_status            TEXT NOT NULL
                         CHECK (fill_status IN ('NO_FILL','TAKE_PROFIT','CLOSE_OUT','SKIPPED_ZERO_QTY','PENDING_REVIEW')),
  bar_source             TEXT CHECK (bar_source IN ('1m','5m','daily')),
  buy_price_exec         TEXT,
  buy_time               TEXT,
  sell_price_exec        TEXT,
  sell_time              TEXT,
  quantity_shares        INTEGER NOT NULL,
  buy_value_x100         INTEGER,
  sell_value_x100        INTEGER,
  fee_buy_x100           INTEGER,
  fee_sell_x100          INTEGER,
  tax_x100               INTEGER,
  regulatory_fee_x100    INTEGER,
  slippage_x100          INTEGER,
  cost_rule_x100         INTEGER,
  cost_conservative_x100 INTEGER,
  gross_pnl_x100         INTEGER,
  net_pnl_x100           INTEGER,
  net_pnl_rule_x100      INTEGER,
  net_return_pct         TEXT,
  mae_pct                TEXT,
  mfe_pct                TEXT,
  bars_to_exit           INTEGER,
  official_open          TEXT,
  official_high          TEXT,
  official_low           TEXT,
  official_close         TEXT,
  flags                  TEXT,                 -- JSON 陣列
  cf_open_to_close_pct   TEXT,                 -- 僅 NO_FILL
  cf_open_hit_target     INTEGER,              -- 僅 NO_FILL
  cf_gap_pct             TEXT,
  raw_snapshot_id        TEXT REFERENCES raw_bar_snapshot(snapshot_id),
  reviewed_by            TEXT,                 -- 人工覆核者（PENDING_REVIEW 用）
  review_note            TEXT,
  created_at             TEXT NOT NULL,
  updated_at             TEXT NOT NULL,
  PRIMARY KEY (order_id, revision)
);

-- 原始行情快照（對帳只讀這裡，確保可重算）
CREATE TABLE raw_bar_snapshot (
  snapshot_id      TEXT PRIMARY KEY,
  market           TEXT NOT NULL,
  trade_date       TEXT NOT NULL,
  symbol           TEXT NOT NULL,
  provider         TEXT NOT NULL,              -- 'fugle'、'yfinance'、'twse'、'alpaca'、'polygon'
  interval         TEXT NOT NULL CHECK (interval IN ('1m','5m','1d')),
  bar_count        INTEGER NOT NULL,
  content_hash     TEXT NOT NULL,              -- 判斷資料是否被修訂
  payload          TEXT NOT NULL,              -- 正規化後的 JSON（或外部檔案路徑）
  fetched_at       TEXT NOT NULL,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);
CREATE INDEX idx_raw_lookup ON raw_bar_snapshot (market, trade_date, symbol, interval);

-- 策略統計（每日累計快照，供推播、門檻判定與 Dashboard）
CREATE TABLE strategy_stats_daily (
  pool_id                   TEXT NOT NULL,
  trade_date                TEXT NOT NULL,
  config_version            INTEGER NOT NULL,
  days_elapsed              INTEGER NOT NULL,
  trades_filled             INTEGER NOT NULL,
  trades_take_profit        INTEGER NOT NULL,
  trades_close_out          INTEGER NOT NULL,
  orders_no_fill            INTEGER NOT NULL,
  hit_rate_pct              TEXT,              -- 達標率 = 停利筆數 ÷ 已成交筆數
  avg_net_return_pct        TEXT,              -- P2
  total_net_return_pct      TEXT,              -- P1、F1
  profit_factor             TEXT,              -- P3、F2；無虧損時存 NULL 並標記
  max_drawdown_pct          TEXT,              -- P4、F3
  worst_day_return_pct      TEXT,              -- P5
  left_tail_ratio           TEXT,              -- 原 P6（定案 D8 取消，僅供參考）
  limit_down_lock_count     INTEGER NOT NULL DEFAULT 0,
  halt_count                INTEGER NOT NULL DEFAULT 0,
  fallback_daily_count      INTEGER NOT NULL DEFAULT 0,
  fallback_5m_count         INTEGER NOT NULL DEFAULT 0,
  close_mismatch_count      INTEGER NOT NULL DEFAULT 0,
  data_gap_ratio            TEXT,              -- 資料缺漏比例（第 3.5 節，定案 D7）
  half_position_days        INTEGER NOT NULL DEFAULT 0, -- 美股只有 1 檔、採半倉的天數（定案 D1）
  no_trade_days             INTEGER NOT NULL DEFAULT 0,
  nofill_cf_avg_pct         TEXT,              -- 未成交群開盤買收盤賣平均報酬
  filled_avg_open_close_pct TEXT,              -- 已成交群同一計算基準平均報酬
  gate_status               TEXT NOT NULL DEFAULT 'collecting'
                            CHECK (gate_status IN ('collecting','pass','adjust','fail','early_warning')),
  gate_detail_json          TEXT,              -- P1–P5、F1–F3 個別結果；left_tail_ratio 標記 reference_only
  revision                  INTEGER NOT NULL DEFAULT 1,
  created_at                TEXT NOT NULL,
  updated_at                TEXT NOT NULL,
  PRIMARY KEY (pool_id, trade_date)
);

-- 排程工作紀錄（冪等鍵）
CREATE TABLE job_run (
  job_key          TEXT PRIMARY KEY,           -- '{market}:{trade_date}:{job_type}'
  market           TEXT NOT NULL,
  trade_date       TEXT NOT NULL,
  job_type         TEXT NOT NULL,              -- prepare、lock、notify_pre、reconcile、notify_post、weekly
  status           TEXT NOT NULL CHECK (status IN ('running','succeeded','failed','skipped')),
  attempt          INTEGER NOT NULL DEFAULT 1,
  started_at       TEXT NOT NULL,
  finished_at      TEXT,
  lease_until      TEXT,                       -- 防止同時執行
  error            TEXT,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);

-- 推播外送匣
CREATE TABLE notification_outbox (
  dedupe_key           TEXT PRIMARY KEY,
  kind                 TEXT NOT NULL,
  market               TEXT NOT NULL,
  channel              TEXT NOT NULL DEFAULT 'telegram',
  target_chat_id       TEXT,                  -- 實際送出的 chat_id（既有群組，定案 D5）
  message_thread_id    INTEGER,               -- 實際送出的主題 ID；Telegram 送出時不可為 NULL
  payload_json         TEXT NOT NULL,
  silent               INTEGER NOT NULL DEFAULT 0, -- 對應 disable_notification（定案 D6）
  status               TEXT NOT NULL CHECK (status IN ('pending','sent','failed')),
  attempts             INTEGER NOT NULL DEFAULT 0,
  provider_message_id  TEXT,
  last_error           TEXT,
  sent_at              TEXT,
  created_at           TEXT NOT NULL,
  updated_at           TEXT NOT NULL
);

-- 警示
CREATE TABLE alert (
  alert_id         TEXT PRIMARY KEY,
  market           TEXT,
  trade_date       TEXT,
  severity         TEXT NOT NULL CHECK (severity IN ('info','warning','critical')),
  code             TEXT NOT NULL,              -- 例：DATA_MISSING_1M、LOCK_FAILED、HALT_ANOMALY
  message          TEXT NOT NULL,
  context_json     TEXT,
  resolved_at      TEXT,
  resolved_by      TEXT,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);

-- 異動紀錄（重算、人工覆核、設定變更）
CREATE TABLE audit_log (
  audit_id         TEXT PRIMARY KEY,
  entity           TEXT NOT NULL,              -- 'sim_fill'、'pool_daily'、'strategy_config'
  entity_key       TEXT NOT NULL,
  action           TEXT NOT NULL,              -- 'recompute'、'manual_review'、'config_change'
  before_json      TEXT,
  after_json       TEXT,
  actor            TEXT NOT NULL,              -- 'system' 或人員／Bot 名稱
  reason           TEXT,
  created_at       TEXT NOT NULL
);

-- 非祕密的系統行為設定（Token 等祕密資訊不得寫入）
CREATE TABLE app_setting (
  setting_key      TEXT PRIMARY KEY,           -- 例：notify.quiet_hours、notify.us_post_market_silent
  setting_value    TEXT NOT NULL,
  description      TEXT,
  updated_by       TEXT NOT NULL,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);

-- 交易日曆快取
CREATE TABLE trading_calendar (
  market           TEXT NOT NULL,
  date             TEXT NOT NULL,
  is_trading_day   INTEGER NOT NULL CHECK (is_trading_day IN (0,1)),
  is_half_day      INTEGER NOT NULL DEFAULT 0 CHECK (is_half_day IN (0,1)),
  open_time        TEXT,
  close_time       TEXT,
  source           TEXT NOT NULL,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL,
  PRIMARY KEY (market, date)
);
```

### 11.3 Dashboard 用檢視（預留）

```sql
CREATE VIEW v_equity_curve AS
  SELECT pool_id, trade_date, day_index, equity_close_x100, equity_close_rule_x100,
         daily_return_pct, drawdown_pct, status
  FROM pool_daily WHERE status IN ('settled','no_trade');

CREATE VIEW v_trades AS
  SELECT o.pool_id, o.market, o.trade_date, o.symbol, o.name, o.buy_limit_price,
         o.target_sell_price, f.fill_status, f.buy_price_exec, f.sell_price_exec,
         f.buy_time, f.sell_time, f.quantity_shares, f.net_pnl_x100, f.net_return_pct,
         f.mae_pct, f.mfe_pct, f.flags
  FROM daily_order o JOIN sim_fill f ON f.order_id = o.order_id AND f.is_current = 1;
```

### 11.4 統計指標定義（`strategy_stats_daily`）

| 指標 | 定義 |
|---|---|
| 達標率 | `TAKE_PROFIT` 筆數 ÷（`TAKE_PROFIT` ＋ `CLOSE_OUT`）筆數 |
| 平均淨報酬率（P2） | 所有已成交筆的 `net_return_pct` 平均 |
| 總淨報酬（P1、F1） | `E_t ÷ E_0 − 1` |
| 獲利因子（P3、F2） | 所有 `net_pnl > 0` 加總 ÷ 所有 `net_pnl < 0` 加總的絕對值 |
| 最大資金回落（P4、F3） | 以每日 `equity_close` 計算的歷史高點回落最大值 |
| 單日最大虧損（P5） | 所有交易日 `daily_return_pct` 的最小值 |
| 資料缺漏比例 | 見第 3.5 節；美股於第 20 個交易日用於 Polygon.io 升級評估 |
| 半倉天數 | 美股 `allocation_ratio = 0.5` 且 `N = 1` 的交易日數 |
| 左尾比（原 P6，僅供參考） | 最差 5% 交易日（依 `daily_return_pct` 排序，至少 1 天）的平均虧損絕對值 ÷ 有成交且當日淨損益為正之交易日的平均報酬率；不列入過關判定（定案 D8） |

> 所有指標一律以保守成本（主帳）計算（定案 D2）。依定案 D8，過關線 P6 取消，左尾比沿用「當日淨損益為正的交易日」計算、只供參考；`gate_status` 只依 P1–P5 與 F1–F3 判定，且任何結果都不會停止系統執行。空手日不列入 P5 與左尾比的分母；美股半倉日照常列入。

---

## 12. Web Dashboard 預留 API 邊界

Phase 1 **不實作** Web Dashboard，但要先把邊界定好，避免日後改資料結構：

1. **核心引擎與呈現分離**：Dashboard 只能透過下列唯讀 API（或第 11.3 節檢視）讀資料，不得直接寫入任何帳本表。
2. **所有寫入都經由排程工作或管理指令**，Dashboard 若日後需要「人工覆核」功能，走獨立的寫入端點並寫 `audit_log`。
3. 預留欄位：`owner_id`、`display_name`、`tags`、`note`、`pick_reason`、`gate_detail_json`。

### 12.1 唯讀 API（規格，Phase 3 實作）

| 方法與路徑 | 用途 | 主要回傳 |
|---|---|---|
| `GET /api/v1/pools` | 資金池清單 | `pool_id`、市場、幣別、起始本金、目前淨值、狀態 |
| `GET /api/v1/pools/{pool_id}/equity?from=&to=` | 淨值曲線 | 每日期初、期末、報酬率、回落（主帳與對照） |
| `GET /api/v1/pools/{pool_id}/days/{trade_date}` | 單日詳情 | 候選池、掛單、成交明細、旗標 |
| `GET /api/v1/trades?pool_id=&from=&to=&status=` | 交易清單（分頁） | `v_trades` 欄位 |
| `GET /api/v1/pools/{pool_id}/stats?as_of=` | 統計與門檻 | `strategy_stats_daily` 與 `gate_detail_json` |
| `GET /api/v1/alerts?resolved=` | 警示清單 | `alert` 欄位 |
| `GET /api/v1/configs/{config_version}` | 策略參數版本 | `params_json` |

API 慣例：JSON 格式；金額同時回傳 `*_x100` 整數與格式化字串；時間含時區偏移；分頁用 `cursor`；版本前置路徑 `/api/v1`。

### 12.2 未來寫入端點（僅保留命名，不實作）

| 方法與路徑 | 用途 |
|---|---|
| `POST /api/v1/reviews/{order_id}` | 人工覆核 `PENDING_REVIEW` |
| `POST /api/v1/alerts/{alert_id}/resolve` | 結案警示 |

---

## 13. 驗收條件

### 13.1 功能驗收（Phase 1 出場前必須全數通過）

| # | 測試情境 | 預期結果 |
|---|---|---|
| A1 | 台股升降單位：`floor_to_tick` 與 `ceil_to_tick` 在 9.99、10、49.97、50、99.95、100、499.5、500、999、1000 等邊界 | 結果全部為合法價格，且方向正確 |
| A2 | 台股目標賣價超過漲停 | 截斷為漲停價，加註 `TARGET_AT_LIMIT_UP`；盤中不認列停利 |
| A3 | 台股開盤價 ≤ 買價 | 以開盤價成交，賣單從 09:01 起檢查 |
| A4 | 某根分 K 的最低價剛好等於買價 | 不算成交 |
| A5 | 同一根分 K 同時穿過買價與目標賣價 | 只認列買進，賣單從下一根起檢查 |
| A6 | 買進後全天未穿過目標 | `CLOSE_OUT`，以官方收盤價平倉 |
| A7 | 台股收盤等於跌停價 | 入帳並加註 `LIMIT_DOWN_LOCK`，統計次數 +1 |
| A8 | 缺 1 分 K、有 5 分 K | 改用 5 分 K，加註 `FALLBACK_5M` |
| A8a | 台股冷門股：富果 1 分 K 234 根（無成交分鐘沒有 K 棒）、量與官方一般交易吻合、收盤吻合、最長空白 3 分鐘 | 用 1 分 K，不加註 `FALLBACK_5M`、不產生警示（第 7.4.3 節） |
| A8b | 台股 MI_INDEX 初版（只有 `raw`，`regular` 尚無法計算）且量吻合 | 用 1 分 K |
| A8c | 台股 1 分 K 量比官方少 7%／最長空白超過 15 分鐘／最後收盤與官方不符 | 判定確實缺漏：改用 5 分 K（`FALLBACK_5M`），警示 `DATA_MISSING_1M` 寫明不符項目與數字 |
| A8d | 台股冷門股 5 分 K 少於 52 根但量與收盤吻合 | 用 5 分 K，不降為日線 |
| A8e | 台股官方成交量取不到 | 退回 260 根門檻；只發 `BAR_COUNT_LOW`（warning），不產生 `DATA_MISSING_1M`、不升級 critical |
| A8f | 同一檔股票連續 2 個交易日確實缺漏／不同股票各缺一天 | 前者產生 `DATA_MISSING_1M_STREAK`（critical，`key` 為股票代號）；後者不產生 |
| A9 | 台股只有日線且 `O > 買價`、`L < 買價`、`H > 目標` | `CLOSE_OUT`＋`AMBIGUOUS_CONSERVATIVE` |
| A10 | 美股只有日線且 `O ≤ 買價`、`H > 目標` | `CLOSE_OUT`＋`FALLBACK_DAILY`（不認列停利） |
| A11 | 美股收盤時停牌 | `PENDING_REVIEW`、不入帳、`critical` 警示；隔日該市場空手直到覆核 |
| A12 | 台股候選只有 1 檔 | 當日空手，`pool_daily.status = no_trade`，推播 `no_trade` 並說明「候選不足 2 檔」 |
| A12a | 美股候選只有 1 檔（期初 USD 30,000） | 做 1 檔、`w = 0.5`：`B = 15,000.00`、`reserved_cash = 15,000.00`；盤前表標示「半倉」；`half_position_days` +1 |
| A12b | 美股候選 0 檔 | 當日空手，推播 `no_trade` |
| A12c | 美股或台股 2 檔 | 各 `w = 0.5`，保留現金只有捨去零數 |
| A12d | 美股或台股 3 檔 | 各 `w = 1/3`，`B_i = floor(E_{t-1} ÷ 3)` |
| A13 | 某檔買不起 1 張／1 股 | `SKIPPED_ZERO_QTY`，預算不轉給其他檔 |
| A14 | 台股成本：`d = 0.3`（3 折）、單筆金額很小 | 手續費套用最低 20 元；證交稅無條件捨去；保守成本取 `max(細算, 0.40%)` |
| A15 | 美股成本：停利與收盤平倉 | 分別為 3 bps 與 53 bps；保守成本取 `max(細算, 0.15%)` |
| A16 | 連續 3 天複利 | 每日期初 = 前日期末（含閒置現金），與手算一致 |
| A17 | 美股排程跨夏令／冬令切換週 | 美東時間不變，台北時間自動差 1 小時 |
| A18 | 證交所優惠稅率超過 2027/12/31 | 自動改用 0.3% 並發出警示 |
| A19 | Telegram 訊息超過 4,096 字元 | 自動分段送出，順序正確 |
| A20 | 半日市、休市、臨時休市 | 不產生掛單；已鎖定才宣布休市則全數 `NO_FILL` 並加註 |
| A21 | Telegram 送出時 `DAYTRADE_TELEGRAM_THREAD_ID` 未設定 | 拒絕送出、不發到群組主頻道，產生 `NOTIFY_THREAD_MISSING` 警示；設定後重送成功且只送一次 |
| A22 | 美股盤後推播（不論夏令或冬令） | payload 含 `message_thread_id` 且 `disable_notification: true`；台股 08:35 盤前推播為 `false` |
| A23 | 主帳與對照 | 同一筆交易 `net_pnl` 用保守成本、`net_pnl_rule` 用細算成本；過關指標只讀主帳 |
| A24 | 台股評分（`input-tw-scoring.md`） | 第 5.1.2 節驗算範例 A／B／C 的各因子分數與總分（92.0000、35.0000、72.0000）完全一致；同分依排序鍵決定；異常資料依旗標排除；`T86` 全市場失敗時 `S_inst = 0` 照常評分並警示 |
| A25 | 取消 P6、無限期執行（定案 D8） | P6 數值不影響 `gate_status`；第 60 個交易日之後仍照常產生掛單、結算與推播；`fail`／`early_warning` 只寫入統計與警示，不停止排程 |

### 13.2 冪等與重跑驗收

| # | 測試情境 | 預期結果 |
|---|---|---|
| B1 | 同一個 `reconcile` 工作連跑 3 次 | 帳本只有一份結果，推播只送一次 |
| B2 | 鎖定掛單後再次執行 `lock` | 不改動既有掛單，記錄 `skipped` |
| B3 | 修改某個過去交易日的原始行情後重算 | 產生新 `revision`、寫 `audit_log`，後續所有交易日期末淨值依序重算，掛單數量不變 |
| B4 | 對帳執行到一半程式中斷再重啟 | 不產生半套資料（單一交易日的結算在同一個資料庫交易內完成） |
| B5 | 兩個排程同時觸發同一工作 | 只有一個取得 `lease`，另一個直接結束 |
| B6 | Telegram 送出失敗 | 依退避重試，成功後不重複送 |

### 13.3 影子試跑驗收（Phase 1 → Phase 2 閘門）

- 兩個市場各連續 5 個交易日自動執行，無人工介入即完成所有工作。
- 市場情報員逐筆比對真實行情，對帳結果 100% 正確。
- 盤前推播都在開盤前送達（台股 09:00 前、美股美東 09:30 前）。

---

## 14. 非功能需求

### 14.1 冪等性

- 每個排程工作以 `job_key = '{market}:{trade_date}:{job_type}'` 唯一識別；已 `succeeded` 的工作再次觸發直接略過。
- 寫入一律用「先查後寫」或 `INSERT … ON CONFLICT DO NOTHING／DO UPDATE`；推播以 `dedupe_key` 排除重複。
- 掛單一旦 `locked`，任何工作都不得修改價格與數量。

### 14.2 重跑安全

- 對帳只讀 `raw_bar_snapshot`；重跑時若重新取得的資料 `content_hash` 不同，產生新快照、加註 `DATA_REVISED`，以新 `revision` 寫入，舊版保留（`is_current = 0`）。
- 單一交易日的結算（`sim_fill`、`pool_daily`、`strategy_stats_daily`）在**同一個資料庫交易**內完成。
- 提供管理指令「從某日起重算」，用於修正錯誤；執行前自動備份資料庫檔。

### 14.3 資料缺失警示

| 警示代號 | 觸發條件 | 等級 |
|---|---|---|
| `DATA_MISSING_DAILY` | 盤前必要日線或名單在預算內重試後仍取不到，且沒有可用的快照（注意股、除權息永遠沒有） | critical（當日空手） |
| `DATA_STALE_SNAPSHOT` | 盤前日線、當沖標的名單或處置股在預算內重試後仍失敗，改用符合規則的快照；訊息須含快照時間（台北） | critical（沿用快照繼續選股，資料可能過期） |
| `DATA_MISSING_1M` | 盤後 1 分 K 真的取不到（0 根），或台股 1 分 K 對不上官方成交量／收盤價、空白超過 15 分鐘（第 7.4.3 節）；美股為根數低於 370 根。每檔股票一筆，已降級 | warning |
| `DATA_MISSING_1M_STREAK` | **同一檔股票**連續 2 個交易日 `DATA_MISSING_1M`（不同股票各缺一天不算） | critical |
| `BAR_COUNT_LOW` | 分 K 根數低於 `min_bar_count`；台股只在無法取得官方成交量、暫以根數判定時產生（訊息會註明），不代表確實缺漏 | warning |
| `CLOSE_MISMATCH` | 分 K 收盤與官方收盤差異 > 0.5% | warning |
| `LIMIT_PRICE_MISMATCH` | 自算漲跌停價與官方不一致 | warning |
| `LOCK_FAILED` | 鎖定時點無法產生掛單 | critical |
| `HALT_ANOMALY` | 收盤時停牌 | critical |
| `TAX_RATE_EXPIRED` | 台股當沖優惠稅率過期 | critical |
| `T86_MISSING_DEGRADED` | 當日全市場 `T86` 取不到，台股法人籌碼子項以 0 計 | warning |
| `NOTIFY_FAILED` | 推播重試 5 次仍失敗，或主題不存在／權限不足 | warning |
| `NOTIFY_THREAD_MISSING` | 未設定 `message_thread_id`，拒絕送出 | critical（寫本機紀錄） |
| `DATA_GAP_RATIO_HIGH` | 第 20 個交易日起美股 `data_gap_ratio ≥ 5%` | warning（觸發 Polygon.io 升級評估） |
| `GATE_EARLY_WARNING` | 觸發 `plan.md` 第 4.6 節任一提前警示 | critical |

### 14.4 其他

| 類別 | 要求 |
|---|---|
| 數值精度 | 價格、比例一律十進位定點運算；金額存整數；捨入規則逐一明列並有測試 |
| 時間 | 內部一律存含時區偏移的時間；顯示給使用者時標明時區（台北時間標「台北」，美股盤中時間標「美東」） |
| 不偷看未來 | 盤前模組的資料查詢必須帶「截止時間」參數，單元測試要驗證不會讀到截止時間之後的資料 |
| 外部 API 禮貌 | 證交所請求間隔 2–3 秒；Finnhub 免費額度每分鐘 60 次；所有供應商都要有流量限制與退避 |
| 可觀測性 | 每個工作輸出結構化執行紀錄（開始、結束、耗時、筆數、錯誤） |
| 備份 | 每日對帳完成後備份資料庫檔，保留最近 30 份 |
| 安全 | 祕密資訊只放環境變數或祕密管理工具；資料庫與紀錄檔不得出現 Token |
| 隔離 | 不讀寫原有波段系統的任何檔案、資料庫或排程；Telegram 只發到本專案專屬主題 |
| 效能 | 單市場每日盤後對帳（3 檔）應在 2 分鐘內完成（不含外部 API 等待） |

---

## 15. 策略參數總表（`strategy_config.params_json`）

| 參數 | 市場 | 預設值 | 說明 |
|---|---|---|---|
| `initial_capital` | TW／US | 1,000,000／30,000 | 起始本金 |
| `tw.min_picks`／`us.min_picks` | TW／US | 2／1 | 不足即空手（定案 D1） |
| `max_picks` | TW／US | 3／3 | 每日最多檔數 |
| `max_position_ratio` | TW／US | 0.5／0.5 | 單檔資金上限比例；`w(N) = min(1 ÷ N, 0.5)`（定案 D1） |
| `tw.price_min`／`tw.price_max` | TW | 30／300 | 股價區間（元） |
| `tw.avg_vol_3d_min` | TW | 5,000 張 | 前 3 日均量 |
| `tw.vol_1d_min` | TW | 3,000 張 | 前 1 日成交量 |
| `tw.avg_value_3d_min` | TW | 3 億元 | 前 3 日均成交值 |
| `tw.range_3d_min`／`max` | TW | 2.5%／7.5% | 前 3 日平均振幅 |
| `tw.score_weights` | TW | 0.4／0.3／0.3 | 量能、振幅、趨勢籌碼（須與 `tw.scoring.weights` 一致） |
| `tw.scoring` | TW | 見下方 JSON | 台股評分函式細部係數（第 5.1.2 節，`input-tw-scoring.md` 定稿） |
| `tw.max_per_group` | TW | 2 | 同族群上限 |
| `tw.buy_mode` | TW | `A` | `A` 平盤微折、`B` 平盤直掛 |
| `tw.buy_discount` | TW | 0.005 | 模式 A 折扣 |
| `tw.target_multiplier` | TW | 1.02 | 目標賣價倍數（+2% 停利） |
| `tw.fee_rate`／`tw.fee_discount`／`tw.fee_min` | TW | 0.001425／0.3／20 | 手續費（3 折，定案 D3，供細算對照） |
| `tw.daytrade_tax_rate`／`tw.daytrade_tax_until` | TW | 0.0015／2027-12-31 | 當沖證交稅 |
| `tw.normal_tax_rate` | TW | 0.003 | 優惠期滿後稅率 |
| `tw.min_roundtrip_cost_rate` | TW | 0.0040 | 保守摩擦下限（主帳，定案 D2） |
| `tw.buy_scan_end`／`tw.sell_scan_end` | TW | 13:24／13:24 | 盤中掃描截止 |
| `us.market_cap_min`／`us.market_cap_relaxed` | US | 10B／5B | 市值門檻 |
| `us.price_min`／`us.price_max` | US | 20／500 | 股價區間（美元） |
| `us.adv20_min`／`us.adv20_value_min` | US | 2,000,000 股／100M | 流動性 |
| `us.atr_pct_min`／`max` | US | 1.8%／5.5% | ATR% |
| `us.premarket_vol_min` | US | 100,000 股 | 08:45–09:15 盤前量 |
| `us.premarket_change_min`／`max` | US | +0.8%／+4.5% | 盤前漲幅 |
| `us.giveback_max` | US | 50% | 09:00–09:15 回吐上限 |
| `us.max_per_sector` | US | 1 | 同 GICS Sector 上限 |
| `us.trade_half_days` | US | false | 半日市是否交易 |
| `us.buy_multiplier` | US | 0.998 | 買價倍數 |
| `us.target_multiplier` | US | 1.02 | 目標賣價倍數（+2% 停利） |
| `us.qty_buffer` | US | 1.001 | 股數費用緩衝 |
| `us.cost_mode` | US | `standard` | `standard`／`ibkr_pro`／`flat` |
| `us.reg_fee_rate`／`us.moc_slippage_rate` | US | 0.00003／0.0005 | 規費與收盤滑價 |
| `us.min_roundtrip_cost_rate` | US | 0.0015 | 保守摩擦下限（主帳，定案 D2） |
| `us.catalyst_bonus_enabled` | US | false | 國會揭露／社群情緒加分（Phase 1 預設關閉） |
| `strict_penetration` | 兩者 | true | 嚴格穿價 |
| `close_mismatch_threshold` | 兩者 | 0.5% | 收盤價差異警示門檻 |
| `min_bar_count` | TW／US | 260／370 | 分 K 完整度門檻（台股只在無法取得官方成交量時作為退路，第 7.4.3 節） |
| `tw.volume_match_tolerance` | TW | 0.005 | 1 分 K（及 5 分 K）成交量合計與官方參考值的相對差距容許值（第 7.4.3 節）；程式讀不到時用預設值，既有參數版本不必改版 |
| `tw.max_gap_minutes_1m` | TW | 15 | 09:00–13:24 最長連續無 K 棒分鐘數上限（第 7.4.3 節） |
| `data_gap_ratio_threshold` | US | 5% | Polygon.io 升級評估門檻（定案 D7） |

`tw.scoring` 結構（所有數值以字串存於 JSON，讀取時直接轉成 `Decimal`，避免浮點誤差）：

```json
{
  "tw": {
    "scoring": {
      "weights": { "volume_momentum": "0.40", "range_fitness": "0.30", "trend_and_inst": "0.30" },
      "volume": { "mav_days": 5, "ratio_cap": "2.0", "ratio_threshold": "1.2", "below_threshold_penalty": "0.5" },
      "range": { "avg_days": 3, "sweet_min": "0.040", "sweet_max": "0.050", "max_distance": "0.025" },
      "trend_and_inst": {
        "ma_short_days": 5, "ma_long_days": 20,
        "ma_short_points": "10.0", "ma_long_points": "10.0",
        "inst_lookback_days": 3,
        "inst_both_buy_points": "10.0", "inst_one_buy_net_pos_points": "7.0",
        "inst_one_buy_net_nonpos_points": "3.0", "inst_none_buy_points": "0.0"
      },
      "precision_decimals": 4,
      "rounding_mode": "ROUND_HALF_UP"
    }
  }
}
```

> 推播相關設定（chat_id、主題 ID、靜音時段）不屬於策略參數，放在環境變數與 `app_setting`（第 10.5 節），修改不需要開新的 `strategy_config` 版本。

---

## 16. 已知限制與尚待確認事項

### 16.1 已知限制（紙上模擬天生無法消除）

1. 嚴格穿價只能部分模擬排隊；實盤的成交量限制（掛單量大於當時成交量）不在模擬內。
2. 台股收盤鎖跌停時，模擬仍以收盤價平倉；實盤可能被迫留倉並失去當沖稅率優惠。
3. 美股 `yfinance` 為非官方介面，分 K 可能漏掉極端高低點；依定案 D7，於 Phase 2 第 20 個交易日依資料缺漏比例評估是否升級 Polygon.io（約 USD 29／月）。
4. 台股 09:00 那根分 K 只用官方開盤價判定，可能少算部分開盤後瞬間回測的成交（偏保守）。
5. 台股族群分散 Phase 1 以證交所產業別代理，分類較粗。

### 16.2 已定案事項

使用者已於 2026-12-01 確認 D1–D8（美股 1 檔半倉、保守摩擦主帳、台股 3 折、現有主機 Python＋SQLite、既有群組新主題、美股盤後靜音、Polygon.io 第 20 個交易日評估、取消 P6 並無限期持續執行），台股評分函式細部係數亦已定稿，完整內容與落實位置見 `plan.md` 第 8 章。

### 16.3 原尚待確認事項（已結案）

- 第 11.4 節 P6「達標日」的精確定義：依定案 D8 取消 P6，不再需要定義。
- 台股評分函式細部係數：台股情報員已於 2026-12-01 定稿（`input-tw-scoring.md`），已寫入第 5.1.2、5.1.3 節與第 15 章 `tw.scoring`。
