# 操作規格：從觸發到推播

- **文件版本**：v1.0.0
- **建立日期**：2026-12-07（Asia/Taipei）
- **撰寫**：Engineering Lead
- **性質**：只描述實際怎麼觸發、誰做哪一步、失敗時怎麼處理；不改策略參數，也不取代 `spec.md` 第 9 章的排程定義。
- **來源**（以實際檔案為準）：
  - `/workspace/agent-updates/fleet-checkup-1207/daytrade/routines.md`（「當沖每天賺一萬」例行工作草稿與 prompt）
  - `/workspace/agent-updates/fleet-checkup-1207/daytrade/suggestions.md`（把報告餵進選股的建議，尚未採用）
  - `src/daytrade/scheduler.py`、`src/daytrade/jobs.py`、`src/daytrade/cli.py`
  - `src/daytrade/notify/outbox.py`、`src/daytrade/notify/telegram.py`
  - `src/daytrade/reconciler.py`、`src/daytrade/ledger.py`
  - `README.md`（排程定義不會自行啟動）

---

## 1. 從觸發到推播的完整流程

### 1.1 先看這段通則

實際觸發的是「當沖每天賺一萬」這個 Bot 的 Grok 例行工作，不是程式自己跑起來的排程器。`src/daytrade/scheduler.py` 開頭註明它只是排程**定義**（對應 `spec.md` 第 9 章）：不會建立 cron、常駐行程或背景執行緒。`README.md` 與 `src/daytrade/cli.py` 也寫了同一件事。該檔裡的 `RETRY_UNTIL` 目前沒有被任何程式引用。

`routines.md` 開頭註明：這些例行工作在該份草稿寫成時「尚未建立、尚未套用」。以下流程是依這份草稿的約定，對照程式進入點整理出來的。工作目錄為 `/workspace/daytrade-planner`，執行方式為 `.venv/bin/python -m daytrade`。

共通規則（`routines.md`「排程通則」、`jobs.run_job`、`cli.cmd_run_job`）：

- 一次只跑一個 `--job`。盤前依序跑 `prepare` → `lock` → `notify_pre`；盤後依序跑 `reconcile` → `notify_post`。不要加 `--dry-run`（那只預覽推播，不會真的送出）。
- 未給 `--date` 時，程式用該市場當地「今天」。前一交易日要先算出日期再傳入 `--date`。
- 程式結束狀態為 `succeeded`、`skipped`、`done`、`busy` 或 `failed`；結束碼 1 代表 `failed`。`skipped`（含休市）與已經做過的 `done` 視為略過，不是失敗。同一工作若租約還在，會回 `busy`。
- 起始日：從 2026-12-08（二）開始跑。草稿 prompt 開頭有起始守衛，台北日期早於這一天就靜默結束。

下列每一步都標明是【例行工作】、【Bot】還是【程式】。

### 1.2 台股盤前（平日 08:40 台北）

【例行工作】名稱 `daytrade-tw-premarket`。排程 `40 8 * * 1-5`，時區 `Asia/Taipei`。timing 為 `flexible`；`earlyMinutes: 0`（不要提早，要等情報員當天報告）；`lateMinutes: 0`（最晚 08:40 開始，好在 09:00 開盤前完成鎖定與推播）。首次應跑：2026-12-08（二）08:40 台北。來源：`routines.md` 第 1 節。

`routines.md` 註明：程式規格裡的鎖定時間是 08:30（見 `scheduler.py` 的 `daytrade-tw-lock`，以及 `job_prepare` 台股選股截止時間）；為了等情報員，使用者已改到 08:40，鎖定會晚約 10 分鐘，仍在開盤前。

