# 操作規格：從觸發到推播

- **文件版本**：v1.0.4
- **建立日期**：2026-12-07（Asia/Taipei）
- **修訂紀錄**：v1.0.0 初稿 → v1.0.1（2026-12-07）依 Code Reviewer 意見，對照程式修正對帳支路、週報查證方式、推播重試與待覆核後的掛單行為，並補上選股參數來源、美股半日市與嚴重警示的查法。 → v1.0.2（2026-12-08）策略停利改為 +2%，見 `spec.md` v1.2.4；本文件的觸發與推播步驟不變。既有資料庫需另開 `strategy_config` 版本後，紙上模擬才會用新停利。 → v1.0.3（2026-12-08）補充套用方式：使用者核准後，對紙上模擬資料庫執行 `daytrade bump-target --multiplier 1.02 --apply`（預設只預覽）。不要用 `init-db` 覆寫既有參數。已鎖定掛單與歷史成交不會被改寫；`effective_from` 之前的交易日仍用舊參數。見 `spec.md` v1.2.5。 → v1.0.4（2026-12-08）補上台股盤前必要資料的重試（含 600 秒時間預算、各資料集子預算與租約）、成功快照備援（只有日線與當沖標的名單可沿用，名單僅限前一交易日；處置股、注意股與除權息一律不沿用，取不到就當日空手），以及 `DATA_STALE_SNAPSHOT` 嚴重警示的查法與回報。
- **撰寫**：Engineering Lead
- **性質**：只描述實際怎麼觸發、誰做哪一步、失敗時怎麼處理；不改策略參數，也不取代 `spec.md` 第 9 章的排程定義。
- **來源**（以實際檔案為準；程式與 `routines.md` 矛盾時，操作步驟以程式為準，並在正文標出矛盾）：
  - `/workspace/agent-updates/fleet-checkup-1207/daytrade/routines.md`（「當沖每天賺一萬」例行工作草稿與 prompt）
  - `/workspace/agent-updates/fleet-checkup-1207/daytrade/suggestions.md`（把報告餵進選股的建議，尚未採用）
  - `plan.md` 第 5.3 節（規則參數由誰提出）
  - `src/daytrade/scheduler.py`、`src/daytrade/jobs.py`、`src/daytrade/cli.py`
  - `src/daytrade/notify/outbox.py`、`src/daytrade/notify/telegram.py`
  - `src/daytrade/reconciler.py`、`src/daytrade/ledger.py`、`src/daytrade/db/store.py`、`src/daytrade/alerts.py`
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
- **不要只看畫面就斷定「推播有送出」或「沒有嚴重警示」。** 非 `--dry-run` 時，`run-job` 只印一行狀態 JSON，查法見第 1.6 節。
- 起始日：從 2026-12-08（二）開始跑。草稿 prompt 開頭有起始守衛，台北日期早於這一天就靜默結束。`routines.md` 也寫了另一種做法：建立後先暫停，到 12/8 再啟用。

下列每一步都標明是【例行工作】、【Bot】還是【程式】。

### 1.2 台股盤前（平日 08:40 台北）

【例行工作】名稱 `daytrade-tw-premarket`。排程 `40 8 * * 1-5`，時區 `Asia/Taipei`。timing 為 `flexible`；`earlyMinutes: 0`（不要提早，要等情報員當天報告）；`lateMinutes: 0`（最晚 08:40 開始，好在 09:00 開盤前完成鎖定與推播）。首次應跑：2026-12-08（二）08:40 台北。來源：`routines.md` 第 1 節。

`routines.md` 註明：程式規格裡的鎖定時間是 08:30（見 `scheduler.py` 的 `daytrade-tw-lock`，以及 `job_prepare` 台股選股截止時間）；為了等情報員，使用者已改到 08:40，鎖定會晚約 10 分鐘，仍在開盤前。

