"""Клиент Telegram Bot API на стандартной библиотеке.

Никаких внешних пакетов: бот должен запускаться в облаке одной командой и не
ломаться из-за pip. Поддерживает длинный опрос (long polling), отправку
документов, скачивание файлов и работу через прокси (нужно на машине из РФ).
"""
from __future__ import annotations

import io
import json
import mimetypes
import os
import time
import urllib.error
import urllib.request
import uuid
from typing import Any


class TelegramError(RuntimeError):
    """Ошибка Telegram API (сетевая, лимит или неверный запрос)."""


def _proxy_from_env(explicit: str = "") -> str:
    if explicit:
        return explicit
    for name in ("TELEGRAM_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


class Telegram:
    """Тонкая обёртка над Bot API."""

    def __init__(self, token: str, api_base: str = "https://api.telegram.org",
                 timeout: int = 60, proxy: str = ""):
        if not token:
            raise ValueError("не задан TELEGRAM_TOKEN")
        self.token = token
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout
        self._proxy = _proxy_from_env(proxy)
        handlers = []
        if self._proxy:
            handlers.append(urllib.request.ProxyHandler({"http": self._proxy, "https": self._proxy}))
        else:
            handlers.append(urllib.request.ProxyHandler({}))
        self._opener = urllib.request.build_opener(*handlers)

    # -- низкий уровень -------------------------------------------------------

    def _url(self, method: str) -> str:
        return f"{self.api_base}/bot{self.token}/{method}"

    @staticmethod
    def _multipart(fields: dict[str, Any], files: dict[str, tuple[str, bytes, str]]):
        """Собрать multipart/form-data вручную (stdlib без requests)."""
        boundary = uuid.uuid4().hex
        buf = io.BytesIO()
        for key, value in fields.items():
            if value is None:
                continue
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False)
            buf.write(f"--{boundary}\r\n".encode("utf-8"))
            buf.write(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8"))
            buf.write(str(value).encode("utf-8"))
            buf.write(b"\r\n")
        for key, (filename, content, ctype) in files.items():
            buf.write(f"--{boundary}\r\n".encode("utf-8"))
            buf.write(
                f'Content-Disposition: form-data; name="{key}"; filename="{filename}"\r\n'.encode("utf-8")
            )
            buf.write(f"Content-Type: {ctype}\r\n\r\n".encode("utf-8"))
            buf.write(content)
            buf.write(b"\r\n")
        buf.write(f"--{boundary}--\r\n".encode("utf-8"))
        return buf.getvalue(), {"Content-Type": f"multipart/form-data; boundary={boundary}"}

    def _call(self, method: str, payload: dict[str, Any] | None = None,
              files: dict[str, tuple[str, bytes, str]] | None = None,
              attempts: int = 3) -> Any:
        url = self._url(method)
        data = None
        headers = {"User-Agent": "telegram-assistant/1.0"}
        if files:
            data, extra = self._multipart(payload or {}, files)
            headers.update(extra)
        elif payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        method_http = "POST" if data is not None else "GET"
        last_error: Exception | None = None
        for attempt in range(attempts):
            request = urllib.request.Request(url, data=data, headers=headers, method=method_http)
            try:
                with self._opener.open(request, timeout=self.timeout + 30) as response:
                    raw = response.read().decode("utf-8", "replace")
                break
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", "replace")
                if exc.code == 429:
                    wait = 3
                    try:
                        wait = int(json.loads(raw).get("parameters", {}).get("retry_after", 3))
                    except Exception:
                        pass
                    time.sleep(min(wait, 30))
                    last_error = TelegramError(f"Telegram: слишком много запросов, ждём {wait} с")
                    continue
                raise TelegramError(f"Telegram {method}: HTTP {exc.code} — {raw[:300]}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
                time.sleep(1.5 * (attempt + 1))
        else:
            raise TelegramError(f"Telegram {method}: сеть недоступна ({last_error})")

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise TelegramError(f"Telegram {method}: непонятный ответ {raw[:200]}") from exc
        if not parsed.get("ok"):
            raise TelegramError(f"Telegram {method}: {parsed.get('description', 'ошибка')}")
        return parsed.get("result")

    # -- методы Bot API -------------------------------------------------------

    def get_me(self) -> dict[str, Any]:
        return self._call("getMe")

    def get_updates(self, offset: int, timeout: int = 45, limit: int = 20) -> list[dict[str, Any]]:
        result = self._call(
            "getUpdates",
            {"offset": offset, "timeout": timeout, "limit": limit,
             "allowed_updates": ["message", "callback_query", "edited_message"]},
            attempts=5,
        )
        return result or []

    def send_message(self, chat_id: Any, text: str, reply_markup: Any = None,
                     disable_preview: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": disable_preview,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self._call("sendMessage", payload)

    def send_document(self, chat_id: Any, path: str, caption: str = "",
                      filename: str = "", reply_markup: Any = None) -> dict[str, Any]:
        ctype = mimetypes.guess_type(filename or path)[0] or "application/octet-stream"
        with open(path, "rb") as handle:
            content = handle.read()
        payload: dict[str, Any] = {"chat_id": chat_id}
        if caption:
            payload["caption"] = caption
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self._call(
            "sendDocument",
            payload,
            {"document": (filename or os.path.basename(path), content, ctype)},
        )

    def send_photo(self, chat_id: Any, path: str, caption: str = "") -> dict[str, Any]:
        ctype = mimetypes.guess_type(path)[0] or "image/jpeg"
        with open(path, "rb") as handle:
            content = handle.read()
        payload: dict[str, Any] = {"chat_id": chat_id}
        if caption:
            payload["caption"] = caption
        return self._call("sendPhoto", payload, {"photo": (os.path.basename(path), content, ctype)})

    def download_file(self, file_path: str, dest: str) -> str:
        """Скачать файл Telegram на диск. Возвращает путь."""
        url = f"{self.api_base}/file/bot{self.token}/{file_path}"
        request = urllib.request.Request(url, headers={"User-Agent": "telegram-assistant/1.0"})
        try:
            with self._opener.open(request, timeout=self.timeout + 60) as response:
                content = response.read()
        except urllib.error.HTTPError as exc:
            raise TelegramError(f"скачивание файла: HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TelegramError(f"скачивание файла: {exc}") from exc
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        with open(dest, "wb") as handle:
            handle.write(content)
        return dest

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text[:200]
        try:
            self._call("answerCallbackQuery", payload, attempts=2)
        except TelegramError:
            pass

    def edit_message_text(self, chat_id: Any, message_id: int, text: str,
                          reply_markup: Any = None) -> None:
        payload: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id, "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            self._call("editMessageText", payload, attempts=2)
        except TelegramError:
            pass

    def delete_message(self, chat_id: Any, message_id: int) -> None:
        try:
            self._call("deleteMessage", {"chat_id": chat_id, "message_id": message_id}, attempts=2)
        except TelegramError:
            pass

    def set_my_commands(self, commands: list[dict[str, str]]) -> None:
        try:
            self._call("setMyCommands", {"commands": commands}, attempts=2)
        except TelegramError:
            pass
