import json
import os

import pytest
import requests

from daytrade import cli, env

FAKE_TOKEN = "987654321:FAKE-TOKEN-zyxwvutsrqponmlkjihgfedcba"


def test_dotenv_loader_only_fills_unset(tmp_path, monkeypatch):
    monkeypatch.delenv("DAYTRADE_DISABLE_DOTENV")
    f = tmp_path / ".env"
    f.write_text("DAYTRADE_A=1\nexport DAYTRADE_B='two'\n# c\nOTHER=x\nDAYTRADE_C=fromfile\n", encoding="utf-8")
    monkeypatch.setenv("DAYTRADE_C", "preset")
    n = env.load_dotenv(f)
    assert n == 2 and os.environ["DAYTRADE_A"] == "1" and os.environ["DAYTRADE_B"] == "two"
    assert os.environ["DAYTRADE_C"] == "preset" and "OTHER" not in os.environ
    for k in ("DAYTRADE_A", "DAYTRADE_B"):
        monkeypatch.delenv(k)


def test_redact():
    os.environ["DAYTRADE_TELEGRAM_BOT_TOKEN"] = FAKE_TOKEN
    try:
        assert env.redact(f"url/bot{FAKE_TOKEN}/x") == "url/bot***/x"
    finally:
        del os.environ["DAYTRADE_TELEGRAM_BOT_TOKEN"]


def test_cli_dry_run_no_http_no_token(tmp_path, capsys, monkeypatch):
    """CLI init-db + notify --dry-run: no HTTP, fake token never printed, payload shown."""
    db = str(tmp_path / "c.sqlite3")
    monkeypatch.setenv("DAYTRADE_TELEGRAM_BOT_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("DAYTRADE_TELEGRAM_CHAT_ID", "-1001")
    monkeypatch.setenv("DAYTRADE_TELEGRAM_THREAD_ID", "42")

    def boom(*a, **k):
        raise AssertionError("HTTP")
    monkeypatch.setattr(requests.Session, "request", boom)
    assert cli.main(["--db", db, "init-db", "--start-date", "2026-12-01"]) == 0
    from datetime import datetime
    from daytrade import calendar as cal
    from daytrade.db import store
    from daytrade.notify import formatter, outbox
    conn = store.connect(db)
    outbox.enqueue(conn, formatter.no_trade_message("TW", "2026-12-02", "HOLIDAY"), datetime.now(cal.TAIPEI))
    conn.close()
    assert cli.main(["--db", db, "notify", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert FAKE_TOKEN not in out and "FAKE-TOKEN" not in out
    assert '"would_send": true' in out and "今日空手" in out and '"parse_mode": "HTML"' in out
    conn = store.connect(db)
    assert conn.execute("SELECT status FROM notification_outbox").fetchone()[0] == "pending"
    rows = conn.execute("SELECT * FROM notification_outbox").fetchall()
    for r in rows:
        assert FAKE_TOKEN not in json.dumps(dict(r), ensure_ascii=False)
    for table in ("alert", "app_setting", "audit_log"):
        for r in conn.execute(f"SELECT * FROM {table}"):
            assert FAKE_TOKEN not in json.dumps(dict(r), ensure_ascii=False)


def test_cli_schedule_lists_without_starting(capsys):
    assert cli.main(["schedule"]) == 0
    out = capsys.readouterr().out
    assert "daytrade-us-notify-post" in out and "排程尚未啟用" in out


def test_cli_providers_status_hides_values(capsys, monkeypatch):
    monkeypatch.setenv("DAYTRADE_FINNHUB_API_KEY", "secret-finnhub-key-123")
    assert cli.main(["providers"]) == 0
    out = capsys.readouterr().out
    assert "secret-finnhub-key-123" not in out and "未啟用" in out
