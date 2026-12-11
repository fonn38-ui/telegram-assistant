"""Спросить у ИИ.

Использует OpenAI-совместимый адрес Amvera (inference.*.amvera.ru), поэтому
доступ к модели бесплатный и работает из России. Если токен не задан -
функция честно отвечает, что не настроена, и не ломает бота.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

SYSTEM_PROMPT = (
    "Ты - рабочий помощник. Отвечай по-русски, кратко и по делу, "
    "без лишних слов. Технические термины объясняй простыми словами."
)


class AIError(RuntimeError):
    """Ошибка обращения к языковой модели."""


class AIClient:
    """Клиент чат-совместимого API."""

    def __init__(self, base_url: str, token: str, model: str = "gpt-4.1",
                 proxy: str = "", timeout: int = 90):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.model = model
        self.timeout = timeout
        self._proxy = proxy or ""
        handlers = []
        if self._proxy:
            handlers.append(urllib.request.ProxyHandler({"http": self._proxy, "https": self._proxy}))
        else:
            handlers.append(urllib.request.ProxyHandler({}))
        self._opener = urllib.request.build_opener(*handlers)

    @property
    def ready(self) -> bool:
        return bool(self.token and self.base_url)

    def ask(self, prompt: str, system: str = SYSTEM_PROMPT) -> str:
        if not self.ready:
            raise AIError("ИИ не настроен")
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.4,
            "max_tokens": 1200,
        }
        url = f"{self.base_url}/chat/completions"
        request = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
                "User-Agent": "telegram-assistant/1.0",
            },
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:200]
            raise AIError(f"модель ответила ошибкой {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise AIError(f"не удалось связаться с моделью: {exc}") from exc
        try:
            data = json.loads(raw)
            return (data["choices"][0]["message"]["content"] or "").strip()
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
            raise AIError("не удалось разобрать ответ модели") from exc