1. 【Bot】若此刻的台北日期早於 2026-12-08，什麼都不要做，保持靜默並結束。
2. 【Bot】先確認台股情報員「今天這個台股交易日」的報告已到。判斷順序：先看檔案 `data/intel/TW-YYYY-MM-DD.txt`（日期為台股當地今天）是否存在且內容是當天報告；沒有檔案再嘗試讀情報員或本 Bot 主對話裡，情報員當天傳來的完整報告。不要拿舊日期的報告湊。
3. 【Bot】若當天報告確認不到：當日空手，不要跑下面的選股、鎖定與盤前推播。在本機紀錄註明原因。若是因為排程讀不到對話、也還沒有約定檔案，第一次發生時把這個限制交給經理 Bot，之後同樣情況保持靜默。當天不會有盤前推播；稍後的盤後對帳會走出第 1.3 節「交易日沒有 `pool_daily`」的支路。
4. 【程式】若確認報告已到，依序執行（不要加 `--dry-run`，也不必加 `--date`）：
   - `.venv/bin/python -m daytrade run-job --market TW --job prepare`（`jobs.job_prepare`：非交易日或資金池尚未起算則 `skipped`；抓資料、寫入當日候選池與警示）。台股必要資料（日線、當沖標的名單、處置股、注意股、除權息）取不到時，程式會先在時間預算內對每個資料集重試：最多 3 次（含首次），失敗後等待 5 秒、15 秒再試（此為資料層重試，另加在證交所每次請求既有的最多 5 次退避之上）。**整個 prepare 抓資料的時間有硬上限：開始後 600 秒或台北 08:50，取較早者**（08:40 開始就是 08:50）；預算用完就不再連線，立刻改走快照或空手。舊版不設上限時，5xx／429／連線失敗約 21 分鐘、請求逾時約 68 分鐘，會壓到 09:00 開盤前的 lock 與推播；現在最壞不超過 600 秒。工作租約 900 秒，大於預算加 300 秒緩衝，執行中不會被重疊觸發。快照規則：日線快照須已含前一交易日收盤；當沖標的名單只沿用「緊鄰前一交易日」的快照（更舊的一律不用）；處置股、注意股與除權息永遠不沿用快照，取不到就當日空手。每個資料集在總預算內另有子預算（日線約 1/3，其餘各約 1/6 起，沒用完的滾到後面），一項逾時不會讓後面的資料集完全抓不到。全部缺的資料集都有可用快照時，沿用快照繼續選股，並寫入嚴重警示 `DATA_STALE_SNAPSHOT`（文案含快照時間，標「台北」）；只要有任何一項沒有可用快照，就空手並寫入 `DATA_MISSING_DAILY`（訊息會列出缺哪幾項與原因，例如「已到 08:50 截止時間」，並說明處置股、注意股與除權息不沿用快照）。法人買賣超與產業別仍走既有降級，不套用快照備援。查法見第 1.6 節。
   - `.venv/bin/python -m daytrade run-job --market TW --job lock`（`jobs.job_lock`：已鎖定則不再改單；前一交易日未結算則本日空手並發 `PREV_UNSETTLED`；沒有盤前候選池則 `LOCK_FAILED` 空手；否則計算並鎖定掛單，把盤前或空手訊息放入外送匣）
   - `.venv/bin/python -m daytrade run-job --market TW --job notify_pre`（`jobs.job_notify_pre` → `_dispatch_day`：送出當日仍為 `pending` 的 `pre_market`、`no_trade` 與相關警示）
5. 【Bot】每一步先看畫面那一行狀態 JSON 與結束碼。休市或狀態為 `skipped`、`done`：視為略過，保持靜默。三步都成功時，還要依第 1.6 節查警示表與外送匣，確認沒有未處理的嚴重警示、且該送的推播狀態為 `sent`，才保持靜默。

### 1.3 台股盤後（平日 14:35 台北）

【例行工作】名稱 `daytrade-tw-postmarket`。排程 `35 14 * * 1-5`，時區 `Asia/Taipei`。timing 為 `flexible`；`earlyMinutes: 0`（不要早於 14:35，以免官方盤後資料還沒齊）；`lateMinutes: 15`。首次應跑：2026-12-08（二）14:35 台北。此步是對帳，不必等情報員當天報告；即使盤前因報告沒到而沒跑選股，盤後仍要跑。來源：`routines.md` 第 2 節。

`scheduler.py` 把 `daytrade-tw-reconcile` 定義在 14:30、`daytrade-tw-notify-post` 定義在 14:35；實際操作是同一則例行工作在 14:35 依序跑完兩步。

