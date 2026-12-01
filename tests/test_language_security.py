"""Static checks: Taiwan Traditional Chinese wording, no broker SDKs, no secrets."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "daytrade"

BANNED_TERMS = ["數據", "信息", "默認", "優化", "質量", "視頻", "獲取", "登錄", "強平", "成交額", "板塊", "打分",
                "列表", "去重", "限流", "回踩", "封頂", "粒度", "口徑", "軟件", "程序", "用戶", "網絡", "服務器",
                "文件夾", "鏈接", "接口", "響應", "緩存", "運行"]
# Characters that only exist in Simplified Chinese (common ones)
SIMPLIFIED = set("这们为时单价买卖盘张个从对发设录资讯报进选计务线统据错误现库开关闭态状请应网络说读写图东车长门问间题级"
                 "历认证频轻优质绝产业历亏损涨额")


def _user_text_files():
    files = [p for p in SRC.rglob("*.py")] + [ROOT / "README.md", ROOT / ".env.example"]
    return [p for p in files if p.exists()]


def _cjk_strings(text: str) -> str:
    return "".join(re.findall(r"[　-鿿＀-￯]+", text))


def test_no_mainland_terms_in_user_visible_text():
    hits = []
    for p in _user_text_files():
        t = _cjk_strings(p.read_text(encoding="utf-8"))
        for w in BANNED_TERMS:
            if w in t:
                hits.append((p.name, w))
    assert hits == []


def test_no_simplified_characters():
    hits = []
    for p in _user_text_files():
        t = _cjk_strings(p.read_text(encoding="utf-8"))
        bad = {c for c in t if c in SIMPLIFIED}
        if bad:
            hits.append((p.name, "".join(sorted(bad))))
    assert hits == []


def test_no_broker_order_sdk_anywhere():
    banned = ["shioaji", "fugle_trade", "fugle-trade", "alpaca_trade_api", "alpaca-trade-api", "ib_insync",
              "alpaca.trading", "TradingClient", "place_order", "submit_order", "paper-api.alpaca.markets",
              "api.alpaca.markets"]
    files = list(SRC.rglob("*.py")) + [ROOT / "requirements.txt", ROOT / "pyproject.toml"]
    for p in files:
        t = p.read_text(encoding="utf-8")
        for b in banned:
            assert b not in t, f"{b} found in {p}"


def test_no_hardcoded_tokens():
    pat = re.compile(r"\d{8,10}:[A-Za-z0-9_-]{30,}")
    for p in list(SRC.rglob("*.py")) + [ROOT / "README.md", ROOT / ".env.example"]:
        assert not pat.search(p.read_text(encoding="utf-8")), p


def test_env_example_has_no_values_for_secrets():
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        if line.startswith(("DAYTRADE_TELEGRAM_BOT_TOKEN", "DAYTRADE_FUGLE", "DAYTRADE_FINNHUB", "DAYTRADE_ALPACA")):
            assert line.split("=", 1)[1].strip() == ""