1. 【Bot】若此刻的台北日期早於 2026-12-08，什麼都不要做，保持靜默並結束。
2. 【Bot】先確認台股情報員「今天這個台股交易日」的報告已到。判斷順序：先看檔案 `data/intel/TW-YYYY-MM-DD.txt`（日期為台股當地今天）是否存在且內容是當天報告；沒有檔案再嘗試讀情報員或本 Bot 主對話裡，情報員當天傳來的完整報告。不要拿舊日期的報告湊。
3. 【Bot】若當天報告確認不到：當日空手，不要跑下面的選股、鎖定與盤前推播。在本機紀錄註明原因。若是因為排程讀不到對話、也還沒有約定檔案，第一次發生時把這個限制交給經理 Bot，之後同樣情況保持靜默。
4. 【程式】若確認報告已到，依序執行（不要加 `--dry-run`，也不必加 `--date`）：
   - `.venv/bin/python -m daytrade run-job --market TW --job prepare`（`jobs.job_prepare`：非交易日或資金池尚未起算則 `skipped`；抓資料、寫入當日候選池與警示）
   - `.venv/bin/python -m daytrade run-job --market TW --job lock`（`jobs.job_lock`：已鎖定則不再改單；前一交易日未結算則本日空手並發 `PREV_UNSETTLED`；沒有盤前候選池則 `LOCK_FAILED` 空手；否則計算並鎖定掛單，把盤前或空手訊息放入外送匣）
   - `.venv/bin/python -m daytrade run-job --market TW --job notify_pre`（`jobs.job_notify_pre` → `_dispatch_day`：送出當日 `pre_market`、`no_trade` 與相關警示）
5. 【Bot】每一步看畫面輸出的 JSON 狀態與結束碼。休市或狀態為 `skipped`、`done`：視為略過，保持靜默。三步都成功且沒有嚴重警示、推播也有送出：保持靜默。

### 1.3 台股盤後（平日 14:35 台北）

【例行工作】名稱 `daytrade-tw-postmarket`。排程 `35 14 * * 1-5`，時區 `Asia/Taipei`。timing 為 `flexible`；`earlyMinutes: 0`（不要早於 14:35，以免官方盤後資料還沒齊）；`lateMinutes: 15`。首次應跑：2026-12-08（二）14:35 台北。此步是對帳，不必等情報員當天報告。來源：`routines.md` 第 2 節。

`scheduler.py` 把 `daytrade-tw-reconcile` 定義在 14:30、`daytrade-tw-notify-post` 定義在 14:35；實際操作是同一則例行工作在 14:35 依序跑完兩步。

1. 【Bot】若此刻的台北日期早於 2026-12-08，什麼都不要做，保持靜默並結束。
2. 【程式】依序執行（不要加 `--dry-run`）：
   - `.venv/bin/python -m daytrade run-job --market TW --job reconcile`（`jobs.job_reconcile`：資金池尚未起算則 `skipped`；非交易日且當天沒有 `pool_daily` 也 `skipped`；否則抓官方日線與分 K、對帳、結算、統計，並在可結算時把盤後訊息放入外送匣。若當日狀態為 `pending_review`，不產生盤後報表，直到人工覆核完成）
   - `.venv/bin/python -m daytrade run-job --market TW --job notify_post`（`jobs.job_notify_post`：送出當日 `post_market` 與相關警示）
3. 【Bot】每一步看畫面輸出的 JSON 狀態與結束碼。休市或狀態為 `skipped`、`done`：視為略過，保持靜默。兩步都成功且沒有嚴重警示、推播也有送出：保持靜默。

對帳過程中，`jobs._gate_alerts` 會一併檢查驗證節點（對應 `spec.md` 第 9.4 節的 `daytrade-gate-check`）。這不是獨立的例行工作，而是結算時由程式寫入統計與警示，不會停止後續排程。

### 1.4 美股（紐約 09:20：先補前一交易日盤後，再做當天盤前）

【例行工作】名稱 `daytrade-us-premarket`。排程 `CRON_TZ=America/New_York 20 9 * * 1-5`，時區必須是 `America/New_York`，不可改寫成台北固定鐘點，否則夏令時間會錯開一小時。冬令美東 09:20＝台北 22:20；夏令美東 09:20＝台北 21:20。timing 為 `flexible`；`earlyMinutes: 5`（最早美東 09:15）；`lateMinutes: 0`（最晚美東 09:20 開始，好在 09:20 鎖定、09:30 開盤前推播）。首次應跑：2026-12-08（二）美東 09:20。來源：`routines.md` 第 3 節。

這一則已把原「美股盤後」併進來：平日若碰到美股休市，仍要先補前一交易日對帳；當天不是交易日就不要跑盤前選股。週五的盤後會等到下一個平日的這則例行工作才跑（通常是週一美東 09:20）。

