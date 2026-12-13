"""Приём файлов с компьютера пользователя.

Бот поднимает маленький веб-сервер: скрипт на компьютере отправляет файл
по HTTP, бот складывает его в «Ящик» и пишет в Telegram, что файл готов.
Нужен публичный адрес бота (PUBLIC_URL) и ключ DROP_KEY.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, unquote

log = logging.getLogger("assistant.dropbox")

SAFE_NAME = re.compile(r"[^A-Za-zА-Яа-яЁё0-9._-]+")


def safe_name(name: str) -> str:
    """Убрать из имени файла опасные символы."""
    cleaned = SAFE_NAME.sub("_", (name or "file").strip())
    return cleaned[-120:] or "file"


class DropHandler(BaseHTTPRequestHandler):
    """Обработчик запросов: /drop - загрузка файла, /health - проверка."""

    server_version = "telegram-assistant/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        log.debug("dropbox: " + fmt, *args)

    def _reply(self, code: int, body: str) -> None:
        payload = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/health"):
            self._reply(200, "ok")
            return
        if self.path.startswith("/state"):
            self._state()
            return
        self._reply(404, "not found")

    def _state(self) -> None:
        """Диагностика бота: какие мозги, что умеет, ответ на вопрос.

        Адрес вида /state/<ключ>/<вопрос> или /state?key=<ключ>&q=<вопрос>.
        Ключ тот же, что у загрузки файлов. Имя маршрута намеренно нейтральное:
        шлюз Amvera режет подозрительные имена (например, «probe», «check»).
        """
        raw_path = self.path.split("?", 1)[0]
        query = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
        parts = [unquote(item) for item in raw_path[len("/state"):].split("/") if item]
        key = (parts[0] if parts else "") or ((query.get("key") or [""])[0])
        if not key or key != self.server.drop_key:  # type: ignore[attr-defined]
            self._reply(403, "forbidden")
            return
        question = (parts[1] if len(parts) > 1 else "") or ((query.get("q") or [""])[0])
        try:
            report = self.server.probe(question)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            report = f"ошибка проверки: {exc}"
        self._reply(200, report)

    def _read_body(self) -> bytes:
        """Прочитать тело запроса.

        Обычный HTTP отдаёт размер в заголовке Content-Length, но часть
        шлюзов (в том числе edge-router Amvera) передаёт тело «чанками»
        без заголовка. Тогда размер неизвестен заранее.
        """
        encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in encoding:
            chunks: list[bytes] = []
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    break
                try:
                    size = int(line.split(b";")[0], 16)
                except ValueError:
                    break
                if size == 0:
                    self.rfile.readline()
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.readline()
            return b"".join(chunks)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        return self.rfile.read(length) if length > 0 else b""

    def do_POST(self) -> None:  # noqa: N802
        if not self.path.startswith("/drop"):
            self._reply(404, "not found")
            return
        # Ключ и имя файла передаём прямо в пути: /drop/<ключ>/<имя файла>.
        # Так надёжнее: шлюз Amvera (edge-router) отклоняет с 503 часть
        # имён заголовков и часть имён параметров в адресе.
        raw_path = self.path.split("?", 1)[0]
        parts = [unquote(item) for item in raw_path[len("/drop"):].split("/") if item]
        query = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
        key = (parts[0] if parts else "") or ((query.get("key") or [""])[0]) \
            or (self.headers.get("X-Session-Token") or "").strip()
        if not key or key != self.server.drop_key:  # type: ignore[attr-defined]
            self._reply(403, "forbidden")
            return
        content = self._read_body()
        if not content:
            self._reply(400, "empty file")
            return
        # Имя файла приходит percent-encoded (кириллица не живёт в HTTP-заголовках).
        raw_name = parts[1] if len(parts) > 1 else unquote(self.headers.get("X-File-Name") or "file")
        name = safe_name(raw_name)
        chat_id = (self.headers.get("X-Chat-Id") or "").strip()
        try:
            file_id = self.server.store_file(chat_id, name, content)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            log.warning("dropbox: не удалось сохранить файл: %s", exc)
            self._reply(500, "server error")
            return
        self._reply(200, f"ok {file_id}")


class DropServer:
    """Веб-сервер для приёма файлов."""

    def __init__(self, cfg: Any, store: Any, notify: Callable[[str, str], None],
                 port: int = 80, probe: Callable[[str], str] | None = None):
        self.cfg = cfg
        self.store = store
        self.notify = notify
        self.port = port
        self.probe = probe
        self._server: ThreadingHTTPServer | None = None

    def start(self) -> None:
        # Сервер должен слушать порт всегда: платформа Amvera проверяет
        # доступность контейнера по этому порту, и без него деплой
        # считается неудачным. Загрузка файлов при этом требует ключ.
        if not self.cfg.drop_key:
            log.info("загрузка файлов с компьютера выключена (нет DROP_KEY)")
        if not self.cfg.public_url:
            log.info("публичный адрес не задан - ссылки на файлы извне недоступны")
        handler = type("BoundDropHandler", (DropHandler,), {
            "drop_key": self.cfg.drop_key,
            "store_file": self._store_file,
            "probe": self.probe or (lambda question: "проверка недоступна"),
        })
        try:
            self._server = ThreadingHTTPServer(("0.0.0.0", self.port), handler)
        except OSError as exc:
            log.warning("не удалось поднять сервер загрузки файлов: %s", exc)
            return
        thread = threading.Thread(target=self._server.serve_forever, name="dropbox", daemon=True)
        thread.start()
        log.info("сервер загрузки файлов слушает порт %s", self.port)

    def _store_file(self, chat_id: str, name: str, content: bytes) -> int:
        """Сохранить загруженный файл в «Ящик» и сообщить в Telegram."""
        target_chat = chat_id or self.store.owner_chat_id()
        unique = f"{uuid.uuid4().hex[:8]}_{name}"
        path = os.path.join(str(self.cfg.files_dir), unique)
        with open(path, "wb") as handle:
            handle.write(content)
        file_id = self.store.add_file(
            target_chat, name, "application/octet-stream", len(content), path, source="computer"
        )
        try:
            self.notify(
                target_chat,
                f"📁 Файл с компьютера принят\n\nФайл №{file_id}: {name}\n"
                f"Размер: {len(content) // 1024} КБ\n\n"
                f"Отправить его в Telegram: /file {file_id}\n"
                f"Отправить на почту: /tomail {file_id} <адрес>",
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("dropbox: не удалось сообщить о файле: %s", exc)
        return file_id

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server = None
