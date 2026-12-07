"""Private Telegram status messages for folders assembled on this site."""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

from .core import Store
from .telegram_api import TelegramApi, TelegramError


log = logging.getLogger(__name__)


def project_label(project):
    return f"{project['city']} / {project['shop']}"


def item_word(count):
    if count % 10 == 1 and count % 100 != 11:
        return "товар"
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return "товара"
    return "товаров"


def chunks(header, lines, limit=3800):
    message = header
    for line in lines:
        addition = "\n" + line
        if len(message) + len(addition) > limit and message != header:
            yield message
            message = header + " (продолжение)"
        message += addition
    yield message


def built_messages(store, event):
    project = store.project(event["project_id"])
    versions = [store.version(item) for item in json.loads(event["version_ids_json"])]
    header = f"Папки собраны на сайте · {project_label(project)}"
    lines = [f"• {item['model']} → {item['folder_name']}" for item in versions]
    return list(chunks(header, lines))


def status_messages(store):
    for project in store.list_projects():
        latest = {}
        for version in store.list_versions(project["id"]):
            latest[version["model"]] = version
        header = f"На сайте · {project_label(project)} · {len(latest)} {item_word(len(latest))}"
        lines = [f"• {model} → {version['folder_name']}"
                 for model, version in sorted(latest.items(), key=lambda item: item[0].casefold())]
        yield from chunks(header, lines or ["Собранных папок пока нет."])


def process_events(store, telegram, chat_id):
    for event in store.pending_bot_events():
        for message in built_messages(store, event):
            telegram.send_message(chat_id, message)
        store.mark_bot_event_sent(event["id"])


def process_updates(store, telegram, chat_id):
    saved = store.bot_state("telegram_offset")
    offset = int(saved) if saved is not None else None
    for update in telegram.get_updates(offset, timeout=20):
        next_offset = int(update["update_id"]) + 1
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        if chat.get("type") == "private" and chat.get("id") == chat_id:
            command = (message.get("text") or "").split(maxsplit=1)[0].split("@", 1)[0]
            if command == "/start":
                telegram.send_message(chat_id,
                    "Бот показывает папки, собранные на сайте «Фото / Avito». "
                    "Отправьте /status, чтобы посмотреть состояние проектов.")
            elif command == "/status":
                messages = list(status_messages(store))
                for text in messages or ["Проектов пока нет."]:
                    telegram.send_message(chat_id, text)
        store.set_bot_state("telegram_offset", next_offset)


def run():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    token_file = Path(os.environ["AVITO_TELEGRAM_TOKEN_FILE"])
    token = token_file.read_text(encoding="utf-8").strip()
    chat_id = int(os.environ["AVITO_TELEGRAM_CHAT_ID"])
    telegram = TelegramApi(token)
    store = Store(Path(os.environ.get("AVITO_DATA_DIR", "./data")))
    while True:
        try:
            process_events(store, telegram, chat_id)
            process_updates(store, telegram, chat_id)
        except (TelegramError, OSError, ValueError, KeyError) as exc:
            log.warning("Telegram status worker retrying: %s", exc)
            time.sleep(5)


if __name__ == "__main__":
    run()
