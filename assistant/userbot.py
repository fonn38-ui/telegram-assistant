"""Личный вход в Telegram (MTProto): чтение и отправка сообщений в ваших чатах.

Нужен, чтобы ассистент видел чаты, в которых вы состоите, и мог отвечать
в них от вашего имени. Работает через Telethon; если библиотека не
установлена или вход не выполнен - инструменты чатов просто недоступны.

ВНИМАНИЕ: это автоматизация личного аккаунта. Telegram может заблокировать
аккаунт за такое поведение. Используйте аккуратно: читать и отвечать -
да, спамить - нет.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
from pathlib import Path
from typing import Any

log = logging.getLogger("assistant.userbot")


class UserBotUnavailable(RuntimeError):
    """Личный вход не настроен."""


class UserBot:
    """Обёртка над Telethon с фоновым циклом событий."""

    def __init__(self, api_id: str, api_hash: str, session_path: str,
                 phone: str = "", proxy: dict | None = None):
        self.api_id = str(api_id or "").strip()
        self.api_hash = str(api_hash or "").strip()
        self.session_path = session_path
        self.phone = str(phone or "").strip()
        self.proxy = proxy
        self._client: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def configured(self) -> bool:
        return bool(self.api_id and self.api_hash)

    @property
    def session_exists(self) -> bool:
        base = Path(self.session_path)
        return base.exists() or Path(str(base) + ".session").exists()

    # -- внутреннее -----------------------------------------------------------

    def _run(self, coro):
        """Выполнить корутину в фоновом цикле и вернуть результат."""
        if self._loop is None:
            raise UserBotUnavailable("Telethon не запущен")
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout=90)

    def _ensure_loop(self) -> None:
        if self._loop is not None:
            return
        self._loop = asyncio.new_event_loop()

        def runner() -> None:
            asyncio.set_event_loop(self._loop)
            self._loop.run_forever()

        self._thread = threading.Thread(target=runner, name="userbot-loop", daemon=True)
        self._thread.start()

    def _telethon(self):
        try:
            from telethon import TelegramClient
        except ImportError as exc:  # pragma: no cover
            raise UserBotUnavailable(
                "Библиотека telethon не установлена. Добавьте telethon в requirements.txt."
            ) from exc
        return TelegramClient

    def _client_instance(self):
        if self._client is None:
            if not self.configured:
                raise UserBotUnavailable("Нужны api_id и api_hash (с my.telegram.org)")
            TelegramClient = self._telethon()
            Path(self.session_path).parent.mkdir(parents=True, exist_ok=True)
            self._client = TelegramClient(self.session_path, int(self.api_id), self.api_hash)
        return self._client

    # -- публичное ------------------------------------------------------------

    def start(self) -> None:
        """Поднять клиента (если сессия уже есть - вход происходит сразу)."""
        self._ensure_loop()

        async def _connect() -> None:
            client = self._client_instance()
            await client.connect()
            if not await client.is_user_authorized():
                raise UserBotUnavailable("Нужно войти: выполните вход командой /login")
            self._ready = True

        self._run(_connect())

    def request_code(self, phone: str) -> str:
        """Отправить код входа в Telegram и вернуть текст подсказки."""
        self._ensure_loop()
        phone = (phone or self.phone).strip()

        async def _send() -> str:
            client = self._client_instance()
            await client.connect()
            sent = await client.send_code_request(phone)
            self._phone = phone
            self._sent_code = sent
            return "Код отправлен в Telegram на " + phone

        return self._run(_send())

    def complete_login(self, code: str) -> str:
        """Завершить вход по коду из Telegram."""
        self._ensure_loop()

        async def _sign_in() -> str:
            client = self._client_instance()
            await client.connect()
            try:
                await client.sign_in(phone=self._phone, code=code.strip())
            except Exception as exc:  # noqa: BLE001
                message = str(exc)
                if "SESSION_PASSWORD_NEEDED" in message or "password" in message.lower():
                    raise UserBotUnavailable(
                        "Нужен пароль двухэтапной аутентификации. Пришлите его следующим сообщением."
                    ) from exc
                raise
            self._ready = True
            return "Готово, вход выполнен."

        return self._run(_sign_in())

    def sign_in_password(self, password: str) -> str:
        """Завершить вход паролем от двухэтапной аутентификации."""

        async def _sign_in() -> str:
            client = self._client_instance()
            await client.connect()
            await client.sign_in(password=password)
            self._ready = True
            return "Готово, вход выполнен."

        return self._run(_sign_in())

    def list_chats(self) -> list[dict[str, Any]]:
        """Список чатов: название, username, тип."""

        async def _list() -> list[dict[str, Any]]:
            client = self._client_instance()
            rows: list[dict[str, Any]] = []
            async for dialog in client.iter_dialogs(limit=100):
                rows.append({
                    "title": dialog.name or "",
                    "username": getattr(dialog.entity, "username", "") or "",
                    "type": "личный" if dialog.is_user else ("группа" if dialog.is_group else "канал"),
                    "unread": dialog.unread_count,
                })
            return rows

        return self._run(_list())

    def read_messages(self, chat: str, limit: int = 30) -> list[dict[str, Any]]:
        """Последние сообщения из чата."""

        async def _read() -> list[dict[str, Any]]:
            client = self._client_instance()
            entity = await client.get_entity(chat)
            rows: list[dict[str, Any]] = []
            async for message in client.iter_messages(entity, limit=limit):
                rows.append({
                    "date": message.date.strftime("%d.%m.%Y %H:%M") if message.date else "",
                    "from": self._display_name(message),
                    "text": (message.message or "")[:1500],
                    "out": bool(message.out),
                })
            return rows

        return self._run(_read())

    def send_message(self, chat: str, text: str) -> str:
        """Отправить сообщение в чат."""

        async def _send() -> str:
            client = self._client_instance()
            entity = await client.get_entity(chat)
            sent = await client.send_message(entity, text)
            return f"сообщение №{sent.id}"

        return self._run(_send())

    @staticmethod
    def _display_name(message: Any) -> str:
        sender = getattr(message, "sender", None)
        if sender is None:
            return "?"
        name = getattr(sender, "first_name", "") or getattr(sender, "title", "") or ""
        username = getattr(sender, "username", "") or ""
        if name and username:
            return f"{name} (@{username})"
        return name or (f"@{username}" if username else "?")


def from_env(cfg: Any) -> UserBot | None:
    """Собрать клиент из переменных окружения, если они заданы."""
    api_id = os.environ.get("TELEGRAM_API_ID", "")
    api_hash = os.environ.get("TELEGRAM_API_HASH", "")
    if not (api_id and api_hash):
        return None
    session = os.environ.get("TELEGRAM_SESSION", "/data/userbot")
    phone = os.environ.get("TELEGRAM_PHONE", "")
    return UserBot(api_id, api_hash, session, phone)
