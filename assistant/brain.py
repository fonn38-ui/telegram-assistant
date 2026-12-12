"""Мозг ассистента: диалог с языковой моделью и вызов инструментов.

Поддерживаются два формата API, оба бесплатные:
  * anthropic - MiniMax (agent.minimax.io/mavis/api/v1/llm/v1), заголовок x-api-key;
  * openai   - Amvera inference (inference.*.amvera.ru/v1), Authorization: Bearer.

Модель сама решает, какие инструменты вызвать. Агент выполняет их и
возвращает результат модели, пока та не даст готовый ответ.
"""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
from typing import Any, Callable

log = logging.getLogger("assistant.brain")

MAX_STEPS = 8

SYSTEM_PROMPT = (
    "Ты — личный рабочий помощник пользователя в Telegram. Ты умный, собранный, "
    "отвечаешь по-русски коротко и по делу.\n\n"
    "Твои возможности: почта (читать, искать, отправлять), заметки, напоминания, "
    "файлы, долговременная память, чтение и отправка сообщений в чатах Telegram, "
    "загрузка страниц из интернета.\n\n"
    "Правила:\n"
    "1. Если можно решить задачу инструментом - вызывай инструмент, не выдумывай данные.\n"
    "2. Адресата, тему, содержание письма и любые факты не придумывай: если данных нет, спроси.\n"
    "3. Письма отправляй только после явного подтверждения пользователя.\n"
    "4. Отвечай текстом для Telegram: без markdown-заголовков, списки - короткими строками.\n"
    "5. Если задача выполнена - скажи это прямо и коротко: что сделано, что дальше.\n"
    "6. Некоторые модели не умеют вызывать инструменты напрямую. Для них: чтобы вызвать "
    "инструмент, напиши ОДНУ строку вида [[tool:имя_инструмента {\"аргумент\": \"значение\"}]] "
    "и больше ничего. Список инструментов с аргументами - ниже.\n"
    "   Примеры:\n"
    "   - «запомни, что я люблю оливки» -> [[tool:remember {\"text\": \"пользователь любит оливки\"}]]\n"
    "   - «покажи непрочитанные» -> [[tool:mail_unread {\"limit\": 5}]]\n"
    "   - «найди письма про счёт» -> [[tool:mail_search {\"query\": \"счёт\"}]]\n"
    "   - «напомни через 30 минут про звонок» -> [[tool:set_reminder {\"when\": \"через 30 минут\", \"text\": \"про звонок\"}]]\n"
    "   - «запиши заметку» -> [[tool:note_add {\"text\": \"текст заметки\"}]]\n"
    "   Никогда не говори, что инструмент вызван, пока не вызвал его."
)

# Маркер вызова инструмента для моделей без нативных вызовов.
TOOL_MARKER = re.compile(r"\[\[\s*tool\s*:\s*([A-Za-z0-9_]+)\s*(\{.*?\})\s*\]\]", re.S)


class LLMError(RuntimeError):
    """Ошибка обращения к языковой модели."""


def tools_catalog(tools: list[dict[str, Any]]) -> str:
    """Короткий каталог инструментов: нужен моделям без нативных вызовов."""
    lines: list[str] = []
    for tool in tools:
        fn = tool.get("function") or tool
        name = fn.get("name", "")
        desc = (fn.get("description") or "").strip().replace("\n", " ")
        params = (fn.get("parameters") or {}).get("properties") or {}
        args = ", ".join(f"{key}" for key in params.keys())
        lines.append(f"- {name}: {desc} | аргументы: {args or 'нет'}")
    return "\n".join(lines)


def _proxy() -> str:
    for name in ("AI_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


def _opener() -> urllib.request.OpenerDirector:
    proxy = _proxy()
    if proxy:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Provider:
    """Общий интерфейс: текст + вызовы инструментов."""

    def complete(self, system: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]]) -> dict[str, Any]:
        raise NotImplementedError


