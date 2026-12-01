"""Minimal .env loader and DAYTRADE_ variable access.

Values are never printed or logged. The loader only fills variables that are not
already set in the process environment.
"""
from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]

ALPACA_KEY_VARS = ("DAYTRADE_ALPACA_API_KEY", "DAYTRADE_ALPACA_API_KEY_ID")
ALPACA_SECRET_VARS = ("DAYTRADE_ALPACA_API_SECRET", "DAYTRADE_ALPACA_API_SECRET_KEY")

SECRET_VARS = (
    "DAYTRADE_TELEGRAM_BOT_TOKEN",
    "DAYTRADE_FUGLE_API_KEY",
    "DAYTRADE_FINNHUB_API_KEY",
    *ALPACA_KEY_VARS,
    *ALPACA_SECRET_VARS,
)


def get_first(*names: str) -> str | None:
    """First non-empty variable among names (primary name first, then legacy aliases)."""
    for n in names:
        v = get(n)
        if v is not None:
            return v
    return None


def load_dotenv(path: str | os.PathLike | None = None) -> int:
    """Load KEY=VALUE pairs; returns count of variables newly set (never values)."""
    if os.environ.get("DAYTRADE_DISABLE_DOTENV") == "1":
        return 0
    p = Path(path) if path else PROJECT_ROOT / ".env"
    if not p.is_file():
        return 0
    count = 0
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if not key.startswith("DAYTRADE_"):
            continue  # only our own namespace
        if key in os.environ:
            continue
        os.environ[key] = value
        count += 1
    return count


def get(name: str, default: str | None = None) -> str | None:
    if not name.startswith("DAYTRADE_"):
        raise ValueError("only DAYTRADE_ variables may be read")
    v = os.environ.get(name)
    if v is None or v.strip() == "":
        return default
    return v.strip()


def is_set(name: str) -> bool:
    return get(name) is not None


def secret_values() -> list[str]:
    """All currently loaded secret values (for redaction only)."""
    out = []
    for n in SECRET_VARS:
        v = os.environ.get(n)
        if v and len(v.strip()) >= 4:
            out.append(v.strip())
    return out


def redact(text: str, extra: list[str] | None = None) -> str:
    if text is None:
        return text
    s = str(text)
    for secret in secret_values() + list(extra or []):
        if secret:
            s = s.replace(secret, "***")
    return s
