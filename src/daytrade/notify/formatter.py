"""Message builders (Traditional Chinese, Taiwan usage) and renderers (text / Telegram HTML).

Builders take plain dicts so they stay pure and testable.
"""
from __future__ import annotations

import html
from decimal import Decimal

from daytrade.calendar import weekday_zh
from daytrade.money import D, fmt_money, fmt_pct, fmt_price
from daytrade.notify.base import NotificationMessage

MARKET_ZH = {"TW": "台股", "US": "美股", "ALL": "台美股"}
STATUS_ZH = {"TAKE_PROFIT": "停利", "CLOSE_OUT": "收盤平倉", "NO_FILL": "未成交",
             "SKIPPED_ZERO_QTY": "略過（買不起一個交易單位）", "PENDING_REVIEW": "待人工覆核"}
FLAG_ZH = {
    "FALLBACK_5M": "改用 5 分 K 對帳",
    "FALLBACK_DAILY": "只用日線保守判定",
    "AMBIGUOUS_CONSERVATIVE": "日線無法判斷先後，保守改判收盤出場",
    "LIMIT_DOWN_LOCK": "收盤鎖跌停（實盤可能無法平倉）",
    "TARGET_AT_LIMIT_UP": "目標價被漲停價截斷",
    "HALT_ANOMALY": "收盤時暫停交易",
    "CLOSE_MISMATCH": "分 K 收盤與官方收盤價不一致",
    "DATA_REVISED": "原始行情已修訂",
    "HOLIDAY_CANCELLED": "臨時休市，掛單取消",
    "DATA_MISSING": "行情資料缺漏",
}
NO_TRADE_REASON_ZH = {
    "EMPTY_DAY_INSUFFICIENT_PICKS": "候選不足 2 檔，依規則空手",
    "EMPTY_DAY_NO_CANDIDATE": "今日沒有符合條件的標的（0 檔），空手",
    "DATA_MISSING_DAILY": "盤前必要資料（日線、當沖名單或處置／注意股）缺漏，寧可不做",
    "PREV_UNSETTLED": "前一交易日尚未結算（待人工覆核），本日空手",
    "HALF_DAY": "今日半日市，依規則空手",
    "HOLIDAY": "今日休市",
    "LOCK_FAILED": "鎖定時點無法產生掛單，本日空手",
    "ALL_SKIPPED": "入選標的全數買不起一個交易單位",
}
GATE_ZH = {"collecting": "累積樣本中", "pass": "過關", "adjust": "需調整", "fail": "淘汰線觸發",
           "early_warning": "提前警示"}


def _date_label(market: str, trade_date: str) -> str:
    if market == "US":
        return f"{trade_date}（美東）"
    return f"{trade_date}（{weekday_zh(trade_date)}）"


def _hm(iso_s: str | None) -> str:
    if not iso_s:
        return "—"
    return iso_s[11:16]


def _target_pct_label(multiplier: str | Decimal) -> str:
    if multiplier is None or str(multiplier).strip() == "":
        raise ValueError("target_multiplier is required")
    pct = (Decimal(str(multiplier)) - 1) * 100
    if pct == pct.to_integral_value():
        return f"+{int(pct)}%"
    return f"+{pct.normalize()}%"