1. 【Bot】若此刻的台北日期早於 2026-12-08，什麼都不要做，保持靜默並結束。
2. 【程式】依序執行（不要加 `--dry-run`）：
   - `.venv/bin/python -m daytrade run-job --market TW --job reconcile`（`jobs.job_reconcile` 依當天 `pool_daily` 分成幾條路，見下方）
   - `.venv/bin/python -m daytrade run-job --market TW --job notify_post`（`jobs.job_notify_post`：只送出外送匣裡仍為 `pending`、且屬於當日 `post_market` 或相關警示的訊息）
3. 【Bot】每一步先看畫面那一行狀態 JSON 與結束碼。休市或狀態為 `skipped`、`done`：視為略過，保持靜默。狀態為 `succeeded` 時，仍須依第 1.6 節查外送匣與警示表，不能把「工作成功」當成「推播有送出」。

`job_reconcile` 的實際支路如下：

- 資金池尚未起算：回 `skipped`。
- 當天沒有 `pool_daily`、且不是交易日：回 `skipped`。
- **當天沒有 `pool_daily`、但是交易日**（`jobs.py` L387–396）：不抓官方日線與分 K，不把盤後訊息放入外送匣，也不跑 `_gate_alerts`。直接把當日記成 `no_trade`，原因固定寫 `LOCK_FAILED`，做結算與統計後回 `succeeded`。這正是盤前因報告沒到、沒跑 `prepare`／`lock` 之後會走到的路。帳上原因會變成 `LOCK_FAILED`，並不是「報告沒到」；當天完全沒有 Telegram 推播（lock 沒跑就不會產生空手訊息，對帳也不放 `post_market`）。接著 `notify_post` 若外送匣沒有待送列，`_dispatch_day` 拿到空清單，`all([])` 為真，也回 `succeeded`（`jobs.py` L315），但其實什麼都沒送出。
- 當天已是 `no_trade`（例如 lock 已因選不到標的、前一日未結算等而空手）（`jobs.py` L397–402）：只做結算、統計與 `_gate_alerts`，同樣不放盤後訊息。若 lock 當時已把空手訊息放入外送匣，那則是由 `notify_pre` 送出，不是 `notify_post`。
- 已鎖定、待結算：抓官方日線與分 K、對帳、結算、統計；可結算時才把 `post_market` 放入外送匣。若當日狀態為 `pending_review`，不產生盤後報表，直到人工覆核完成。

`_gate_alerts`（對應 `spec.md` 第 9.4 節的 `daytrade-gate-check`）只在「當天已是 `no_trade`」或「已鎖定並完成對帳」時執行，不是獨立的例行工作，也不會停止後續排程。它不會在「交易日卻沒有 `pool_daily`」那條路執行。

### 1.4 美股（紐約 09:20：先補前一交易日盤後，再做當天盤前）

【例行工作】名稱 `daytrade-us-premarket`。排程 `CRON_TZ=America/New_York 20 9 * * 1-5`，時區必須是 `America/New_York`，不可改寫成台北固定鐘點，否則夏令時間會錯開一小時。冬令美東 09:20＝台北 22:20；夏令美東 09:20＝台北 21:20。timing 為 `flexible`；`earlyMinutes: 5`（最早美東 09:15）；`lateMinutes: 0`（最晚美東 09:20 開始，好在 09:20 鎖定、09:30 開盤前推播）。首次應跑：2026-12-08（二）美東 09:20。來源：`routines.md` 第 3 節。

這一則已把原「美股盤後」併進來：平日若碰到美股休市，仍要先補前一交易日對帳；當天不是交易日就不要跑盤前選股。週五的盤後會等到下一個平日的這則例行工作才跑（通常是週一美東 09:20）。

`scheduler.py` 仍分別定義美股 `prepare` 08:45、`lock` 09:20、`notify_pre` 09:21，以及 `reconcile` 16:20、`notify_post` 16:25（均為美東時間）。這些是規格定義，不是實際觸發時點。實際操作沒有另開一則美股盤後例行工作。

