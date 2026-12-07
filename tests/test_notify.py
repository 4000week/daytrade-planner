import json
from datetime import datetime

import pytest
import requests

from daytrade import calendar as cal
from daytrade.db import store
from daytrade.notify import formatter, outbox
from daytrade.notify.base import NotificationMessage, compute_silent
from daytrade.notify.telegram import TelegramNotifier

FAKE_TOKEN = "123456789:FAKE-TOKEN-abcdefghijklmnopqrstuvwxyz"


class Resp:
    def __init__(self, status, data):
        self.status_code = status
        self._d = data
        self.content = json.dumps(data).encode()

    def json(self):
        return self._d


class FakeSession:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = list(responses or [])

    def post(self, url, json=None, timeout=None):
        self.calls.append({"url": url, "json": json})
        if self.responses:
            r = self.responses.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        return Resp(200, {"ok": True, "result": {"message_id": len(self.calls)}})


def msg(kind="pre_market", market="TW", lines=None, key=None):
    return NotificationMessage(key or f"{market}:2026-12-02:{kind}", kind, market, "【台股｜盤前掛單】",
                               [{"type": "lines", "lines": lines or ["內容 <b>&"]}])


@pytest.fixture
def conn(tmp_path):
    c = store.connect(tmp_path / "t.sqlite3")
    store.init_db(c, start_trade_date="2026-12-01", now=datetime(2026, 12, 1, 9, tzinfo=cal.TAIPEI))
    return c


def notifier(session, thread="42", sleeps=None):
    return TelegramNotifier(FAKE_TOKEN, "-1001234567890", thread, session=session,
                            sleep=(sleeps.append if sleeps is not None else (lambda s: None)))


def test_A19_split_over_4096_in_order_same_thread_and_silent():
    """A19: >4096 chars -> segmented with （i／n）, order preserved, every part same thread & silent."""
    lines = [f"第 {i:04d} 行" + "測" * 60 for i in range(200)]
    s = FakeSession()
    n = notifier(s)
    res = n.send(msg(lines=lines), silent=True)
    assert res.ok and len(s.calls) > 1
    total = len(s.calls)
    for i, c in enumerate(s.calls, start=1):
        p = c["json"]
        assert len(p["text"]) <= 4096
        assert p["text"].startswith(f"（{i}／{total}）")
        assert p["message_thread_id"] == 42 and p["disable_notification"] is True
        assert p["parse_mode"] == "HTML"
    joined = "\n".join(c["json"]["text"] for c in s.calls)
    idx = [joined.index(f"第 {i:04d} 行") for i in range(200)]
    assert idx == sorted(idx)


def test_html_escaping():
    s = FakeSession()
    notifier(s).send(msg(lines=["a<b & c>d"]), silent=False)
    t = s.calls[0]["json"]["text"]
    assert "a&lt;b &amp; c&gt;d" in t and t.startswith("<b>")


def test_A21_thread_missing_blocked_then_sent_once(conn):
    """A21: no thread id -> refuse, never send to main chat, NOTIFY_THREAD_MISSING alert; then once only."""
    now = datetime(2026, 12, 2, 8, 35, tzinfo=cal.TAIPEI)
    outbox.enqueue(conn, msg(), now)
    s = FakeSession()
    res = outbox.dispatch(conn, notifier(s, thread=None), now)
    assert s.calls == [] and res[0]["error_code"] == "NOTIFY_THREAD_MISSING"
    a = conn.execute("SELECT severity FROM alert WHERE code='NOTIFY_THREAD_MISSING'").fetchone()
    assert a["severity"] == "critical"
    assert conn.execute("SELECT status FROM notification_outbox").fetchone()[0] == "pending"
    s2 = FakeSession()
    outbox.dispatch(conn, notifier(s2), now)
    outbox.dispatch(conn, notifier(s2), now)
    assert len(s2.calls) == 1 and s2.calls[0]["json"]["message_thread_id"] == 42
    row = conn.execute("SELECT * FROM notification_outbox").fetchone()
    assert row["status"] == "sent" and row["message_thread_id"] == 42


def test_missing_chat_or_token_blocked():
    s = FakeSession()
    n = TelegramNotifier(None, "-100", "42", session=s)
    assert n.send(msg(), False).error_code == "NOTIFY_CONFIG_MISSING" and s.calls == []