def pre_market_message(market: str, trade_date: str, config_version: int, equity_open_x100: int,
                       currency: str, orders: list[dict], reserved_x100: int, idle_x100: int,
                       allocation_ratio: str | None, notes: list[str] | None = None,
                       engine_check: bool = False, *, target_multiplier: str | Decimal) -> NotificationMessage:
    lines = [f"策略版本 v{config_version}｜期初淨值 {fmt_money(equity_open_x100, currency)}"]
    if engine_check:
        lines.append("（回放引擎檢查模式：固定流動性標的，非選股結果）")
    active = [o for o in orders if o["order_status"] == "locked"]
    if market == "US" and len(orders) == 1:
        lines.append(f"本日只有 1 檔符合條件，採半倉：投入上限 50%，保留現金 {fmt_money(reserved_x100, currency)}")
    lines.append("")
    for i, o in enumerate(orders, start=1):
        name = f" {o['name']}" if o.get("name") else ""
        lines.append(f"{i}. {o['symbol']}{name}")
        ref_label = "參考價" if market == "TW" else "盤前價"
        lines.append(f"   {ref_label} {fmt_price(o['ref_price'], market)}｜買價 {fmt_price(o['buy_limit_price'], market)}"
                     f"｜目標 {fmt_price(o['target_sell_price'], market)}")
        if o["order_status"] == "skipped_zero_qty":
            lines.append("   預算買不起一個交易單位，本檔不掛單（預算不轉給其他檔）")
        else:
            qty = f"{o['quantity_lots']} 張" if market == "TW" else f"{o['quantity_shares']} 股"
            lines.append(f"   {qty}｜預估投入 {fmt_money(o['est_cost_x100'], currency)}")
        if o.get("target_capped"):
            lines.append("   註：目標價被漲停價截斷")
        if o.get("pick_reason"):
            lines.append(f"   理由：{o['pick_reason']}")
    lines.append("")
    if market == "US" and len(orders) == 1:
        lines.append(f"閒置現金（零頭）{fmt_money(idle_x100, currency)}")
    else:
        lines.append(f"閒置現金（{len(orders)} 檔合計）{fmt_money(idle_x100 + reserved_x100, currency)}")
    for n in notes or []:
        lines.append(f"資料品質提醒：{n}")
    label = _target_pct_label(target_multiplier)
    lines.append(f"規則：開盤前掛好買單與 {label} 賣單，盤中不盯盤，未達標以收盤價平倉。")
    if not active:
        lines.append("本日所有標的都買不起一個交易單位，實際不掛單。")
    return NotificationMessage(
        dedupe_key=f"{market}:{trade_date}:pre_market", kind="pre_market", market=market,
        title=f"【{MARKET_ZH[market]}｜盤前掛單】{_date_label(market, trade_date)}",
        body_blocks=[{"type": "lines", "lines": lines}])


def no_trade_message(market: str, trade_date: str, reason: str, detail: str | None = None,
                     config_version: int | None = None, equity_open_x100: int | None = None,
                     currency: str | None = None) -> NotificationMessage:
    lines = []
    if config_version is not None and equity_open_x100 is not None and currency:
        lines.append(f"策略版本 v{config_version}｜期初淨值 {fmt_money(equity_open_x100, currency)}")
    lines.append(f"本日空手：{NO_TRADE_REASON_ZH.get(reason, reason)}")
    if detail:
        lines.append(detail)
    return NotificationMessage(
        dedupe_key=f"{market}:{trade_date}:no_trade", kind="no_trade", market=market,
        title=f"【{MARKET_ZH[market]}｜今日空手】{_date_label(market, trade_date)}",
        body_blocks=[{"type": "lines", "lines": lines}])


def _gate_lines(market: str, stats_row: dict, gate_status: str, gate_detail: dict) -> list[str]:
    out = ["", f"驗證門檻進度（{GATE_ZH.get(gate_status, gate_status)}）"]
    p = gate_detail.get("pass_lines", {})
    labels = {"P1": "總淨報酬 > 0", "P2": "每筆平均淨報酬 ≥ 0.15%", "P3": "獲利因子 ≥ 1.3",
              "P4": "最大資金回落 < 10%", "P5": "單日虧損未超過 −4%", "P6": "左尾比 ≤ 4 倍（僅供參考）"}
    for k in ("P1", "P2", "P3", "P4", "P5", "P6"):
        it = p.get(k, {})
        v = it.get("value")
        if k in ("P1", "P2", "P5"):
            vs = fmt_pct(v) if v is not None else "—"
        elif k == "P4":
            vs = fmt_pct(v, signed=False) if v is not None else "—"
        else:
            vs = "—" if v is None else f"{D(v):.2f}"
        mark = "ℹ️" if k == "P6" else ("✅" if it.get("ok") else "⚠️")
        out.append(f"{mark} {k} {labels[k]}：{vs}")
    nxt = gate_detail.get("next_checkpoint")
    day = gate_detail.get("day_index")
    if nxt and day is not None:
        out.append(f"下一個檢查節點：第 {nxt} 個交易日（還有 {nxt - day} 個交易日）")
    for w in gate_detail.get("early_warnings") or []:
        out.append(f"⚠️ 提前警示：{w['message']}")
    return out


TW_VOLUME_CHECK_FROM = "2026-12-04"   # spec 7.4.3: TW 1m completeness judged by official volume