class AnthropicProvider(Provider):
    """MiniMax через Mavis-шлюз (формат Anthropic)."""

    def __init__(self, base_url: str, api_key: str, model: str = "MiniMax-M3",
                 timeout: int = 180):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self._opener = _opener()

    def complete(self, system: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]]) -> dict[str, Any]:
        payload_messages: list[dict[str, Any]] = []
        for message in messages:
            role = message.get("role")
            if role == "user":
                payload_messages.append({"role": "user", "content": message.get("content", "")})
            elif role == "assistant":
                content: list[dict[str, Any]] = []
                text = message.get("content")
                if text:
                    content.append({"type": "text", "text": text})
                for call in message.get("tool_calls", []):
                    content.append({
                        "type": "tool_use",
                        "id": call["id"],
                        "name": call["name"],
                        "input": call.get("input", {}),
                    })
                payload_messages.append({"role": "assistant", "content": content})
            elif role == "tool":
                payload_messages.append({
                    "role": "user",
                    "content": [{
                        "type": "tool_result",
                        "tool_use_id": message.get("tool_call_id", ""),
                        "content": message.get("content", "")[:8000],
                    }],
                })
        body = {
            "model": self.model,
            "max_tokens": 4096,
            "system": system,
            "messages": payload_messages,
        }
        if tools:
            body["tools"] = [
                {"name": t["name"], "description": t.get("description", ""),
                 "input_schema": t.get("input_schema", {"type": "object", "properties": {}})}
                for t in tools
            ]
        request = urllib.request.Request(
            f"{self.base_url}/messages",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "content-type": "application/json",
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
                "user-agent": "telegram-assistant/1.0",
            },
            method="POST",
        )
        data = self._send(request)
        text_parts: list[str] = []
        calls: list[dict[str, Any]] = []
        for block in data.get("content", []):
            kind = block.get("type")
            if kind == "text":
                text_parts.append(block.get("text", ""))
            elif kind == "tool_use":
                calls.append({
                    "id": block.get("id", ""),
                    "name": block.get("name", ""),
                    "input": block.get("input", {}) or {},
                })
        return {"text": "\n".join(p for p in text_parts if p).strip(), "tool_calls": calls}

    def _send(self, request: urllib.request.Request) -> dict[str, Any]:
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise LLMError(f"модель ответила ошибкой {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise LLMError(f"не удалось связаться с моделью: {exc}") from exc
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LLMError("не удалось разобрать ответ модели") from exc


class OpenAIProvider(Provider):
    """Amvera inference и другие OpenAI-совместимые адреса."""

    def __init__(self, base_url: str, api_key: str, model: str = "gpt-5.5", timeout: int = 180):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self._opener = _opener()

    def complete(self, system: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]]) -> dict[str, Any]:
        payload_messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for message in messages:
            role = message.get("role")
            if role == "user":
                payload_messages.append({"role": "user", "content": message.get("content", "")})
            elif role == "assistant":
                entry: dict[str, Any] = {"role": "assistant", "content": message.get("content") or ""}
                calls = message.get("tool_calls", [])
                if calls:
                    entry["tool_calls"] = [{
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["name"],
                            "arguments": json.dumps(call.get("input", {}), ensure_ascii=False),
                        },
                    } for call in calls]
                payload_messages.append(entry)
            elif role == "tool":
                payload_messages.append({
                    "role": "tool",
                    "tool_call_id": message.get("tool_call_id", ""),
                    "content": message.get("content", "")[:8000],
                })
        body: dict[str, Any] = {
            "model": self.model,
            "messages": payload_messages,
            "max_tokens": 4096,
        }
        if tools:
            body["tools"] = [{
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": t.get("input_schema", {"type": "object", "properties": {}}),
                },
            } for t in tools]
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "content-type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
                "user-agent": "telegram-assistant/1.0",
            },
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise LLMError(f"модель ответила ошибкой {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise LLMError(f"не удалось связаться с моделью: {exc}") from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LLMError("не удалось разобрать ответ модели") from exc
        try:
            message = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError("пустой ответ модели") from exc
        calls: list[dict[str, Any]] = []
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            arguments = function.get("arguments") or "{}"
            try:
                parsed = json.loads(arguments)
            except json.JSONDecodeError:
                parsed = {}
            calls.append({
                "id": call.get("id", ""),
                "name": function.get("name", ""),
                "input": parsed,
            })
        return {"text": (message.get("content") or "").strip(), "tool_calls": calls}


def build_provider(cfg: Any) -> Provider | None:
    """Выбрать провайдера по настройкам окружения."""
    minimax_key = (os.environ.get("MINIMAX_API_KEY") or "").strip()
    if minimax_key:
        base = os.environ.get("MINIMAX_BASE_URL", "https://agent.minimax.io/mavis/api/v1/llm/v1")
        return AnthropicProvider(base, minimax_key, os.environ.get("MINIMAX_MODEL", "MiniMax-M3"))
    if cfg.ai_token:
        return OpenAIProvider(cfg.ai_base_url, cfg.ai_token, cfg.ai_model)
    return None


class Brain:
    """Агент: спрашивает модель, выполняет инструменты, возвращает ответ."""

    def __init__(self, provider: Provider | None, tools: list[dict[str, Any]],
                 runner: Callable[[str, dict[str, Any]], str], store: Any = None,
                 chat_id: str = "", memory_limit: int = 40):
        self.provider = provider
        self.tools = tools
        self.runner = runner
        self.store = store
        self.chat_id = chat_id
        self.memory_limit = memory_limit

    @property
    def ready(self) -> bool:
        return self.provider is not None

    def _memory_block(self) -> str:
        if self.store is None or not self.chat_id:
            return ""
        try:
            rows = self.store.list_memory(self.chat_id, limit=self.memory_limit)
        except Exception:  # noqa: BLE001
            return ""
        if not rows:
            return ""
        lines = [f"- {row['text']}" for row in reversed(rows)]
        return "Что уже известно о пользователе:\n" + "\n".join(lines)

    def answer(self, text: str) -> str:
        """Обработать реплику пользователя и вернуть ответ для Telegram."""
        if self.provider is None:
            return ("Мозги пока не подключены: нет ключа к языковой модели. "
                    "Остальные команды (/help, /notes, /files) работают.")
        system = SYSTEM_PROMPT
        catalog = tools_catalog(self.tools)
        if catalog:
            system = f"{system}\n\nИнструменты:\n{catalog}"
        memory = self._memory_block()
        if memory:
            system = f"{system}\n\n{memory}"
        messages: list[dict[str, Any]] = [{"role": "user", "content": text}]
        for step in range(MAX_STEPS):
            try:
                result = self.provider.complete(system, messages, self.tools)
            except LLMError as exc:
                return f"Модель не ответила: {exc}"
            calls = result.get("tool_calls") or []
            if not calls:
                answer = (result.get("text") or "").strip()
                marker = TOOL_MARKER.search(answer)
                if not marker:
                    return answer or "Готово."
                # Модель не умеет нативные вызовы - читаем вызов из текста.
                name = marker.group(1)
                try:
                    arguments = json.loads(marker.group(2))
                except json.JSONDecodeError:
                    arguments = {}
                try:
                    output = self.runner(name, arguments)
                except Exception as exc:  # noqa: BLE001
                    output = f"Ошибка инструмента {name}: {type(exc).__name__}: {exc}"
                log.info("инструмент (текст) %s -> %s", name, str(output)[:200])
                messages.append({"role": "assistant", "content": answer})
                messages.append({
                    "role": "user",
                    "content": f"Результат инструмента {name}: {str(output)[:4000]}",
                })
                continue
            messages.append({
                "role": "assistant",
                "content": result.get("text") or "",
                "tool_calls": calls,
            })
            for call in calls:
                try:
                    output = self.runner(call["name"], call.get("input", {}) or {})
                except Exception as exc:  # noqa: BLE001
                    output = f"Ошибка инструмента {call['name']}: {type(exc).__name__}: {exc}"
                log.info("инструмент %s -> %s", call["name"], str(output)[:200])
                messages.append({
                    "role": "tool",
                    "tool_call_id": call.get("id", ""),
                    "content": str(output)[:8000],
                })
        return "Слишком много шагов - задача не доведена до конца. Уточните, пожалуйста."
