"""File notifier (shadow-run archive): appends JSON lines."""
from __future__ import annotations

import json
from pathlib import Path

from daytrade.notify.base import DeliveryResult, NotificationMessage
from daytrade.notify.formatter import render_text


class FileNotifier:
    name = "file"

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def send(self, message: NotificationMessage, silent: bool, start_part: int = 0) -> DeliveryResult:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"dedupe_key": message.dedupe_key, "silent": silent,
                                 "text": render_text(message)}, ensure_ascii=False) + "\n")
        return DeliveryResult(ok=True, provider_message_id=f"file:{message.dedupe_key}", sent_parts=1)

    def preview(self, message: NotificationMessage, silent: bool) -> dict:
        return {"channel": "file", "dedupe_key": message.dedupe_key, "would_send": True, "silent": silent,
                "text": render_text(message)}