`scheduler.py` 仍分別定義美股 `prepare` 08:45、`lock` 09:20、`notify_pre` 09:21，以及 `reconcile` 16:20、`notify_post` 16:25（均為美東時間）。這些是規格定義，不是實際觸發時點。實際操作沒有另開一則美股盤後例行工作。

1. 【Bot】若此刻的台北日期早於 2026-12-08，什麼都不要做，保持靜默並結束。
2. 【Bot】先算出美股當地的今天與前一交易日（前一交易日不是日曆上的昨天，要跳過週末與美股休市日）。可用 `daytrade.calendar` 的 `market_today`、`prev_trading_day`、`is_trading_day`。
3. 【程式】不論今天是不是交易日，只要前一交易日還沒對帳，就先依序執行（把 `PREV` 換成算出的前一交易日，不要加 `--dry-run`）：
   - `.venv/bin/python -m daytrade run-job --market US --job reconcile --date PREV`
   - `.venv/bin/python -m daytrade run-job --market US --job notify_post --date PREV`
   若這兩步已是 `skipped` 或 `done`，視為已經對過，繼續往下。
4. 【Bot】若今天不是美股交易日：不要跑盤前選股，對帳段結束後保持靜默（除非對帳段有需要使用者決定的事）。
5. 【Bot】若今天是美股交易日：先確認美股情報員「今天這個美股交易日」的報告已到。判斷順序：先看檔案 `data/intel/US-YYYY-MM-DD.txt`（日期為美股當地今天）是否存在且內容是當天報告；沒有檔案再嘗試讀對話。不要拿舊日期的報告湊。
6. 【Bot】若當天報告確認不到：今天空手，不要跑下面的選股、鎖定與盤前推播（前一交易日對帳該做的仍要做完）。在本機紀錄註明原因。若是因為排程讀不到對話、也還沒有約定檔案，第一次發生時把這個限制交給經理 Bot，之後同樣情況保持靜默。
7. 【程式】若確認報告已到，再依序執行當天盤前（不要加 `--date`，也不要加 `--dry-run`）：
   - `.venv/bin/python -m daytrade run-job --market US --job prepare`（非交易日、資金池尚未起算，或美股半日市且參數不交易半日市：`skipped`）
   - `.venv/bin/python -m daytrade run-job --market US --job lock`（在 09:20 鎖定時點做最後一次篩選與掛單；半日市且不交易則空手，原因為 `HALF_DAY`；前一交易日未結算則 `PREV_UNSETTLED` 空手）
   - `.venv/bin/python -m daytrade run-job --market US --job notify_pre`
8. 【Bot】休市、略過或全部成功且沒有嚴重警示、推播也有送出：保持靜默。

### 1.5 週報（週六 10:00 台北）

【例行工作】名稱 `daytrade-weekly-report`。排程 `0 10 * * 6`，時區 `Asia/Taipei`。timing 為 `flexible`（可用預設前後 15 分鐘）。首次應跑：2026-12-12（六）10:00 台北。週六跑是使用者指定的週報時間，請維持週六。來源：`routines.md` 第 4 節；鐘點與 `scheduler.py` 的 `daytrade-weekly-report` 一致。

1. 【Bot】若此刻的台北日期早於 2026-12-08，什麼都不要做，保持靜默並結束。
2. 【程式】執行（不要加 `--dry-run`）：
   - `.venv/bin/python -m daytrade run-job --market ALL --job weekly`（`jobs.job_weekly`：以當週一至週六為區間，彙總兩市場已結算或空手的交易日，把週報放入外送匣並立刻送出。`--date` 未指定時，`cli.cmd_run_job` 用台北「今天」，週六 10:00 執行時即為該週六。）
3. 【Bot】看畫面輸出的 JSON 狀態、結束碼，以及程式列出的週報內容。
4. 【Bot】成功時，用 WakeParent 把本週關鍵摘要帶到本 Bot 與使用者的 Grok Bot 聊天室，摘要至少包含：兩個市場各自已跑的累計交易日數、本週淨損益與目前淨值、空手天數，以及是否來到影子試跑滿 5 個交易日、或第 20 個交易日的資料品質檢視節點。Telegram 週報由程式自己推播到「無情交易」主題，不必在聊天室再轉貼全文。
5. 【Bot】若狀態為 `skipped` 且確實沒有可報的交易日：保持靜默。請注意：現行 `job_weekly` 在非 `--dry-run` 時一律回 `succeeded`（即使當週沒有已結算的交易日，仍會組一封週報並送出）；它也不會因為推播失敗而改回 `failed`。是否「無內容可報」由 Bot 依輸出內容判斷。