1. 【Bot】若此刻的台北日期早於 2026-12-08，什麼都不要做，保持靜默並結束。
2. 【Bot】先算出美股當地的今天與前一交易日（前一交易日不是日曆上的昨天，要跳過週末與美股休市日）。可用 `daytrade.calendar` 的 `market_today`、`prev_trading_day`、`is_trading_day`。
3. 【程式】不論今天是不是交易日，只要前一交易日還沒對帳，就先依序執行（把 `PREV` 換成算出的前一交易日，不要加 `--dry-run`）：
   - `.venv/bin/python -m daytrade run-job --market US --job reconcile --date PREV`
   - `.venv/bin/python -m daytrade run-job --market US --job notify_post --date PREV`
   若這兩步已是 `skipped` 或 `done`，視為已經對過，繼續往下。前一交易日若是「報告沒到、沒跑過 prepare／lock」的交易日，這裡同樣走出第 1.3 節「交易日沒有 `pool_daily`」的支路：帳上記 `LOCK_FAILED`、回 `succeeded`，但沒有盤後推播。
4. 【Bot】若今天不是美股交易日：不要跑盤前選股，對帳段結束後保持靜默（除非對帳段有需要使用者決定的事）。
5. 【Bot】若今天是美股交易日：先確認美股情報員「今天這個美股交易日」的報告已到。判斷順序：先看檔案 `data/intel/US-YYYY-MM-DD.txt`（日期為美股當地今天）是否存在且內容是當天報告；沒有檔案再嘗試讀對話。不要拿舊日期的報告湊。
6. 【Bot】若當天報告確認不到：今天空手，不要跑下面的選股、鎖定與盤前推播（前一交易日對帳該做的仍要做完）。在本機紀錄註明原因。若是因為排程讀不到對話、也還沒有約定檔案，第一次發生時把這個限制交給經理 Bot，之後同樣情況保持靜默。
7. 【程式】若確認報告已到，再依序執行當天盤前（不要加 `--date`，也不要加 `--dry-run`）：
   - `.venv/bin/python -m daytrade run-job --market US --job prepare`（非交易日、資金池尚未起算，或美股半日市且參數不交易半日市：只回 `skipped`，**不寫** `pool_daily`，也不放空手訊息，見 `jobs.job_prepare` L128–129）
   - `.venv/bin/python -m daytrade run-job --market US --job lock`（在 09:20 鎖定時點做最後一次篩選與掛單；半日市且不交易則記 `no_trade`、原因 `HALF_DAY`，並把空手訊息放入外送匣，見 L232–233；前一交易日未結算則 `PREV_UNSETTLED` 空手）
   - `.venv/bin/python -m daytrade run-job --market US --job notify_pre`
8. 【Bot】狀態與推播、警示的確認方式同第 1.6 節。休市，或確認沒有未處理的嚴重警示、該送的推播為 `sent`：保持靜默。

**美股半日市（且策略參數 `trade_half_days` 為否）時，prepare 回 `skipped` 之後仍要繼續跑 lock 與 notify_pre。** 畫面上一行 JSON 分不出 `skipped` 的原因，但走到第 7 步時，當天已經確認是美股交易日，此時的 `skipped` 不是休市。HALF_DAY 空手訊息只在 `job_lock` 才會寫入外送匣；若 Bot 在 prepare 的 `skipped` 就停下來，就不會送出「今日半日市，空手」，與 `spec.md` 第 9.1 節不符。若其實是資金池尚未起算，繼續跑 lock 也會再回 `skipped`，沒有副作用。

### 1.5 週報（週六 10:00 台北）

【例行工作】名稱 `daytrade-weekly-report`。排程 `0 10 * * 6`，時區 `Asia/Taipei`。timing 為 `flexible`（可用預設前後 15 分鐘）。首次應跑：2026-12-12（六）10:00 台北。週六跑是使用者指定的週報時間，請維持週六。來源：`routines.md` 第 4 節；鐘點與 `scheduler.py` 的 `daytrade-weekly-report` 一致。

1. 【Bot】若此刻的台北日期早於 2026-12-08，什麼都不要做，保持靜默並結束。
2. 【程式】執行（不要加 `--dry-run`）：
   - `.venv/bin/python -m daytrade run-job --market ALL --job weekly`（`jobs.job_weekly`：以當週一至週六為區間，彙總兩市場已結算或空手的交易日，把週報放入外送匣並立刻嘗試送出。`--date` 未指定時，`cli.cmd_run_job` 用台北「今天」，週六 10:00 執行時即為該週六。）
