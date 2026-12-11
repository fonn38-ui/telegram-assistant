"""Инструменты ассистента: почта, заметки, память, напоминания, чаты, интернет.

Каждый инструмент описан схемой, которую модель видит, и функцией,
которая выполняется на самом деле.
"""
from __future__ import annotations

import html
import json
import logging
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from .config import Config
from .handlers import parse_when
from .mailbox import MailError, Mailbox
from .store import Store

log = logging.getLogger("assistant.tools")


@dataclass
class ToolContext:
    """Всё, чем могут пользоваться инструменты."""

    cfg: Config
    store: Store
    tg: Any
    mailbox_factory: Callable[[], Mailbox]
    userbot: Any = None
    chat_id: str = ""


# --- схемы инструментов -----------------------------------------------------

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "mail_unread",
        "description": "Показать непрочитанные письма и их количество.",
        "input_schema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "description": "Сколько писем показать (по умолчанию 5)"}},
        },
    },
    {
        "name": "mail_search",
        "description": "Найти письма по слову: по отправителю, теме или тексту.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Что искать"},
                "all_folders": {"type": "boolean", "description": "Искать во всех папках, а не только во входящих"},
                "limit": {"type": "integer"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "mail_read",
        "description": "Открыть письмо по номеру из результата поиска или списка.",
        "input_schema": {
            "type": "object",
            "properties": {
                "uid": {"type": "string", "description": "Номер письма (uid) из списка"},
                "folder": {"type": "string", "description": "Папка, если письмо не из входящих"},
            },
            "required": ["uid"],
        },
    },
    {
        "name": "mail_send",
        "description": "Отправить письмо. Вызывать только после подтверждения пользователя.",
        "input_schema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "Адресат"},
                "subject": {"type": "string"},
                "body": {"type": "string", "description": "Текст письма"},
                "file_ids": {"type": "array", "items": {"type": "integer"},
                             "description": "Номера файлов из «Ящика» для вложения"},
            },
            "required": ["to", "subject", "body"],
        },
    },
    {
        "name": "mail_sent",
        "description": "Показать последние отправленные письма (папка «Отправленные»).",
        "input_schema": {"type": "object", "properties": {"limit": {"type": "integer"}}},
    },
    {
        "name": "files_list",
        "description": "Показать файлы, сохранённые в «Ящике».",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "file_send",
        "description": "Прислать файл из «Ящика» в чат с пользователем.",
        "input_schema": {
            "type": "object",
            "properties": {"id": {"type": "integer", "description": "Номер файла"}},
            "required": ["id"],
        },
    },
    {
        "name": "note_add",
        "description": "Сохранить заметку.",
        "input_schema": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "Текст заметки"}},
            "required": ["text"],
        },
    },
    {
        "name": "note_list",
        "description": "Показать сохранённые заметки.",
        "input_schema": {"type": "object", "properties": {"limit": {"type": "integer"}}},
    },
    {
        "name": "remember",
        "description": "Запомнить важный факт о пользователе или его работе на будущее.",
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Факт, который нужно запомнить"},
                "kind": {"type": "string", "description": "fact, person, task - по желанию"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "recall",
        "description": "Найти в памяти сохранённые факты по слову.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "all": {"type": "boolean", "description": "Показать всё, что запомнено"},
            },
        },
    },
    {
        "name": "set_reminder",
        "description": "Поставить напоминание. Время словами: 'через 30 минут', 'завтра в 9:00', 'в 18:00'.",
        "input_schema": {
            "type": "object",
            "properties": {
                "when": {"type": "string", "description": "Когда напомнить"},
                "text": {"type": "string", "description": "Что напомнить"},
            },
            "required": ["when", "text"],
        },
    },
    {
        "name": "list_reminders",
        "description": "Показать активные напоминания.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "chat_list",
        "description": "Показать чаты Telegram пользователя (названия). Работает, когда подключён личный вход.",
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "Фильтр по названию чата"}},
        },
    },
    {
        "name": "chat_read",
        "description": "Прочитать последние сообщения в чате Telegram.",
        "input_schema": {
            "type": "object",
            "properties": {
                "chat": {"type": "string", "description": "Название или username чата"},
                "limit": {"type": "integer", "description": "Сколько сообщек (по умолчанию 30)"},
            },
            "required": ["chat"],
        },
    },
    {
        "name": "chat_send",
        "description": "Отправить сообщение в чат Telegram от имени пользователя.",
        "input_schema": {
            "type": "object",
            "properties": {
                "chat": {"type": "string", "description": "Название или username чата"},
                "text": {"type": "string", "description": "Текст сообщения"},
            },
            "required": ["chat", "text"],
        },
    },
    {
        "name": "fetch_url",
        "description": "Открыть страницу в интернете и вернуть её текст.",
        "input_schema": {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "Адрес страницы"}},
            "required": ["url"],
        },
    },
]