---

## 2. 分工

- **程式的任何改動**都歸 Engineering Lead，包括選股、鎖定、對帳、推播、CLI 與文件中涉及程式行為的修正。「當沖每天賺一萬」依職責不改選股程式。
- **選股條件、進出場價位和參數**由「當沖每天賺一萬」提出，使用者拍板後交給 Engineering Lead 改程式。
- 改完照規則交 Code Reviewer 獨立審查；審查通過後的部署或推送，另依當次授權執行。
- 例行工作的觸發、確認情報員報告、依狀態決定靜默或回報，由「當沖每天賺一萬」負責。
- 需要使用者決定的事，一律經由經理 Bot Tony Stark 轉達，不要由專職 Bot 直接問使用者。

---

## 3. 例外處理，以及什麼情況才找使用者

需要找使用者時，一律經由經理 Bot Tony Stark（`routines.md`「失敗與回報」）。不要因為一般失敗就叫醒經理。也不要自己改程式、自己下單或填覆核價。

### 3.1 正常與休市：保持靜默

下列情況不要呼叫 WakeParent，也不要傳訊給任何人（`routines.md`「失敗與回報」與各則 prompt）：

- 各步成功且沒有嚴重警示、推播也有送出。
- 休市，或程式狀態為 `skipped`、`done`。
- 因當天情報員報告沒到而空手（第一次因「排程讀不到對話、也還沒有約定檔案」除外，見 3.5）。

程式側：`job_prepare`／`job_lock` 在資金池尚未起算或當日不是交易日時回 `skipped`；`job_reconcile` 在資金池尚未起算，或非交易日且當天沒有 `pool_daily` 時回 `skipped`。這些都不是失敗。

### 3.2 失敗時：先自己查原因並重試一次

【Bot】失敗、嚴重資料缺失、推播被阻斷，或跌停鎖死、暫停交易而出現需要人工覆核的情況：先自己查原因，必要時在同一輪隔幾分鐘重試一次。不要自己改選股程式。來源：`routines.md`「失敗與回報」。

【程式】本身不會依 `scheduler.py` 的 `RETRY_UNTIL` 自動重試整份工作（該表未被引用）。實際的程式行為是：

- `jobs.run_job` 捕捉例外、寫入 `failed` 與遮蔽後的錯誤、回傳 `failed`，不會讓呼叫端崩潰。若失敗的是 `lock`，另外發出 `LOCK_FAILED` 嚴重警示。
- 同一工作已成功或已略過再次執行時，因冪等鍵回 `done`，不會重做。租約還在則回 `busy`。
- Telegram 送出時，`telegram.TelegramNotifier._post_with_retry` 會對單則訊息做有限次數的指數退避重試；若屬永久錯誤（例如 HTTP 400／403）則不再重試。
- 已標成 `failed` 的推播，可用 `python -m daytrade notify --retry-failed`（`outbox.retry_failed`）重新排入外送匣後再送。這是手動指令，不是排程自動做的。

### 3.3 推播被阻斷或送出失敗

`outbox.dispatch`（由 `job_notify_pre`、`job_notify_post`、`job_weekly` 呼叫）的實際處理：

- 未設定專屬主題 ID（`NOTIFY_THREAD_MISSING`）或未設定 Token／群組（`NOTIFY_CONFIG_MISSING`）：拒絕送出，外送匣列仍保持 `pending`，寫入嚴重警示與本機 `notify_blocked` 紀錄。不會改發到群組主頻道。文案見 `telegram._blocked_text`。
- 其他送出失敗：外送匣列改為 `failed`，寫入 `NOTIFY_FAILED` 警示（嚴重程度為 warning）。
- `jobs._dispatch_day`（盤前／盤後推播）在任何一則不是 `ok` 時，整份工作回 `failed`。
- `jobs.job_weekly` 即使推播失敗，現行實作仍回 `succeeded`。Bot 仍應依畫面輸出與外送匣結果，把「週報推播被阻斷」當成需要自查、必要時重試的情況。