3. 【Bot】畫面在非 `--dry-run` 時只會出現一行狀態 JSON，沒有週報內容，也看不到推播是否成功。關鍵摘要與「有沒有可報的交易日」，要依第 1.6 節查 `strategy_stats_daily`、當週 `pool_daily` 與外送匣，不可依畫面判斷。
4. 【Bot】工作狀態為 `succeeded`、且外送匣該則週報為 `sent` 時，用 WakeParent 把本週關鍵摘要帶到本 Bot 與使用者的 Grok Bot 聊天室，摘要至少包含：兩個市場各自已跑的累計交易日數、本週淨損益與目前淨值、空手天數，以及是否來到影子試跑滿 5 個交易日、或第 20 個交易日的資料品質檢視節點。Telegram 週報由程式自己推播到「無情交易」主題，不必在聊天室再轉貼全文。
5. 【Bot】現行 `job_weekly` 在非 `--dry-run` 時一律回 `succeeded`（即使當週沒有已結算的交易日，仍會組一封週報並嘗試送出）；推播失敗或被阻斷也不會改回 `failed`（`jobs.py` L716）。只有加 `--dry-run` 時才會回 `skipped`。因此「狀態為 `skipped`」在正式執行時不會出現。若兩市場當週的 `pool_daily` 都沒有已結算或空手的交易日，視為無內容可報，不要把摘要傳給任何人。

**與 `routines.md` 的矛盾（以程式為準）：** `routines.md` L173 要 Bot 看「程式列出的週報內容」，並在「狀態為 `skipped` 且確實沒有可報的交易日」時保持靜默；L177 要 Bot 依輸出判斷「週報推播被阻斷」。這三點在正式執行時都做不到：畫面沒有週報內容、工作幾乎不會回 `skipped`、推播失敗也不會反映在結束狀態或畫面。Bot 應改查第 1.6 節列出的資料表。推播沒送出時，重跑 `weekly` 補不了，見第 3.3 節。

### 1.6 畫面輸出看得到什麼、實際該查哪裡

非 `--dry-run` 時，`cli.cmd_run_job` 只印一行 JSON：`market`、`trade_date`、`job`、`status`（`cli.py` L92）。不會列出週報內容、警示或推播結果。預覽只在 `--dry-run` 時印出（`jobs.py` L310–311、L714；`outbox.py` L49–50）。推播失敗或被阻斷時，警示以 `push=False` 寫入警示表，不會再推到 Telegram（`outbox.py` L70、L80）。

CLI 目前沒有列出警示的指令（只有 `resolve-alert`）。Bot 應查資料庫（預設 `data/daytrade.sqlite3`）或本機紀錄 `logs/daytrade.log`（路徑可用環境變數 `DAYTRADE_LOG_DIR` 更改）：

- **有沒有嚴重警示：** 查 `alert` 表，條件為該市場與交易日、`resolved_at IS NULL`，看 `severity` 是否為 `critical`（必要時一併看 `warning`）。也可讀 `logs/daytrade.log` 裡 `event` 為 `alert` 的列。`routines.md` 與舊版操作規格都要求「沒有嚴重警示」，但沒說從哪裡看；以本節為準。 若出現 `DATA_STALE_SNAPSHOT`，代表當日選股已改用過期快照，訊息與 `context_json` 會列出各資料集的快照時間；外送匣對應列的 `dedupe_key` 以 `alert:` 開頭。這仍是未處理的嚴重警示，處理方式見第 3.5 節。
- **推播有沒有送出：** 查 `notification_outbox` 的 `status`、`last_error`、`payload_json`。`sent` 才是已送出；`pending` 或 `failed` 都不是。工作狀態為 `succeeded` 不能代替這一查。
- **週報摘要與是否有可報內容：** 從 `strategy_stats_daily` 取累計交易日數（`days_elapsed`）、空手天數（`no_trade_days`）、`gate_status` 與 `gate_detail_json`；從當週一至週六的 `pool_daily` 加總 `net_pnl_x100`、取最近一筆有值的 `equity_close_x100`。週報全文在外送匣鍵 `ALL:{週一}～{週六}:weekly` 的 `payload_json`。工作狀態看 `job_run`。