# --- реализации -------------------------------------------------------------

def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)[:6000]


def _mailbox(ctx: ToolContext) -> Mailbox:
    if not ctx.cfg.mail_ready:
        raise MailError("почта не подключена: нет пароля приложения")
    return ctx.mailbox_factory()


def tool_mail_unread(ctx: ToolContext, args: dict[str, Any]) -> str:
    limit = int(args.get("limit") or 5)
    box = _mailbox(ctx)
    count = box.unread_count()
    items = box.list_messages(limit=limit, unread_only=True)
    return _dump({"unread_count": count, "letters": items})


def tool_mail_search(ctx: ToolContext, args: dict[str, Any]) -> str:
    query = str(args.get("query") or "").strip()
    if not query:
        return "Нужно слово для поиска."
    limit = int(args.get("limit") or 15)
    items = _mailbox(ctx).search_messages(
        query, all_folders=bool(args.get("all_folders")), limit=limit
    )
    return _dump({"query": query, "found": len(items), "letters": items})


def tool_mail_read(ctx: ToolContext, args: dict[str, Any]) -> str:
    uid = str(args.get("uid") or "").strip()
    if not uid:
        return "Нужен номер письма."
    message = _mailbox(ctx).read_message(uid, args.get("folder"))
    attachments = message.pop("attachments", [])
    message["attachment_names"] = [
        {"name": a["name"], "size": a["size"]} for a in attachments
    ]
    return _dump(message)


def tool_mail_send(ctx: ToolContext, args: dict[str, Any]) -> str:
    to = str(args.get("to") or "").strip()
    subject = str(args.get("subject") or "").strip()
    body = str(args.get("body") or "")
    if not to:
        return "Нет адресата."
    attachments: list[str] = []
    for file_id in args.get("file_ids") or []:
        row = ctx.store.get_file(ctx.chat_id, int(file_id))
        if row:
            attachments.append(row["path"])
    result = _mailbox(ctx).send(to, subject, body, attachments)
    return _dump({
        "sent": True,
        "to": result["to"],
        "subject": result["subject"],
        "message_id": result["message_id"],
        "attachments": result.get("attachments", []),
        "copy_in_sent": result.get("sent_copy"),
        "copy_detail": result.get("sent_copy_detail"),
    })


def tool_mail_sent(ctx: ToolContext, args: dict[str, Any]) -> str:
    limit = int(args.get("limit") or 8)
    return _dump({"letters": _mailbox(ctx).sent_messages(limit=limit)})


def tool_files_list(ctx: ToolContext, args: dict[str, Any]) -> str:
    rows = ctx.store.list_files(ctx.chat_id, limit=50)
    return _dump({"files": [{
        "id": row["id"], "name": row["filename"], "size_kb": row["size"] // 1024,
        "source": row["source"],
    } for row in rows]})


def tool_file_send(ctx: ToolContext, args: dict[str, Any]) -> str:
    file_id = int(args.get("id") or 0)
    row = ctx.store.get_file(ctx.chat_id, file_id)
    if not row:
        return f"Файла №{file_id} нет в «Ящике»."
    ctx.tg.send_document(ctx.chat_id, row["path"], caption=f"Файл №{row['id']}: {row['filename']}")
    return f"Файл №{row['id']} ({row['filename']}) отправлен в чат."


def tool_note_add(ctx: ToolContext, args: dict[str, Any]) -> str:
    text = str(args.get("text") or "").strip()
    if not text:
        return "Пустая заметка."
    note_id = ctx.store.add_note(ctx.chat_id, text)
    return f"Заметка №{note_id} сохранена."


def tool_note_list(ctx: ToolContext, args: dict[str[str, Any]]) -> str:
    limit = int(args.get("limit") or 30)
    rows = ctx.store.list_notes(ctx.chat_id, limit=limit)
    return _dump({"notes": [{"id": row["id"], "text": row["text"]} for row in rows]})


def tool_remember(ctx: ToolContext, args: dict[str, Any]) -> str:
    text = str(args.get("text") or "").strip()
    if not text:
        return "Пустой факт."
    memory_id = ctx.store.add_memory(ctx.chat_id, text, str(args.get("kind") or "fact"))
    return f"Запомнил (№{memory_id}): {text}"


