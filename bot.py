"""Рабочий помощник в Telegram - точка входа.

Бот работает в двух режимах:
  * обычные команды (/unread, /files, /note ...) - отвечает мгновенно, без модели;
  * любой другой текст - это умный ассистент: модель сама выбирает нужные
    инструменты (почта, заметки, память, напоминания, чаты, интернет).

Запуск:  python bot.py
"""
from __future__ import annotations

import logging
import os
import signal
import sys
import time
from typing import Any

from assistant.brain import Brain, build_provider
from assistant.config import Config
from assistant.dropbox import DropServer
from assistant.handlers import Assistant, parse_command
from assistant.mailbox import Mailbox
from assistant.reminders import ReminderWorker
from assistant.store import Store
from assistant.tg import Telegram, TelegramError
from assistant.tools import TOOL_SCHEMAS, ToolContext, run_tool
from assistant import userbot as userbot_module

log = logging.getLogger("assistant")

COMMANDS = [
    {"command": "start", "description": "начать работу"},
    {"command": "help", "description": "все возможности"},
    {"command": "status", "description": "состояние помощника"},
    {"command": "ask", "description": "спросить ассистента"},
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
    {"command": "login", "description": "вход в Telegram для чтения чатов"},
]

DIRECT_COMMANDS = {
    "/start", "/help", "/menu", "/about", "/status", "/unread", "/mail", "/read",
    "/att", "/send", "/sent", "/files", "/file", "/del", "/tomail", "/note",
    "/notes", "/delnote", "/remind", "/reminds", "/cancel", "/ask", "/login",
}

_shutdown = False


def _signal_handler(signum: int, frame: Any) -> None:  # noqa: ARG001
    global _shutdown
    _shutdown = True
    log.info("получен сигнал остановки")