---

## 2. 分工

- **程式的任何改動**都歸 Engineering Lead，包括選股、鎖定、對帳、推播、CLI 與文件中涉及程式行為的修正。「當沖每天賺一萬」依職責不改選股程式（`suggestions.md`）。
- **選股條件、進出場價位和參數**依 `plan.md` 第 5.3 節第 3 點：規則參數只能由**對應的市場情報員**提出，使用者核准後，由 Engineering Lead 寫入新的 `strategy_config` 版本，不可在程式內直接改常數。指定來源 `routines.md`、`suggestions.md` 都沒有把「提出參數」交給「當沖每天賺一萬」。該 Bot 若看到需要改規則的情況，應列成建議交給經理 Bot，由經理派給 Engineering Lead（例如 `routines.md` 寫美股若常常來不及在開盤前推播，也是「列成建議交給經理，不要自己改程式」）。
- 本次已核准的停利 +2%：程式預設值改為 1.02 之後，既有資料庫不會自動跟上。核准並完成審查後，由 Engineering Lead 對紙上模擬資料庫執行 `daytrade bump-target --multiplier 1.02` 先預覽，確認下一個交易日與沿用的其他參數無誤，再加 `--apply`。指令會為台股、美股各開一筆新版本，自該市場下一個交易日起生效；再執行一次不會重複寫入。
- 改完照規則交 Code Reviewer 獨立審查；審查通過後的部署或推送到遠端，另依當次授權執行。
- 例行工作的觸發、確認情報員報告、依狀態決定靜默或回報，由「當沖每天賺一萬」負責。
- 需要使用者決定的事，一律經由經理 Bot Tony Stark 轉達，不要由專職 Bot 直接問使用者。

---

## 3. 例外處理，以及什麼情況才找使用者

需要找使用者時，一律經由經理 Bot Tony Stark（`routines.md`「失敗與回報」）。不要因為一般失敗就叫醒經理。也不要自己改程式、自己下單或填覆核價。

### 3.1 正常與休市：保持靜默

下列情況不要呼叫 WakeParent，也不要傳訊給任何人（`routines.md`「失敗與回報」與各則 prompt）：

- 各步成功、依第 1.6 節確認沒有未處理的嚴重警示，且該送的推播狀態為 `sent`。
- 休市，或程式狀態為 `skipped`、`done`。
- 因當天情報員報告沒到而空手（第一次因「排程讀不到對話、也還沒有約定檔案」除外，見 3.5）。這種日子盤後對帳仍會回 `succeeded`，但不會有推播，見第 1.3 節。

程式側：`job_prepare`／`job_lock` 在資金池尚未起算或當日不是交易日時回 `skipped`；`job_reconcile` 在資金池尚未起算，或非交易日且當天沒有 `pool_daily` 時回 `skipped`。這些都不是失敗。

### 3.2 失敗時：先自己查原因；補送推播不要只重跑 job

【Bot】失敗、嚴重資料缺失、推播被阻斷，或出現需要人工覆核的情況：先自己查原因，必要時在同一輪隔幾分鐘再處理一次。不要自己改選股程式。來源：`routines.md`「失敗與回報」。該處把「跌停鎖死或暫停交易」一併寫成需要人工覆核，與程式不符，以第 3.4 節為準。

【程式】本身不會依 `scheduler.py` 的 `RETRY_UNTIL` 自動重試整份工作（該表未被引用）。實際的程式行為是：

- 台股 `prepare` 抓必要資料時，會在工作內部對每個必要資料集做最多 3 次嘗試（含首次），失敗後等待 5 秒、15 秒再試，且全部受 600 秒（或到台北 08:50）的時間預算限制。這不是重跑整份 job。仍失敗時的快照備援與警示見第 1.2 節。租約 900 秒不會在預算內到期，所以不要為了「看起來卡住」而在 15 分鐘內手動重跑同一個 prepare；若回 `busy` 就是第一次還在跑。
- `jobs.run_job` 捕捉例外、寫入 `failed` 與遮蔽後的錯誤、回傳 `failed`，不會讓呼叫端崩潰。若失敗的是 `lock`，另外發出 `LOCK_FAILED` 嚴重警示。
- 同一工作已成功或已略過再次執行時，因冪等鍵回 `done`，不會重做（`store.acquire_job`：狀態為 `succeeded` 或 `skipped` 且未加 `force`）。租約還在則回 `busy`。先前狀態為 `failed` 時可以重新取得租約。
- Telegram 送出時，`telegram.TelegramNotifier._post_with_retry` 會對單則訊息做有限次數的指數退避重試；若屬永久錯誤（例如 HTTP 400／403）則不再重試。
- **重跑 `notify_pre`、`notify_post` 或 `weekly`，不等於把失敗的推播補送出去。** 補送方式見第 3.3 節。

