"""Console notifier (tests / manual)."""
from __future__ import annotations

import sys

from daytrade.notify.base import DeliveryResult, NotificationMessage
from daytrade.notify.formatter import render_text, split_lines, body_lines


class ConsoleNotifier:
    name = "console"

    def __init__(self, stream=None):
        self.stream = stream or sys.stdout
        self.sent: list[tuple[NotificationMessage, bool]] = []

    def send(self, message: NotificationMessage, silent: bool, start_part: int = 0) -> DeliveryResult:
        self.sent.append((message, silent))
        print(render_text(message), file=self.stream)
        return DeliveryResult(ok=True, provider_message_id=f"console-{len(self.sent)}", sent_parts=1)

    def preview(self, message: NotificationMessage, silent: bool) -> dict:
        return {"channel": "console", "dedupe_key": message.dedupe_key, "would_send": True,
                "silent": silent, "segments": split_lines([message.title] + body_lines(message))}
