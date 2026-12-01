import json
from datetime import datetime
from decimal import Decimal
from unittest.mock import Mock

import pytest

from conftest import session_bars
from daytrade import calendar as cal, cli, replay
from daytrade.notify.telegram import MASK_SET, MASK_UNSET
from daytrade.types import DailyBar
from fakes import FakeData, set_tw_day, us_symbol


@pytest.mark.parametrize("thread", ["42", None], ids=["thread-configured", "thread-missing"])
def test_replay_dry_run_payloads_and_missing_thread(tmp_path, monkeypatch, capsys, thread):
    """A21／A22：回放預覽保留主題及靜音設定，缺少主題時阻斷。"""
    monkeypatch.setenv("DAYTRADE_TELEGRAM_BOT_TOKEN", "synthetic-replay-bot")
    monkeypatch.setenv("DAYTRADE_TELEGRAM_CHAT_ID", "-1001")
    if thread:
        monkeypatch.setenv("DAYTRADE_TELEGRAM_THREAD_ID", thread)
    now = datetime(2026, 12, 2, 8, tzinfo=cal.TAIPEI)
    dates = {m: replay.replay_dates(m, now, 7) for m in ("TW", "US")}

    class ReplayData(FakeData):
        def __init__(self, **kwargs):
            super().__init__()
            self.twse = self
            self.log = []
            for d in dates["TW"]:
                set_tw_day(self, d, ["2330", "2317", "2454"])
            for d in dates["US"]:
                self.us[d] = [us_symbol("AAPL", d)]
                for symbol in ("AAPL", "MSFT", "NVDA"):
                    self.bars[("US", symbol, d, "1m")] = session_bars("US", d, "100")
                    price = Decimal("100")
                    self.official[("US", symbol, d)] = DailyBar(d, price, price, price, price, 1000)

        def daily_quotes(self, d):
            return {"2330": (self.official[("TW", "2330", d)], "台積電")}

        def provider_status(self):
            return {"alpaca": "已啟用（IEX 免費資料，成交量會低估）"}

    monkeypatch.setattr(replay, "LiveMarketData", ReplayData)
    monkeypatch.setattr(replay.env, "PROJECT_ROOT", tmp_path)
    telegram_http = Mock(side_effect=AssertionError("推播預覽呼叫了 Telegram"))
    monkeypatch.setattr(replay.NoHttpSession, "post", telegram_http)
    real_run_replay = replay.run_replay
    monkeypatch.setattr(replay, "run_replay", lambda **kw: real_run_replay(now=now, **kw))
    db = tmp_path / "data" / "replay" / "replay-r2.sqlite3"
    assert cli.main(["replay", "--days", "7", "--db", str(db), "--dry-run"]) == 0
    assert db.is_file() and db.with_name("replay-r2-engine.sqlite3").is_file()
    output = tmp_path / "replay-output"
    summary = json.loads((output / "summary.json").read_text())
    previews = [json.loads(line) for line in (output / "previews.jsonl").read_text().splitlines()]
    assert summary["telegram_http_requests"] == 0
    telegram_http.assert_not_called()
    assert "IEX" in capsys.readouterr().out
    for run in summary["runs"]:
        matching = [p["preview"] for p in previews if p["mode"] == run["mode"]]
        assert run["dry_run_notifications"] == len(matching) > 0
        assert run["dry_run_blocked"] == (0 if thread else len(matching))
        assert run["markets"]["TW"]["orders"] > 0
        for market in ("TW", "US"):
            market_run = run["markets"][market]
            assert market_run["trading_days_replayed"] == len(dates[market])
            assert market_run["dry_run_notifications"] > 0
            assert market_run["dry_run_blocked"] == (0 if thread else market_run["dry_run_notifications"])
        assert any(p["dedupe_key"].startswith("US:") and p["dedupe_key"].endswith(":post_market") for p in matching)
        assert any(p["dedupe_key"].startswith("TW:") and p["dedupe_key"].endswith(":pre_market") for p in matching)
        for p in matching:
            assert p["would_send"] is bool(thread)
            if not thread:
                assert p["blocked_reason"] == "NOTIFY_THREAD_MISSING"
                assert "不會改發到群組主頻道" in p["blocked_message"]
            for payload in p["payloads"]:
                assert payload["message_thread_id"] == (MASK_SET if thread else MASK_UNSET)
                if p["dedupe_key"].startswith("US:") and p["dedupe_key"].endswith(":post_market"):
                    assert payload["disable_notification"] is True
                if p["dedupe_key"].startswith("TW:") and p["dedupe_key"].endswith(":pre_market"):
                    assert payload["disable_notification"] is False