### 3.4 人工覆核：不要自己填價

程式只在對帳結果為 `PENDING_REVIEW` 時進入待覆核，不會自動填出場價：

- 觸發條件（`reconciler.reconcile`）：官方標記暫停交易（`official.halted`）；沒有官方收盤價且無法依規則備援；或日線對帳缺少開高低資料。此時寫入 `HALT_ANOMALY` 或 `DATA_MISSING`，當日 `pool_daily` 狀態為 `pending_review`（`ledger.settle_day`）。覆核前該市場暫停新掛單；隔日 `job_lock` 會因前一日未結算而 `PREV_UNSETTLED` 空手。
- 待覆核期間不產生盤後報表（`jobs.job_reconcile`）。已經由人工覆核寫入的結果（`reviewed_by`）不會被後續自動對帳覆寫。
- 解除方式是 CLI `review`（`jobs.review_pending`）：必須由人提供出場價（`--sell-price`），並寫入 `audit_log`。

【Bot】若出現需要人工覆核的訂單，不要自己填價或改程式，把待覆核的訂單與原因交給經理 Bot 問使用者。

補充：台股收盤鎖跌停時，程式只在已用收盤價平倉的結果上加註 `LIMIT_DOWN_LOCK` 旗標（`reconciler.reconcile`），並在盤後或週報列出；**不會**改成 `PENDING_REVIEW`。這與 `routines.md` 把「跌停鎖死或暫停交易」一併寫成需要人工覆核的說法有出入，以程式為準。跌停鎖死仍應在盤後或週報裡讓使用者看到，但不需要 Bot 自行填價。

### 3.5 什麼情況才經由 Tony Stark 找使用者

只有需要使用者決定、或草稿明文要求轉達的事，才用 WakeParent 帶到「當沖每天賺一萬」與使用者的聊天室，再交給經理 Bot Tony Stark：

- 待覆核訂單與原因（見 3.4）。
- 因排程讀不到情報員對話、也還沒有約定檔案，而第一次判定報告沒到、當日空手：把這個限制交給經理 Bot；之後同樣情況保持靜默。
- 週報成功時的關鍵摘要（這是例行回報，不是異常）。若已到影子試跑滿 5 個交易日、或第 20 個交易日的資料品質檢視節點，而需要使用者決定下一步，也一併帶去。
- 推播因設定缺失而被阻斷，且重試後仍無法送出、需要使用者補設定時。

一般失敗先自查並重試；不要叫醒經理。無異常、略過或無內容可報時，不要傳給任何人。

---

## 4. 現況註明

- **情報員報告目前只當「今天跑不跑」的開關。** 例行工作在盤前先確認當天報告已到；確認不到就空手，不跑 `prepare`／`lock`／`notify_pre`。程式本身不讀報告內容：`src/daytrade` 裡沒有讀取 `data/intel/` 或解析報告的程式。台股選股仍只吃證交所／櫃買等官方資料；美股選股仍只吃種子清單、行情與既有的催化劑判斷。來源：`suggestions.md`「目前現況」，並以原始碼核對。
- **把報告餵進選股的建議尚未採用。** 建議全文見 `/workspace/agent-updates/fleet-checkup-1207/daytrade/suggestions.md`。該份文件寫明這只是建議、不是要現在改程式；若要做，應由經理派給 Engineering Lead。建議的穩妥接法是「官方硬條件仍是唯一放行門檻，報告只當加分或註記」，不要把情報員的波段標的直接當成當沖必選名單。
- **約定檔案是為了讓「報告已到」判斷穩得住。** 建議台股存到 `data/intel/TW-YYYY-MM-DD.txt`、美股存到 `data/intel/US-YYYY-MM-DD.txt`（日期用該市場當地交易日）。這一步是改例行工作與存檔約定，還不是改選股邏輯。`data/` 已在 `.gitignore`，不會把當日情報推進版控。
- **`scheduler.py` 與 `spec.md` 第 9 章是程式規格定義**，實際觸發時點與合併方式以第 1 章的例行工作為準，差異見該章各節說明。
