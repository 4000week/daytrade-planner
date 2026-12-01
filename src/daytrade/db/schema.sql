-- daytrade Phase 1 schema (spec.md 11.2 / 11.3). SQLite + Cloudflare D1 compatible:
-- no STRICT tables, no RETURNING, no extensions beyond JSON1.

CREATE TABLE IF NOT EXISTS strategy_config (
  config_version   INTEGER PRIMARY KEY,
  market           TEXT NOT NULL CHECK (market IN ('TW','US')),
  params_json      TEXT NOT NULL,
  effective_from   TEXT NOT NULL,
  effective_to     TEXT,
  approved_by      TEXT NOT NULL,
  change_reason    TEXT,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pool (
  pool_id               TEXT PRIMARY KEY,
  market                TEXT NOT NULL CHECK (market IN ('TW','US')),
  currency              TEXT NOT NULL CHECK (currency IN ('TWD','USD')),
  initial_capital_x100  INTEGER NOT NULL,
  start_trade_date      TEXT NOT NULL,
  status                TEXT NOT NULL DEFAULT 'active'
                        CHECK (status IN ('shadow','active','paused','closed')),
  owner_id              TEXT NOT NULL DEFAULT 'owner',
  display_name          TEXT,
  note                  TEXT,
  created_at            TEXT NOT NULL,
  updated_at            TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pool_daily (
  pool_id                  TEXT NOT NULL REFERENCES pool(pool_id),
  trade_date               TEXT NOT NULL,
  config_version           INTEGER NOT NULL REFERENCES strategy_config(config_version),
  day_index                INTEGER NOT NULL,
  status                   TEXT NOT NULL
                           CHECK (status IN ('planned','locked','settled','no_trade','pending_review')),
  no_trade_reason          TEXT,
  equity_open_x100         INTEGER NOT NULL,
  picks_count              INTEGER NOT NULL DEFAULT 0,
  filled_count             INTEGER NOT NULL DEFAULT 0,
  idle_cash_x100           INTEGER NOT NULL DEFAULT 0,
  allocation_ratio         TEXT,
  reserved_cash_x100       INTEGER NOT NULL DEFAULT 0,
  gross_pnl_x100           INTEGER,
  cost_conservative_x100   INTEGER,
  cost_rule_x100           INTEGER,
  net_pnl_x100             INTEGER,
  net_pnl_rule_x100        INTEGER,
  equity_close_x100        INTEGER,
  equity_close_rule_x100   INTEGER,
  daily_return_pct         TEXT,
  peak_equity_x100         INTEGER,
  drawdown_pct             TEXT,
  revision                 INTEGER NOT NULL DEFAULT 1,
  settled_at               TEXT,
  note                     TEXT,
  created_at               TEXT NOT NULL,
  updated_at               TEXT NOT NULL,
  PRIMARY KEY (pool_id, trade_date)
);

CREATE TABLE IF NOT EXISTS candidate (
  market           TEXT NOT NULL,
  trade_date       TEXT NOT NULL,
  symbol           TEXT NOT NULL,
  name             TEXT,
  config_version   INTEGER NOT NULL,
  passed_hard      INTEGER NOT NULL CHECK (passed_hard IN (0,1)),
  reject_reasons   TEXT,
  features_json    TEXT NOT NULL,
  score            TEXT,
  rank             INTEGER,
  group_key        TEXT,
  selected         INTEGER NOT NULL DEFAULT 0 CHECK (selected IN (0,1)),
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL,
  PRIMARY KEY (market, trade_date, symbol)
);

CREATE TABLE IF NOT EXISTS daily_order (
  order_id               TEXT PRIMARY KEY,
  pool_id                TEXT NOT NULL REFERENCES pool(pool_id),
  market                 TEXT NOT NULL,
  trade_date             TEXT NOT NULL,
  symbol                 TEXT NOT NULL,
  name                   TEXT,
  config_version         INTEGER NOT NULL,
  pick_rank              INTEGER NOT NULL,
  ref_price              TEXT NOT NULL,
  prev_close             TEXT NOT NULL,
  limit_up_price         TEXT,
  limit_down_price       TEXT,
  buy_limit_price        TEXT NOT NULL,
  target_sell_price      TEXT NOT NULL,
  target_capped          INTEGER NOT NULL DEFAULT 0,
  quantity_shares        INTEGER NOT NULL,
  quantity_lots          INTEGER,
  budget_x100            INTEGER NOT NULL,
  position_ratio         TEXT NOT NULL,
  est_cost_x100          INTEGER NOT NULL,
  order_status           TEXT NOT NULL
                         CHECK (order_status IN ('locked','skipped_zero_qty','cancelled_holiday')),
  pick_reason            TEXT,
  locked_at              TEXT NOT NULL,
  note                   TEXT,
  tags                   TEXT,
  created_at             TEXT NOT NULL,
  updated_at             TEXT NOT NULL,
  UNIQUE (market, trade_date, symbol)
);

CREATE TABLE IF NOT EXISTS raw_bar_snapshot (
  snapshot_id      TEXT PRIMARY KEY,
  market           TEXT NOT NULL,
  trade_date       TEXT NOT NULL,
  symbol           TEXT NOT NULL,
  provider         TEXT NOT NULL,
  interval         TEXT NOT NULL CHECK (interval IN ('1m','5m','1d')),
  bar_count        INTEGER NOT NULL,
  content_hash     TEXT NOT NULL,
  payload          TEXT NOT NULL,
  fetched_at       TEXT NOT NULL,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_raw_lookup ON raw_bar_snapshot (market, trade_date, symbol, interval);

CREATE TABLE IF NOT EXISTS sim_fill (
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
  flags                  TEXT,
  cf_open_to_close_pct   TEXT,
  cf_open_hit_target     INTEGER,
  cf_gap_pct             TEXT,
  raw_snapshot_id        TEXT REFERENCES raw_bar_snapshot(snapshot_id),
  reviewed_by            TEXT,
  review_note            TEXT,
  created_at             TEXT NOT NULL,
  updated_at             TEXT NOT NULL,
  PRIMARY KEY (order_id, revision)
);

CREATE TABLE IF NOT EXISTS strategy_stats_daily (
  pool_id                   TEXT NOT NULL,
  trade_date                TEXT NOT NULL,
  config_version            INTEGER NOT NULL,
  days_elapsed              INTEGER NOT NULL,
  trades_filled             INTEGER NOT NULL,
  trades_take_profit        INTEGER NOT NULL,
  trades_close_out          INTEGER NOT NULL,
  orders_no_fill            INTEGER NOT NULL,
  hit_rate_pct              TEXT,
  avg_net_return_pct        TEXT,
  total_net_return_pct      TEXT,
  profit_factor             TEXT,
  max_drawdown_pct          TEXT,
  worst_day_return_pct      TEXT,
  left_tail_ratio           TEXT,
  limit_down_lock_count     INTEGER NOT NULL DEFAULT 0,
  halt_count                INTEGER NOT NULL DEFAULT 0,
  fallback_daily_count      INTEGER NOT NULL DEFAULT 0,
  fallback_5m_count         INTEGER NOT NULL DEFAULT 0,
  close_mismatch_count      INTEGER NOT NULL DEFAULT 0,
  data_gap_ratio            TEXT,
  half_position_days        INTEGER NOT NULL DEFAULT 0,
  no_trade_days             INTEGER NOT NULL DEFAULT 0,
  nofill_cf_avg_pct         TEXT,
  filled_avg_open_close_pct TEXT,
  gate_status               TEXT NOT NULL DEFAULT 'collecting'
                            CHECK (gate_status IN ('collecting','pass','adjust','fail','early_warning')),
  gate_detail_json          TEXT,
  revision                  INTEGER NOT NULL DEFAULT 1,
  created_at                TEXT NOT NULL,
  updated_at                TEXT NOT NULL,
  PRIMARY KEY (pool_id, trade_date)
);

CREATE TABLE IF NOT EXISTS job_run (
  job_key          TEXT PRIMARY KEY,
  market           TEXT NOT NULL,
  trade_date       TEXT NOT NULL,
  job_type         TEXT NOT NULL,
  status           TEXT NOT NULL CHECK (status IN ('running','succeeded','failed','skipped')),
  attempt          INTEGER NOT NULL DEFAULT 1,
  started_at       TEXT NOT NULL,
  finished_at      TEXT,
  lease_until      TEXT,
  error            TEXT,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notification_outbox (
  dedupe_key           TEXT PRIMARY KEY,
  kind                 TEXT NOT NULL,
  market               TEXT NOT NULL,
  channel              TEXT NOT NULL DEFAULT 'telegram',
  target_chat_id       TEXT,
  message_thread_id    INTEGER,
  payload_json         TEXT NOT NULL,
  silent               INTEGER NOT NULL DEFAULT 0,
  status               TEXT NOT NULL CHECK (status IN ('pending','sent','failed')),
  attempts             INTEGER NOT NULL DEFAULT 0,
  provider_message_id  TEXT,
  last_error           TEXT,
  sent_at              TEXT,
  created_at           TEXT NOT NULL,
  updated_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alert (
  alert_id         TEXT PRIMARY KEY,
  market           TEXT,
  trade_date       TEXT,
  severity         TEXT NOT NULL CHECK (severity IN ('info','warning','critical')),
  code             TEXT NOT NULL,
  message          TEXT NOT NULL,
  context_json     TEXT,
  resolved_at      TEXT,
  resolved_by      TEXT,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
  audit_id         TEXT PRIMARY KEY,
  entity           TEXT NOT NULL,
  entity_key       TEXT NOT NULL,
  action           TEXT NOT NULL,
  before_json      TEXT,
  after_json       TEXT,
  actor            TEXT NOT NULL,
  reason           TEXT,
  created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_setting (
  setting_key      TEXT PRIMARY KEY,
  setting_value    TEXT NOT NULL,
  description      TEXT,
  updated_by       TEXT NOT NULL,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trading_calendar (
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

-- Phase 1 addition: raw non-bar source responses (lists, T86, daily quotes) for
-- re-computation and audit. Same conventions as raw_bar_snapshot.
CREATE TABLE IF NOT EXISTS raw_source_snapshot (
  snapshot_id      TEXT PRIMARY KEY,
  provider         TEXT NOT NULL,
  dataset          TEXT NOT NULL,
  as_of            TEXT NOT NULL,
  content_hash     TEXT NOT NULL,
  payload          TEXT NOT NULL,
  fetched_at       TEXT NOT NULL,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_raw_source_lookup ON raw_source_snapshot (provider, dataset, as_of);

CREATE VIEW IF NOT EXISTS v_equity_curve AS
  SELECT pool_id, trade_date, day_index, equity_close_x100, equity_close_rule_x100,
         daily_return_pct, drawdown_pct, status
  FROM pool_daily WHERE status IN ('settled','no_trade');

CREATE VIEW IF NOT EXISTS v_trades AS
  SELECT o.pool_id, o.market, o.trade_date, o.symbol, o.name, o.buy_limit_price,
         o.target_sell_price, f.fill_status, f.buy_price_exec, f.sell_price_exec,
         f.buy_time, f.sell_time, f.quantity_shares, f.net_pnl_x100, f.net_return_pct,
         f.mae_pct, f.mfe_pct, f.flags
  FROM daily_order o JOIN sim_fill f ON f.order_id = o.order_id AND f.is_current = 1;