def post_market_message(market: str, trade_date: str, currency: str, day: dict, fills: list[dict],
                        stats_row: dict, gate_status: str, gate_detail: dict, initial_x100: int,
                        start_date: str, engine_check: bool = False) -> NotificationMessage:
    eo, ec = day["equity_open_x100"], day["equity_close_x100"]
    ret = D(day["daily_return_pct"]) if day.get("daily_return_pct") is not None else Decimal(0)
    lines = [f"期初 {fmt_money(eo, currency)} → 期末 {fmt_money(ec, currency)}（{fmt_pct(ret)}）",
             f"當日淨損益 {fmt_money(day.get('net_pnl_x100') or 0, currency, signed=True)}（保守成本主帳）"]
    if engine_check:
        lines.append("（回放引擎檢查模式）")
    lines.append("")
    anomalies = []
    for i, f in enumerate(fills, start=1):
        st = f["fill_status"]
        label = STATUS_ZH.get(st, st)
        if market == "US" and st == "CLOSE_OUT":
            label = "收盤平倉（MOC）"
        sym = f"{f['symbol']}{(' ' + f['name']) if f.get('name') else ''}"
        flags = f.get("flags") or []
        if st in ("TAKE_PROFIT", "CLOSE_OUT"):
            mark = "✅" if st == "TAKE_PROFIT" else "⚠️"
            tz = "台北" if market == "TW" else "美東"
            lines.append(f"{i}. {sym} {label} {mark} 買 {fmt_price(f['buy_price_exec'], market)}（{_hm(f.get('buy_time'))}）"
                         f" 賣 {fmt_price(f['sell_price_exec'], market)}（{_hm(f.get('sell_time'))}，{tz}）")
            qty = f"{f['quantity_shares'] // 1000} 張" if market == "TW" else f"{f['quantity_shares']} 股"
            lines.append(f"   {qty}｜毛損益 {fmt_money(f['gross_pnl_x100'], currency, signed=True)}"
                         f"｜成本 {fmt_money(f['cost_conservative_x100'], currency)}"
                         f"｜淨損益 {fmt_money(f['net_pnl_x100'], currency, signed=True)}"
                         f"（{fmt_pct(f['net_return_pct'])}）")
        elif st == "NO_FILL":
            gap = f.get("cf_gap_pct")
            extra = f"（開盤跳空 {fmt_pct(gap, 1)}）" if gap is not None else ""
            lines.append(f"{i}. {sym} {label}{extra}")
        else:
            lines.append(f"{i}. {sym} {label}")
        if flags:
            lines.append("   旗標：" + "、".join(FLAG_ZH.get(x, x) for x in flags))
            anomalies += [x for x in flags if x in ("LIMIT_DOWN_LOCK", "HALT_ANOMALY", "FALLBACK_DAILY",
                                                    "CLOSE_MISMATCH", "FALLBACK_5M")]
    lines.append("")
    tr = stats_row.get("total_net_return_pct")
    lines.append(f"累計｜起始本金 {fmt_money(initial_x100, currency)}（起算日 {start_date}）")
    lines.append(f"目前期末淨值 {fmt_money(ec, currency)}｜累計淨報酬 {fmt_pct(tr) if tr is not None else '—'}")
    hr = stats_row.get("hit_rate_pct")
    lines.append(f"第 {day['day_index']} 個交易日｜成交 {stats_row.get('trades_filled', 0)} 筆"
                 f"｜達標率 {fmt_pct(hr, 1, signed=False) if hr is not None else '—'}")
    pf = stats_row.get("profit_factor")
    mdd = stats_row.get("max_drawdown_pct")
    worst = stats_row.get("worst_day_return_pct")
    lines.append(f"獲利因子 {('—' if pf is None else f'{D(pf):.2f}')}｜最大資金回落 {fmt_pct(mdd, signed=False) if mdd is not None else '—'}"
                 f"｜單日最大虧損 {fmt_pct(worst) if worst is not None else '—'}")
    if day.get("equity_close_rule_x100") is not None:
        lines.append(f"附註：細算成本下的對照淨值 {fmt_money(day['equity_close_rule_x100'], currency)}（僅供對照，不用於判定）")
    lines += _gate_lines(market, stats_row, gate_status, gate_detail)
    if market == "TW" and trade_date >= TW_VOLUME_CHECK_FROM:
        lines.append("資料判定：1 分 K 完整度依證交所官方成交量對帳（2026-12-04 起）")
    if anomalies:
        lines.append("")
        lines.append("異常提醒：" + "、".join(sorted({FLAG_ZH[a] for a in anomalies})))
    return NotificationMessage(
        dedupe_key=f"{market}:{trade_date}:post_market", kind="post_market", market=market,
        title=f"【{MARKET_ZH[market]}｜盤後結算】{_date_label(market, trade_date)}",
        body_blocks=[{"type": "lines", "lines": lines}])


