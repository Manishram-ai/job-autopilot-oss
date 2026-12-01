"""Push notifications via ntfy.sh and/or Telegram. Failures never break the pipeline."""

from __future__ import annotations

import json
import urllib.parse
import urllib.request

from .config import settings
from .secrets import get_secret


def notify(event: str, title: str, message: str, url: str | None = None) -> None:
    cfg = settings().section("notify")
    if event not in (cfg.get("events") or []):
        return
    topic = (cfg.get("ntfy_topic") or "").strip()
    if topic:
        try:
            headers = {"Title": title.encode("ascii", "ignore").decode()[:200]}
            if url:
                headers["Click"] = url
            req = urllib.request.Request(f"https://ntfy.sh/{urllib.parse.quote(topic)}",
                                         data=message.encode(), headers=headers, method="POST")
            urllib.request.urlopen(req, timeout=10).read()
        except Exception:
            pass
    chat_id = str(cfg.get("telegram_chat_id") or "").strip()
    token = get_secret("telegram-bot-token") if chat_id else None
    if chat_id and token:
        try:
            text = f"*{title}*\n{message}" + (f"\n{url}" if url else "")
            body = json.dumps({"chat_id": chat_id, "text": text, "parse_mode": "Markdown",
                               "disable_web_page_preview": True}).encode()
            req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=body,
                                         headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=10).read()
        except Exception:
            pass