### 3.3 推播被阻斷或送出失敗

`outbox.dispatch`（由 `job_notify_pre`、`job_notify_post`、`job_weekly` 呼叫）的實際處理：

- 未設定專屬主題 ID（`NOTIFY_THREAD_MISSING`）或未設定 Token／群組（`NOTIFY_CONFIG_MISSING`）：拒絕送出，外送匣列仍保持 `pending`，寫入嚴重警示與本機 `notify_blocked` 紀錄（`push=False`）。不會改發到群組主頻道。文案見 `telegram._blocked_text`。
- 其他送出失敗（`NOTIFY_FAILED`）：外送匣列改為 `failed`，寫入 `NOTIFY_FAILED` 警示（嚴重程度為 warning，同樣 `push=False`）。
- `jobs._dispatch_day`（盤前／盤後推播）在任何一則不是 `ok` 時，整份工作回 `failed`。若外送匣根本沒有待送列，則回 `succeeded`（空清單被視為全部成功）。
- `jobs.job_weekly` 即使推播失敗或被阻斷，現行實作仍回 `succeeded`。

**重試會假成功，不要只重跑 job：**

- `NOTIFY_FAILED` 已把該列改成 `failed`。重跑 `notify_pre` 或 `notify_post` 會因為上次工作是 `failed` 而重新取得租約，但 `dispatch` 只挑 `status='pending'` 的列（`outbox.py` L34），結果沒有補送，卻回 `succeeded`（`jobs.py` L315）。
- 週報推播失敗時，工作仍記成 `succeeded`，重跑 `weekly` 會直接視為 `done`（`store.py` L184），不會重送。
- 因此：外送匣為 `failed` 的列，補送要用 `.venv/bin/python -m daytrade notify --retry-failed`（`outbox.retry_failed` 先把 `failed` 改回 `pending` 再送）。外送匣因設定缺失而仍為 `pending` 的列，盤前／盤後重跑對應的 `notify_*` 會再嘗試；但週報工作已是 `succeeded`，要改跑 `.venv/bin/python -m daytrade notify`（不必 `--retry-failed`）才能補送。不要把 job 的 `succeeded` 或 `done` 當成訊息已經送出。

### 3.4 人工覆核：不要自己填價；「暫停新掛單」實際只影響下一個交易日

程式只在對帳結果為 `PENDING_REVIEW` 時進入待覆核，不會自動填出場價：

- 觸發條件（`reconciler.reconcile`）：官方標記暫停交易（`official.halted`）；沒有官方收盤價且無法依規則備援；或日線對帳缺少開高低資料。此時寫入 `HALT_ANOMALY` 或 `DATA_MISSING`，當日 `pool_daily` 狀態為 `pending_review`（`ledger.settle_day`）。
- 待覆核期間不產生盤後報表（`jobs.job_reconcile`）。已經由人工覆核寫入的結果（`reviewed_by`）不會被後續自動對帳覆寫。
- 解除方式是 CLI `review`（`jobs.review_pending`）：必須由人提供出場價（`--sell-price`），並寫入 `audit_log`。

【Bot】若出現需要人工覆核的訂單，不要自己填價或改程式，把待覆核的訂單與原因交給經理 Bot 問使用者。

**警示文案與帳本邏輯的矛盾（以程式邏輯為準）：** `jobs.py` L527–529 的 `HALT_ANOMALY` 文案寫「覆核前該市場暫停新掛單」。實際不是整個市場一直暫停到覆核完成：