def test_A22_us_post_market_silent_tw_pre_market_not(conn):
    """A22: US post_market always disable_notification=true (EDT and EST); TW 08:35 pre-market false."""
    for when in (datetime(2026, 7, 2, 16, 25, tzinfo=cal.NEW_YORK), datetime(2026, 12, 2, 16, 25, tzinfo=cal.NEW_YORK)):
        assert compute_silent("US", "post_market", when) is True
    assert compute_silent("TW", "pre_market", datetime(2026, 12, 2, 8, 35, tzinfo=cal.TAIPEI)) is False
    assert compute_silent("TW", "alert", datetime(2026, 12, 2, 3, 0, tzinfo=cal.TAIPEI)) is True
    assert compute_silent("US", "pre_market", datetime(2026, 12, 2, 9, 21, tzinfo=cal.NEW_YORK)) is False  # 22:21 TPE
    s = FakeSession()
    now = datetime(2026, 12, 2, 16, 25, tzinfo=cal.NEW_YORK)
    m = msg(kind="post_market", market="US")
    m.silent = False  # caller cannot force False
    outbox.enqueue(conn, m, now)
    outbox.enqueue(conn, msg(kind="pre_market", market="TW", key="TW:2026-12-03:pre_market"), now)
    outbox.dispatch(conn, notifier(s), now, keys=["US:2026-12-02:post_market"])
    p = s.calls[0]["json"]
    assert p["message_thread_id"] == 42 and p["disable_notification"] is True
    s2 = FakeSession()
    outbox.dispatch(conn, notifier(s2), datetime(2026, 12, 3, 8, 35, tzinfo=cal.TAIPEI))
    assert s2.calls[0]["json"]["disable_notification"] is False


