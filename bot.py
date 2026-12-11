"""Рабочий помощник в Telegram - точка входа.

Запуск:  python bot.py
Настройки приходят из переменных окружения (см. .env.example).
"""
from __future__ import annotations

import logging
import os
import signal
import sys
import time
from typing import Any

from assistant.ai import AIClient
from assistant.config import Config
from assistant.dropbox import DropServer
from assistant.handlers import Assistant
from assistant.mailbox import Mailbox
from assistant.reminders import ReminderWorker
from assistant.store import Store
from assistant.tg import Telegram, TelegramError

log = logging.getLogger("assistant")

COMMANDS = [
    {"command": "start", "description": "начать работу"},
    {"command": "help", "description": "все возможности"},
    {"command": "status", "description": "состояние помощника"},
    {"command": "unread", "description": "непрочитанные письма"},
    {"command": "mail", "description": "поиск писем"},
    {"command": "read", "description": "открыть письмо"},
    {"command": "att", "description": "вложение письма"},
    {"command": "send", "description": "отправить письмо"},
    {"command": "sent", "description": "папка «Отправленные»"},
    {"command": "files", "description": "мой «Ящик» с файлами"},
    {"command": "file", "description": "прислать файл"},
    {"command": "tomail", "description": "отправить файл на почту"},
    {"command": "note", "description": "заметка"},
    {"command": "notes", "description": "список заметок"},
    {"command": "remind", "description": "напомнить мне"},
    {"command": "reminds", "description": "список напоминаний"},
    {"command": "ask", "description": "спросить ИИ"},
]

_shutdown = False


def _signal_handler(signum: int, frame: Any) -> None:  # noqa: ARG001
    global _shutdown
    _shutdown = True
    log.info("получен сигнал остановки")


def build_assistant(cfg: Config) -> tuple[Assistant, Store, Any]:
    """Собрать бота из настроек."""
    cfg.ensure_dirs()
    store = Store(cfg.db_path)
    tg = Telegram(cfg.telegram_token, cfg.telegram_api_base, proxy=cfg.telegram_proxy)
    ai = AIClient(cfg.ai_base_url, cfg.ai_token, cfg.ai_model, proxy=cfg.telegram_proxy) \
        if cfg.ai_token else None

    def mailbox_factory() -> Mailbox:
        return Mailbox(cfg.mail_user, cfg.mail_pass, cfg.mail_imap_host, cfg.mail_imap_port)

    assistant = Assistant(cfg, tg, store, ai, mailbox_factory)
    return assistant, store, tg


def main() -> int:
    global _shutdown
    cfg = Config.from_env()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    if not cfg.telegram_token:
        log.error("не задан TELEGRAM_TOKEN - бот не запустится")
        return 2

    signal.signal(signal.SIGINT, _signal_handler)
    try:
        signal.signal(signal.SIGTERM, _signal_handler)
    except (AttributeError, ValueError):
        pass

    assistant, store, tg = build_assistant(cfg)
    try:
        me = tg.get_me()
        log.info("бот запущен: @%s (%s)", me.get("username"), me.get("first_name"))
        tg.set_my_commands(COMMANDS)
    except TelegramError as exc:
        log.error("не удалось подключиться к Telegram: %s", exc)
        return 3

    worker = ReminderWorker(store, lambda chat_id, text: tg.send_message(chat_id, text))
    worker.start()

    server = DropServer(cfg, store, lambda chat_id, text: tg.send_message(chat_id, text),
                        port=cfg.http_port)
    server.start()

    offset = 0
    log.info("жду сообщений")
    while not _shutdown:
        try:
            updates = tg.get_updates(offset)
        except TelegramError as exc:
            log.warning("ошибка получения обновлений: %s", exc)
            time.sleep(5)
            continue
        for update in updates:
            try:
                offset = max(offset, int(update["update_id"]) + 1)
            except (KeyError, TypeError, ValueError):
                pass
            try:
                assistant.handle_update(update)
            except Exception:  # noqa: BLE001
                log.exception("необработанная ошибка")
    log.info("останавливаюсь")
    worker.stop()
    server.stop()
    store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