- `ledger.py` L12 把 `no_trade` 算成已結算（`SETTLED_STATES` 為 `settled` 與 `no_trade`）。
- `ledger.equity_open_for`／`prev_day_row`（L15–30）只看「日期早於當天的最近一筆 `pool_daily`」，不會回頭檢查更早、仍為 `pending_review` 的日子。
- 因此：待覆核日的**下一個交易日**，`prev_ok` 為假，`job_lock` 會發 `PREV_UNSETTLED`、當日記成 `no_trade` 並空手（L233–238）。這個空手日結算成 `no_trade` 之後，**再下一個交易日**的 `prev_ok` 就是真，即使覆核還沒做完，也會照常鎖定掛單。

補充：台股收盤鎖跌停時，程式只在已用收盤價平倉的結果上加註 `LIMIT_DOWN_LOCK` 旗標（`reconciler.reconcile`），並在盤後或週報列出；**不會**改成 `PENDING_REVIEW`。這與 `routines.md` 把「跌停鎖死或暫停交易」一併寫成需要人工覆核的說法有出入，以程式為準。跌停鎖死仍應在盤後或週報裡讓使用者看到，但不需要 Bot 自行填價。

### 3.5 什麼情況才經由 Tony Stark 找使用者

只有需要使用者決定、或草稿明文要求轉達的事，才用 WakeParent 帶到「當沖每天賺一萬」與使用者的聊天室，再交給經理 Bot Tony Stark：

- 待覆核訂單與原因（見 3.4）。
- 台股盤前出現 `DATA_STALE_SNAPSHOT`：當日已用前一交易日（日線則為已含前一交易日收盤）的快照繼續選股，資料可能過期，把警示全文（含快照時間）交給經理 Bot 告知使用者。出現 `DATA_MISSING_DAILY` 且訊息列出處置股、注意股或除權息：這三項不沿用快照，當日空手、不會有任何掛單，同樣把警示全文（含原因）交給經理 Bot。訊息寫「已到 08:50 截止時間」代表 prepare 太晚才開始，需查排程為何延遲。
- 因排程讀不到情報員對話、也還沒有約定檔案，而第一次判定報告沒到、當日空手：把這個限制交給經理 Bot；之後同樣情況保持靜默。
- 週報已送出時的關鍵摘要（這是例行回報，不是異常；摘要來源見第 1.6 節）。若已到影子試跑滿 5 個交易日、或第 20 個交易日的資料品質檢視節點，而需要使用者決定下一步，也一併帶去。
- 推播因設定缺失而被阻斷，且依第 3.3 節補送後仍無法送出、需要使用者補設定時。

一般失敗先自查；推播沒送出時用第 3.3 節的指令補送，不要只重跑 job，也不要因為一般失敗就叫醒經理。無異常、略過或無內容可報時，不要傳給任何人。

---

## 4. 現況註明

- **情報員報告目前只當「今天跑不跑」的開關。** 例行工作在盤前先確認當天報告已到；確認不到就空手，不跑 `prepare`／`lock`／`notify_pre`。程式本身不讀報告內容：`src/daytrade` 裡沒有讀取 `data/intel/` 或解析報告的程式。台股選股仍只吃證交所／櫃買等官方資料；美股選股仍只吃種子清單、行情與既有的催化劑判斷。來源：`suggestions.md`「目前現況」，並以原始碼核對。盤後對帳仍會跑，行為見第 1.3 節。
- **把報告餵進選股的建議尚未採用。** 建議全文見 `/workspace/agent-updates/fleet-checkup-1207/daytrade/suggestions.md`。該份文件寫明這只是建議、不是要現在改程式；若要做，應由經理派給 Engineering Lead。建議的穩妥接法是「官方硬條件仍是唯一放行門檻，報告只當加分或註記」，不要把情報員的波段標的直接當成當沖必選名單。
- **約定檔案是為了讓「報告已到」判斷穩得住。** 建議台股存到 `data/intel/TW-YYYY-MM-DD.txt`、美股存到 `data/intel/US-YYYY-MM-DD.txt`（日期用該市場當地交易日）。這一步是改例行工作與存檔約定，還不是改選股邏輯。`data/` 已在 `.gitignore`，不會把當日情報推進版控。
- **`scheduler.py` 與 `spec.md` 第 9 章是程式規格定義**，實際觸發時點與合併方式以第 1 章的例行工作為準，差異見該章各節說明。
