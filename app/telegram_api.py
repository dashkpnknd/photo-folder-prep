"""Small Telegram Bot API client. The token is supplied through environment only."""

from __future__ import annotations

import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class TelegramError(RuntimeError):
    pass


class TelegramApi:
    def __init__(self, token: str):
        if not token:
            raise ValueError("A Telegram bot token is required")
        self._endpoint = f"https://api.telegram.org/bot{token}/"

    def call(self, method: str, payload: dict | None = None, timeout: int = 20):
        request = Request(
            self._endpoint + method,
            data=json.dumps(payload or {}, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=timeout) as response:
                result = json.load(response)
        except HTTPError as exc:
            raise TelegramError(f"Telegram {method} returned HTTP {exc.code}") from None
        except (URLError, TimeoutError, ValueError):
            raise TelegramError(f"Telegram {method} request failed") from None
        if not result.get("ok"):
            raise TelegramError(f"Telegram {method} returned an error")
        return result["result"]

    def get_updates(self, offset: int | None, timeout: int = 20):
        payload = {"timeout": timeout, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        return self.call("getUpdates", payload, timeout=timeout + 10)

    def send_message(self, chat_id: int, text: str):
        return self.call("sendMessage", {"chat_id": chat_id, "text": text})