class AssistantBot:
    """Собирает все части вместе и принимает сообщения."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        cfg.ensure_dirs()
        self.store = Store(cfg.db_path)
        self.tg = Telegram(cfg.telegram_token, cfg.telegram_api_base, proxy=cfg.telegram_proxy)
        self.provider = build_provider(cfg)
        self.userbot = userbot_module.from_env(cfg)

        def mailbox_factory() -> Mailbox:
            return Mailbox(cfg.mail_user, cfg.mail_pass, cfg.mail_imap_host, cfg.mail_imap_port)

        self.assistant = Assistant(cfg, self.tg, self.store, None, mailbox_factory)
        self.brain = Brain(
            self.provider,
            TOOL_SCHEMAS,
            runner=self._run_tool,
            store=self.store,
            chat_id="",
        )

    # -- инструменты ----------------------------------------------------------

    def _run_tool(self, name: str, args: dict[str, Any]) -> str:
        chat_id = self.brain.chat_id
        ctx = ToolContext(
            cfg=self.cfg,
            store=self.store,
            tg=self.tg,
            mailbox_factory=lambda: Mailbox(
                self.cfg.mail_user, self.cfg.mail_pass, self.cfg.mail_imap_host, self.cfg.mail_imap_port
            ),
            userbot=self.userbot,
            chat_id=chat_id,
        )
        return run_tool(ctx, name, args)

    # -- вход -----------------------------------------------------------------

    def handle_update(self, update: dict[str, Any]) -> None:
        if "callback_query" in update:
            self.assistant.handle_update(update)
            return
        message = update.get("message") or update.get("edited_message")
        if not message:
            return
        chat_id = (message.get("chat") or {}).get("id")
        if chat_id is None:
            return
        text = (message.get("text") or "").strip()
        document = message.get("document")
        photo = message.get("photo")

        if document or photo:
            self.assistant.handle_update(update)
            return

        if not text:
            return

        command, args = parse_command(text)
        if command == "/login":
            self._login_start(chat_id)
            return

        if self.store.get_draft(str(chat_id)):
            # идёт подготовка письма - продолжаем её, а не отвечаем моделью
            self.assistant.handle_update(update)
            return

        if self.store.get_value("login_step", ""):
            # идёт вход в Telegram - принимаем телефон, код или пароль
            self.handle_login_answer(chat_id, text)
            return

        if command and command in DIRECT_COMMANDS and command != "/ask":
            self.assistant.handle_update(update)
            return

        if command == "/ask":
            question = args.strip() or text
        else:
            question = text
        self.brain.chat_id = str(chat_id)
        try:
            answer = self.brain.answer(question)
        except Exception as exc:  # noqa: BLE001
            log.exception("ошибка в агенте")
            answer = f"Что-то пошло не так: {exc}"
        self.tg.send_message(chat_id, answer)

    # -- личный вход в Telegram ----------------------------------------------

    def _login_start(self, chat_id: Any) -> None:
        if self.userbot is None:
            self.tg.send_message(
                chat_id,
                "Личный вход не настроен: в настройках приложения нужны TELEGRAM_API_ID "
                "и TELEGRAM_API_HASH (выдаются на my.telegram.org бесплатно).\n\n"
                "Без этого бот всё равно работает: его можно добавить в любой чат, "
                "и тогда он будет видеть переписку там.",
            )
            return
        if self.userbot.session_exists:
            try:
                self.userbot.start()
                self.tg.send_message(chat_id, "Вход уже выполнен, чаты доступны.")
                return
            except Exception as exc:  # noqa: BLE001
                self.tg.send_message(chat_id, f"Не удалось войти: {exc}")
                return
        self.store.set_value("login_step", "phone")
        self.store.set_value("login_chat", str(chat_id))
        self.tg.send_message(
            chat_id,
            "Напишите номер телефона, под которым входите в Telegram "
            "(например +79991234567). Код подтверждения придёт в Telegram, "
            "пришлите его сюда следующим сообщением.",
        )

    def handle_login_answer(self, chat_id: Any, text: str) -> None:
        """Продолжение входа: телефон -> код -> пароль 2FA."""
        step = self.store.get_value("login_step", "")
        if not step:
            return
        if step == "phone":
            try:
                hint = self.userbot.request_code(text)
            except Exception as exc:  # noqa: BLE001
                self.tg.send_message(chat_id, f"Не получилось отправить код: {exc}")
                return
            self.store.set_value("login_step", "code")
            self.tg.send_message(chat_id, hint + "\n\nПришлите код из Telegram сюда.")
            return
        if step == "code":
            try:
                message = self.userbot.complete_login(text)
            except Exception as exc:  # noqa: BLE001
                if "парол" in str(exc).lower():
                    self.store.set_value("login_step", "password")
                    self.tg.send_message(chat_id, str(exc))
                    return
                self.tg.send_message(chat_id, f"Код не принят: {exc}")
                return
            self.store.set_value("login_step", "")
            self.tg.send_message(chat_id, f"{message}\n\nТеперь ассистент видит ваши чаты.")
            return
        if step == "password":
            try:
                message = self.userbot.sign_in_password(text)
            except Exception as exc:  # noqa: BLE001
                self.tg.send_message(chat_id, f"Пароль не принят: {exc}")
                return
            self.store.set_value("login_step", "")
            self.tg.send_message(chat_id, f"{message}\n\nТеперь ассистент видит ваши чаты.")

    def start(self) -> None:
        """Главный цикл: опрос Telegram и обработка обновлений."""
        try:
            me = self.tg.get_me()
            log.info("бот запущен: @%s", me.get("username"))
            self.tg.set_my_commands(COMMANDS)
        except TelegramError as exc:
            log.error("не удалось подключиться к Telegram: %s", exc)
            raise SystemExit(3)

        if self.userbot is not None:
            try:
                self.userbot.start()
                log.info("личный вход в Telegram выполнен")
            except Exception as exc:  # noqa: BLE001
                log.info("личный вход пока не выполнен: %s", exc)

        offset = 0
        log.info("жду сообщений")
        while not _shutdown:
            try:
                updates = self.tg.get_updates(offset)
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
                    self.handle_update(update)
                except Exception:  # noqa: BLE001
                    log.exception("необработанная ошибка")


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

    bot = AssistantBot(cfg)
    worker = ReminderWorker(bot.store, lambda chat_id, text: bot.tg.send_message(chat_id, text))
    worker.start()
    server = DropServer(cfg, bot.store, lambda chat_id, text: bot.tg.send_message(chat_id, text),
                        port=cfg.http_port)
    server.start()
    try:
        bot.start()
    except SystemExit:
        raise
    finally:
        worker.stop()
        server.stop()
        bot.store.close()
    log.info("останавливаюсь")
    return 0


if __name__ == "__main__":
    sys.exit(main())
