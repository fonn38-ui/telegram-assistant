"""Распознавание голосовых сообщений.

Голосовое из Telegram - это файл .ogg. Чтобы понять, что в нём сказано,
нужен сервис распознавания речи. Подключается через переменные окружения:

  ASR_URL    - адрес сервиса, например https://api.groq.com/openai/v1/audio/transcriptions
  ASR_KEY    - ключ доступа (можно ASR_KEY_B64)
  ASR_MODEL  - модель, например whisper-large-v3-turbo

Формат запроса и ответа - как у OpenAI: файл в поле file, ответ в поле text.
Так работают Groq, OpenRouter, Together, Ollama, LM Studio и whisper.cpp.
Если сервис не задан, бот честно говорит, что голос пока не понимает.
"""
from __future__ import annotations

import json
import logging
import mimetypes
import os
import urllib.error
import urllib.request
import uuid
from typing import Any

log = logging.getLogger("assistant.asr")


class TranscribeError(RuntimeError):
    """Не удалось распознать речь."""


class Transcriber:
    """Клиент сервиса распознавания речи (OpenAI-совместимый формат)."""

    def __init__(self, url: str, key: str, model: str = "whisper-large-v3-turbo",
                 language: str = "ru", timeout: int = 180):
        self.url = url
        self.key = key
        self.model = model
        self.language = language
        self.timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @property
    def ready(self) -> bool:
        return bool(self.url and self.key)

    def _multipart(self, fields: dict[str, Any], path: str) -> tuple[bytes, str]:
        boundary = uuid.uuid4().hex
        parts: list[bytes] = []
        for key, value in fields.items():
            parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n".encode()
            )
        filename = os.path.basename(path) or "voice.ogg"
        ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        with open(path, "rb") as handle:
            content = handle.read()
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"{filename}\"\r\nContent-Type: {ctype}\r\n\r\n".encode()
        )
        parts.append(content)
        parts.append(f"\r\n--{boundary}--\r\n".encode())
        return b"".join(parts), f"multipart/form-data; boundary={boundary}"

    def transcribe(self, path: str) -> str:
        """Распознать речь в файле. Возвращает текст."""
        if not self.ready:
            raise TranscribeError("сервис распознавания речи не подключён")
        fields: dict[str, Any] = {"model": self.model, "response_format": "json"}
        if self.language:
            fields["language"] = self.language
        body, content_type = self._multipart(fields, path)
        request = urllib.request.Request(
            self.url, data=body, method="POST",
            headers={
                "Content-Type": content_type,
                "Authorization": f"Bearer {self.key}",
                "User-Agent": "telegram-assistant/1.0",
            },
        )
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:200]
            raise TranscribeError(f"сервис ответил ошибкой {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TranscribeError(f"не удалось связаться с сервисом распознавания: {exc}") from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise TranscribeError("сервис вернул неожиданный ответ") from exc
        text = (data.get("text") or data.get("transcription") or "").strip()
        if not text:
            raise TranscribeError("в голосовом сообщении не разобрали речь")
        return text
