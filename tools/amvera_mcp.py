"""Клиент Amvera MCP - управление облаком из командной строки.

Нужен, чтобы развернуть бота, задать секреты и посмотреть логи, не заходя
в личный кабинет руками.

Использование:
    python tools/amvera_mcp.py tools
    python tools/amvera_mcp.py call <имя-инструмента> '{"аргумент": "значение"}'
    python tools/amvera_mcp.py raw '{"jsonrpc": "2.0", ...}'

Токен берётся из файла (по умолчанию C:\\Users\\User\\Desktop\\amvera-token.txt)
или из переменной окружения AMVERA_TOKEN.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_TOKEN_FILE = r"C:\Users\User\Desktop\amvera-token.txt"
SECRETS_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "secrets.local.json")
MCP_HOSTS = [
    "https://openmcp.amvera.ru/mcp",
    "https://openmcp.msk1.amvera.ru/mcp",
    "https://openmcp.waw0.amvera.ru/mcp",
]


def read_token() -> str:
    env = (os.environ.get("AMVERA_TOKEN") or "").strip()
    if env:
        return env
    if os.path.exists(SECRETS_FILE):
        try:
            with open(SECRETS_FILE, "r", encoding="utf-8-sig") as handle:
                data = json.load(handle)
            token = (data.get("amvera_mcp_token") or "").strip()
            if token:
                return token
        except Exception:
            pass
    path = os.environ.get("AMVERA_TOKEN_FILE", DEFAULT_TOKEN_FILE)
    if not os.path.exists(path):
        print(f"ERROR: токен Amvera не найден (ищем в {SECRETS_FILE})", file=sys.stderr)
        sys.exit(2)
    with open(path, "r", encoding="utf-8-sig") as handle:
        return handle.read().strip()


def _parse_response(raw: str) -> dict:
    """Разобрать ответ: обычный JSON или поток SSE."""
    text = (raw or "").strip()
    if not text:
        raise RuntimeError("пустой ответ MCP")
    chunks: list[str] = []
    for line in text.splitlines():
        if line.startswith("data:"):
            chunks.append(line[5:].strip())
    if chunks:
        text = "".join(chunks)
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"не удалось разобрать ответ MCP: {text[:300]}") from exc


class AmveraMCP:
    """Минимальный клиент MCP по HTTP."""

    def __init__(self, token: str, host: str | None = None):
        self.token = token
        self.host = host or MCP_HOSTS[0]
        self._id = 0
        self._initialized = False
        self._session_id = ""

    def _headers(self, extra: dict | None = None) -> dict:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {self.token}",
            "User-Agent": "telegram-assistant-deploy/1.0",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if extra:
            headers.update(extra)
        return headers

    def _post(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        payload = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            payload["params"] = params
        request = urllib.request.Request(
            self.host,
            data=json.dumps(payload).encode("utf-8"),
            headers=self._headers(),
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                raw = response.read().decode("utf-8", "replace")
                session = response.headers.get("Mcp-Session-Id") or response.headers.get("mcp-session-id")
                if session:
                    self._session_id = session.strip()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            raise RuntimeError(f"MCP ответил ошибкой {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"не удалось связаться с {self.host}: {exc}") from exc
        data = _parse_response(raw)
        if "error" in data:
            raise RuntimeError(f"MCP ошибка: {data['error']}")
        return data.get("result", {})

    def _notify(self, method: str, params: dict | None = None) -> None:
        payload = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        request = urllib.request.Request(
            self.host,
            data=json.dumps(payload).encode("utf-8"),
            headers=self._headers(),
            method="POST",
        )
        try:
            urllib.request.urlopen(request, timeout=60).read()
        except Exception:  # noqa: BLE001 - уведомление не критично
            pass

    def initialize(self) -> dict:
        result = self._post("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "telegram-assistant-deploy", "version": "1.0"},
        })
        self._initialized = True
        self._notify("notifications/initialized")
        return result

    def tools(self) -> list[dict]:
        if not self._initialized:
            self.initialize()
        result = self._post("tools/list")
        return result.get("tools", [])

    def call(self, name: str, arguments: dict) -> dict:
        if not self._initialized:
            self.initialize()
        return self._post("tools/call", {"name": name, "arguments": arguments})


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    token = read_token()
    client = AmveraMCP(token)
    command = sys.argv[1].lower()

    if command == "tools":
        tools = client.tools()
        for tool in tools:
            description = (tool.get("description") or "").strip().splitlines()
            first = description[0] if description else ""
            print(f"- {tool.get('name')}: {first}")
            schema = tool.get("inputSchema") or {}
            properties = schema.get("properties") or {}
            if properties:
                required = set(schema.get("required") or [])
                for prop, spec in properties.items():
                    mark = "*" if prop in required else " "
                    kind = (spec or {}).get("type", "?")
                    print(f"    {mark}{prop} ({kind})")
        return 0

    if command == "call":
        if len(sys.argv) < 3:
            print("Нужно: call <имя-инструмента> <json>", file=sys.stderr)
            return 1
        arguments = json.loads(sys.argv[3]) if len(sys.argv) > 3 else {}
        result = client.call(sys.argv[2], arguments)
        for block in result.get("content", []):
            if block.get("type") == "text":
                print(block.get("text", ""))
        if not result.get("content"):
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if command == "raw":
        payload = json.loads(sys.argv[2])
        client._post(payload.get("method", ""), payload.get("params"))
        return 0

    print(f"Неизвестная команда: {command}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