def test_B06_backoff_retry_then_success_not_duplicated(conn):
    """B6: transient failures retried with exponential backoff; success recorded; not re-sent."""
    now = datetime(2026, 12, 2, 9, 0, tzinfo=cal.TAIPEI)
    outbox.enqueue(conn, msg(), now)
    sleeps = []
    s = FakeSession([requests.ConnectionError("boom"), Resp(502, {"ok": False, "description": "Bad Gateway"}),
                     Resp(429, {"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 7}})])
    outbox.dispatch(conn, notifier(s, sleeps=sleeps), now)
    assert len(s.calls) == 4 and sleeps == [1.0, 2.0, 7.0]
    assert conn.execute("SELECT status FROM notification_outbox").fetchone()[0] == "sent"
    outbox.dispatch(conn, notifier(s, sleeps=sleeps), now)
    assert len(s.calls) == 4


def test_retry_exhausted_marks_failed_and_alert(conn):
    now = datetime(2026, 12, 2, 9, 0, tzinfo=cal.TAIPEI)
    outbox.enqueue(conn, msg(), now)
    s = FakeSession([Resp(500, {"ok": False})] * 5)
    outbox.dispatch(conn, notifier(s), now)
    assert len(s.calls) == 5
    assert conn.execute("SELECT status FROM notification_outbox").fetchone()[0] == "failed"
    assert conn.execute("SELECT COUNT(*) FROM alert WHERE code='NOTIFY_FAILED'").fetchone()[0] == 1
    assert outbox.retry_failed(conn, now) == 1


def test_thread_not_found_no_retry_no_other_target(conn):
    now = datetime(2026, 12, 2, 9, 0, tzinfo=cal.TAIPEI)
    outbox.enqueue(conn, msg(), now)
    s = FakeSession([Resp(400, {"ok": False, "description": "Bad Request: message thread not found"})])
    outbox.dispatch(conn, notifier(s), now)
    assert len(s.calls) == 1 and s.calls[0]["json"]["message_thread_id"] == 42
    assert conn.execute("SELECT status FROM notification_outbox").fetchone()[0] == "failed"


def test_dry_run_no_http_and_no_token(conn, capsys, monkeypatch):
    """dry-run: prints payload preview, no HTTP, token never shown; thread-missing shown as blocked."""
    monkeypatch.setenv("DAYTRADE_TELEGRAM_BOT_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("DAYTRADE_TELEGRAM_CHAT_ID", "-1001234567890")
    now = datetime(2026, 12, 2, 9, 0, tzinfo=cal.TAIPEI)
    outbox.enqueue(conn, msg(), now)

    def boom(*a, **k):
        raise AssertionError("HTTP in dry-run")
    monkeypatch.setattr(requests.Session, "request", boom)
    n = TelegramNotifier.from_env()
    out = []
    res = outbox.dispatch(conn, n, now, dry_run=True, out=out.append)
    text = "\n".join(out)
    assert FAKE_TOKEN not in text and "FAKE-TOKEN" not in text
    assert res[0]["preview"]["would_send"] is False
    assert res[0]["preview"]["blocked_reason"] == "NOTIFY_THREAD_MISSING"
    assert "拒絕送出" in text
    assert conn.execute("SELECT status FROM notification_outbox").fetchone()[0] == "pending"


def test_error_messages_redact_token():
    s = FakeSession([requests.ConnectionError(f"failed https://api.telegram.org/bot{FAKE_TOKEN}/sendMessage")] * 5)
    res = notifier(s).send(msg(), False)
    assert not res.ok and FAKE_TOKEN not in (res.error or "") and "***" in res.error


def test_message_templates_have_required_fields():
    o = {"symbol": "2330", "name": "範例", "ref_price": "250", "buy_limit_price": "248.5",
         "target_sell_price": "253.5", "quantity_lots": 1, "quantity_shares": 1000, "est_cost_x100": 24_850_000,
         "order_status": "locked", "pick_reason": "量比 1.6"}
    m = formatter.pre_market_message("TW", "2026-12-02", 1, 100_000_000, "TWD", [o, dict(o, symbol="2317")], 0, 100,
                                     "0.5", target_multiplier="1.02")
    t = formatter.render_text(m)
    for s in ("【台股｜盤前掛單】2026-12-02（三）", "策略版本 v1｜期初淨值 NT$1,000,000", "參考價 250.0｜買價 248.5｜目標 253.5",
              "1 張｜預估投入 NT$248,500", "規則：開盤前掛好買單與 +2% 賣單"):
        assert s in t
    u = dict(o, symbol="AAA", name="", ref_price="120.00", buy_limit_price="119.76", target_sell_price="122.16",
             quantity_shares=125, est_cost_x100=1_497_000)
    t = formatter.render_text(formatter.pre_market_message("US", "2026-12-02", 2, 3_000_000, "USD", [u], 1_500_000,
                                                           3000, "0.5", target_multiplier="1.02"))
    assert "本日只有 1 檔符合條件，採半倉：投入上限 50%，保留現金 US$15,000.00" in t
    assert "盤前價 120.00｜買價 119.76｜目標 122.16" in t and "125 股｜預估投入 US$14,970.00" in t
    nt = formatter.render_text(formatter.no_trade_message("TW", "2026-12-02", "EMPTY_DAY_INSUFFICIENT_PICKS"))
    assert "候選不足 2 檔" in nt


def test_gate_text_uses_next_checkpoint_not_end():
    d = {"pass_lines": {}, "next_checkpoint": 80, "day_index": 61, "early_warnings": []}
    lines = formatter._gate_lines("TW", {}, "adjust", d)
    t = "\n".join(lines)
    assert "下一個檢查節點：第 80 個交易日" in t and "結束" not in t


def test_pre_market_requires_target_multiplier_and_follows_config():
    o = {"symbol": "2330", "name": "範例", "ref_price": "250", "buy_limit_price": "248.5",
         "target_sell_price": "253.5", "quantity_lots": 1, "quantity_shares": 1000, "est_cost_x100": 24_850_000,
         "order_status": "locked"}
    with pytest.raises(TypeError):
        formatter.pre_market_message("TW", "2026-12-02", 1, 100_000_000, "TWD", [o], 0, 100, "0.5")
    t101 = formatter.render_text(formatter.pre_market_message(
        "TW", "2026-12-02", 1, 100_000_000, "TWD", [o], 0, 100, "0.5", target_multiplier="1.01"))
    t102 = formatter.render_text(formatter.pre_market_message(
        "TW", "2026-12-02", 1, 100_000_000, "TWD", [o], 0, 100, "0.5", target_multiplier="1.02"))
    assert "規則：開盤前掛好買單與 +1% 賣單" in t101
    assert "規則：開盤前掛好買單與 +2% 賣單" in t102
    assert "+2%" not in t101