def tool_recall(ctx: ToolContext, args: dict[str, Any]) -> str:
    if args.get("all"):
        rows = ctx.store.list_memory(ctx.chat_id, limit=50)
    else:
        rows = ctx.store.search_memory(ctx.chat_id, str(args.get("query") or ""))
    return _dump({"remembered": [{"id": row["id"], "text": row["text"]} for row in rows]})


def tool_set_reminder(ctx: ToolContext, args: dict[str, Any]) -> str:
    when_text = str(args.get("when") or "").strip()
    text = str(args.get("text") or "").strip()
    if not when_text:
        return "Не сказано, когда напомнить."
    when, clean = parse_when(when_text)
    if when is None:
        return (f"Не понял время «{when_text}». Напишите так: 'через 30 минут', "
                "'завтра в 9:00' или 'в 18:00'.")
    reminder_id = ctx.store.add_reminder(ctx.chat_id, text or clean, when.timestamp())
    stamp = when.strftime("%d.%m.%Y %H:%M")
    return f"Напоминание №{reminder_id} на {stamp}: {text or clean}"


def tool_list_reminders(ctx: ToolContext, args: dict[str, Any]) -> str:
    from datetime import datetime, timedelta, timezone
    rows = ctx.store.list_reminders(ctx.chat_id, limit=30)
    msk = timezone(timedelta(hours=3))
    return _dump({"reminders": [{
        "id": row["id"],
        "when": datetime.fromtimestamp(row["due_at"], msk).strftime("%d.%m.%Y %H:%M"),
        "text": row["text"],
    } for row in rows]})


def _require_userbot(ctx: ToolContext) -> Any:
    if ctx.userbot is None:
        raise RuntimeError(
            "Личный вход в Telegram не подключён. Чтобы читать и писать в ваших чатах, "
            "нужен вход под вашим аккаунтом (api_id/api_hash и код из Telegram)."
        )
    return ctx.userbot


def tool_chat_list(ctx: ToolContext, args: dict[str, Any]) -> str:
    userbot = _require_userbot(ctx)
    query = str(args.get("query") or "").strip().lower()
    chats = userbot.list_chats()
    if query:
        chats = [c for c in chats if query in c["title"].lower() or query in c["username"].lower()]
    return _dump({"chats": chats[:60]})


def tool_chat_read(ctx: ToolContext, args: dict[str, Any]) -> str:
    userbot = _require_userbot(ctx)
    chat = str(args.get("chat") or "").strip()
    limit = int(args.get("limit") or 30)
    messages = userbot.read_messages(chat, limit=limit)
    return _dump({"chat": chat, "messages": messages})


def tool_chat_send(ctx: ToolContext, args: dict[str, Any]) -> str:
    userbot = _require_userbot(ctx)
    chat = str(args.get("chat") or "").strip()
    text = str(args.get("text") or "")
    result = userbot.send_message(chat, text)
    return f"Отправлено в «{chat}»: {result}"


def tool_fetch_url(ctx: ToolContext, args: dict[str, Any]) -> str:
    url = str(args.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    request = urllib.request.Request(url, headers={"User-Agent": "telegram-assistant/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            raw = response.read(400_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return f"Страница вернула ошибку {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return f"Не удалось открыть страницу: {exc}"
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", raw)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    return text[:6000] or "Страница пустая."


HANDLERS: dict[str, Callable[[ToolContext, dict[str, Any]], str]] = {
    "mail_unread": tool_mail_unread,
    "mail_search": tool_mail_search,
    "mail_read": tool_mail_read,
    "mail_send": tool_mail_send,
    "mail_sent": tool_mail_sent,
    "files_list": tool_files_list,
    "file_send": tool_file_send,
    "note_add": tool_note_add,
    "note_list": tool_note_list,
    "remember": tool_remember,
    "recall": tool_recall,
    "set_reminder": tool_set_reminder,
    "list_reminders": tool_list_reminders,
    "chat_list": tool_chat_list,
    "chat_read": tool_chat_read,
    "chat_send": tool_chat_send,
    "fetch_url": tool_fetch_url,
}


def run_tool(ctx: ToolContext, name: str, args: dict[str, Any]) -> str:
    """Выполнить инструмент и вернуть текст результата."""
    handler = HANDLERS.get(name)
    if handler is None:
        return f"Инструмент «{name}» неизвестен."
    try:
        return handler(ctx, args or {})
    except MailError as exc:
        return f"Почта: {exc}"
    except Exception as exc:  # noqa: BLE001
        log.warning("инструмент %s упал: %s", name, exc)
        return f"Инструмент «{name}» не сработал: {type(exc).__name__}: {exc}"