def weekly_message(week_label: str, sections: list[dict]) -> NotificationMessage:
    lines = []
    for s in sections:
        cur = s["currency"]
        lines.append(f"■ {MARKET_ZH[s['market']]}")
        lines.append(f"本週淨損益 {fmt_money(s['week_net_x100'], cur, signed=True)}｜目前淨值 {fmt_money(s['equity_x100'], cur)}"
                     f"｜累計淨報酬 {fmt_pct(s['total_return']) if s.get('total_return') is not None else '—'}")
        lines.append(f"已跑 {s['days']} 個交易日｜成交 {s['filled']} 筆｜空手 {s['no_trade_days']} 天")
        if s.get("curve"):
            lines.append("淨值曲線：" + " → ".join(fmt_money(x, cur) for x in s["curve"]))
        lines.append(f"逆向選擇檢查：已成交群開盤買收盤賣平均 {fmt_pct(s.get('filled_oc')) if s.get('filled_oc') is not None else '—'}"
                     f"｜未成交群 {fmt_pct(s.get('nofill_cf')) if s.get('nofill_cf') is not None else '—'}")
        lines.append(f"異常：跌停鎖死 {s['limit_down']}｜暫停交易 {s['halt']}｜日線備援 {s['fallback_daily']}"
                     f"｜收盤價不一致 {s['close_mismatch']}")
        if s.get("gate_detail"):
            lines += _gate_lines(s["market"], {}, s.get("gate_status", "collecting"), s["gate_detail"])
        lines.append("")
    return NotificationMessage(dedupe_key=f"ALL:{week_label}:weekly", kind="weekly", market="ALL",
                               title=f"【週報】{week_label}", body_blocks=[{"type": "lines", "lines": lines}])


def alert_message(alert_id: str, market: str, trade_date: str | None, severity: str, code: str,
                  message: str) -> NotificationMessage:
    sev = {"info": "資訊", "warning": "注意", "critical": "嚴重"}[severity]
    lines = [message, f"代號：{code}"]
    if trade_date:
        lines.append(f"交易日：{trade_date}")
    return NotificationMessage(dedupe_key=f"alert:{alert_id}", kind="alert", market=market,
                               title=f"【{MARKET_ZH.get(market, market)}｜警示（{sev}）】",
                               body_blocks=[{"type": "lines", "lines": lines}],
                               priority="high" if severity == "critical" else "normal")


# ------------------------------------------------------------------ renderers

def body_lines(msg: NotificationMessage) -> list[str]:
    out: list[str] = []
    for b in msg.body_blocks:
        if b.get("type") == "lines":
            out += list(b["lines"])
        elif b.get("type") == "text":
            out += str(b["text"]).split("\n")
    return out


def render_text(msg: NotificationMessage) -> str:
    return "\n".join([msg.title] + body_lines(msg))


def render_html_lines(msg: NotificationMessage) -> list[str]:
    return [f"<b>{html.escape(msg.title, quote=False)}</b>"] + [html.escape(x, quote=False) for x in body_lines(msg)]


TELEGRAM_LIMIT = 4096


def split_lines(lines: list[str], limit: int = TELEGRAM_LIMIT) -> list[str]:
    """Split into <= limit chars per segment, on line boundaries; prefix （i／n） when >1."""
    reserve = 16  # room for the （i／n） prefix
    cap = limit - reserve
    pieces: list[str] = []
    for ln in lines:
        while len(ln) > cap:
            pieces.append(ln[:cap])
            ln = ln[cap:]
        pieces.append(ln)
    segs: list[str] = []
    cur = ""
    for p in pieces:
        cand = p if not cur else cur + "\n" + p
        if len(cand) > cap and cur:
            segs.append(cur)
            cur = p
        else:
            cur = cand
    if cur or not segs:
        segs.append(cur)
    n = len(segs)
    if n == 1:
        return segs
    return [f"（{i}／{n}）\n{s}" for i, s in enumerate(segs, start=1)]
