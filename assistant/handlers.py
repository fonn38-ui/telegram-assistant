"""Обработка сообщений: команды, кнопки меню, пошаговые сценарии.

Всё общение с пользователем - на русском языке и без технических терминов.
"""
from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .config import Config
from .mailbox import MailError, Mailbox
from .store import Store

log = logging.getLogger("assistant.handlers")

MSK = timezone(timedelta(hours=3))

HELP_TEXT = (
    "Как со мной работать:\n\n"
    "📬 <b>Почта</b>\n"
    "/unread — сколько непрочитанных и что пришло\n"
    "/mail слово — поиск писем\n"
    "/read N — открыть письмо N\n"
    "/att N — прислать вложение письма N\n"
    "/send — отправить письмо (спроси адресата, тему, текст)\n"
    "/sent — что отправлено с копией в «Отправленные»\n\n"
    "📁 <b>Файлы</b>\n"
    "Пришлите файл - я сохраню его в «Ящик»\n"
    "/files — что лежит в «Ящике»\n"
    "/file N — прислать файл N из «Ящика»\n"
    "/tomail N адрес — отправить файл N на почту\n"
    "/del N — удалить файл N\n\n"
    "📝 <b>Заметки</b>\n"
    "/note текст — запомнить\n"
    "/notes — показать\n"
    "/delnote N — удалить\n\n"
    "⏰ <b>Напоминания</b>\n"
    "/remind через 30 минут текст\n"
    "/reminds — список\n"
    "/cancel N — отменить\n\n"
    "🤖 <b>Ещё</b>\n"
    "/ask вопрос — спросить ИИ\n"
    "/status — состояние помощника\n"
    "/help — эта справка"
)

WELCOME_TEXT = (
    "Здравствуйте! Я ваш рабочий помощник в Telegram.\n\n"
    "Умею читать и отправлять почту, хранить файлы и заметки, напоминать о важном "
    "и отвечать на вопросы.\n\n"
    "Нажмите кнопку ниже или напишите /help — подробная инструкция."
)

UNITS = {
    "m": 60, "min": 60, "мин": 60, "минут": 60, "минуты": 60, "минута": 60,
    "h": 3600, "ч": 3600, "час": 3600, "часа": 3600, "часов": 3600,
    "d": 86400, "д": 86400, "день": 86400, "дня": 86400, "дней": 86400,
    "w": 604800, "нед": 604800, "неделя": 604800, "недели": 604800,
}


def parse_when(text: str) -> tuple[datetime | None, str]:
    """Разобрать «через 30 минут», «в 18:00», «завтра в 9:00».

    Возвращает (момент времени без текста, остаток текста).
    """
    now = datetime.now(MSK)
    source = text.strip()

    tomorrow = "завтра" in source.lower()
    cleaned = re.sub(r"\bзавтра\b", " ", source, flags=re.IGNORECASE)

    match = re.search(r"\bв\s+(\d{1,2})[:.](\d{2})\b", cleaned, flags=re.IGNORECASE)
    if match:
        hour, minute = int(match.group(1)), int(match.group(2))
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if tomorrow or target <= now:
            target += timedelta(days=1)
        return target, (cleaned[:match.start()] + " " + cleaned[match.end():]).strip()

    match = re.search(r"(\d+)\s*(минут\w*|мин\w*|час\w*|ч\b|день\w*|дней\w*|дн\w*|недел\w*|нед\w*|m|h|d|w)",
                      cleaned, flags=re.IGNORECASE)
    if match:
        amount = int(match.group(1))
        unit = match.group(2).lower()
        seconds = UNITS.get(unit) or UNITS.get(unit[:2]) or 60
        target = now + timedelta(seconds=amount * seconds)
        rest = (cleaned[:match.start()] + " " + cleaned[match.end():]).strip()
        return target, re.sub(r"^через\s+", "", rest).strip(" ,.")

    if tomorrow:
        target = (now + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
        return target, cleaned.strip(" ,.")

    return None, source


def truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def parse_command(text: str) -> tuple[str, str]:
    """Разделить «/note купить хлеб» на ('/note', 'купить хлеб')."""
    stripped = (text or "").strip()
    if not stripped.startswith("/"):
        return "", ""
    head, _, rest = stripped.partition(" ")
    command = head.split("@")[0].lower()
    return command, rest.strip()


class Assistant:
    """Логика бота: что отвечать на сообщения пользователя."""

    def __init__(self, cfg: Config, tg: Any, store: Store,
                 ai: Any = None, mailbox_factory: Callable[[], Mailbox] | None = None):
        self.cfg = cfg
        self.tg = tg
        self.store = store
        self.ai = ai
        self._mailbox_factory = mailbox_factory
        self.started_at = time.time()

    # -- служебное ------------------------------------------------------------

    @property
    def mailbox(self) -> Mailbox:
        if self._mailbox_factory is None:
            raise MailError("почта не настроена")
        return self._mailbox_factory()

    def _reply(self, chat_id: Any, text: str, markup: Any = None) -> None:
        try:
            self.tg.send_message(chat_id, text, reply_markup=markup)
        except Exception as exc:  # noqa: BLE001
            log.warning("не удалось отправить сообщение: %s", exc)

    def _menu(self) -> dict[str, Any]:
        return {"inline_keyboard": [
            [{"text": "📬 Почта", "callback_data": "mail:unread"},
             {"text": "📁 Файлы", "callback_data": "files:list"}],
            [{"text": "📝 Заметки", "callback_data": "notes:list"},
             {"text": "⏰ Напоминания", "callback_data": "rem:list"}],
            [{"text": "🤖 Спросить", "callback_data": "ai:ask"},
             {"text": "ℹ️ Статус", "callback_data": "status:show"}],
        ]}

    def _back(self) -> dict[str, Any]:
        return {"inline_keyboard": [[{"text": "◀️ Меню", "callback_data": "menu:show"}]]}

    def _owner(self) -> str:
        return self.cfg.owner_chat_id or self.store.owner_chat_id()

    def _allowed(self, chat_id: Any) -> bool:
        owner = self._owner()
        if not owner:
            # первый, кто начал разговор, становится владельцем
            self.store.set_owner_chat_id(str(chat_id))
            self.cfg.owner_chat_id = str(chat_id)
            return True
        return str(chat_id) == str(owner)

    # -- вход -----------------------------------------------------------------

    def handle_update(self, update: dict[str, Any]) -> None:
        if "callback_query" in update:
            self._handle_callback(update["callback_query"])
            return
        message = update.get("message") or update.get("edited_message")
        if not message:
            return
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        if chat_id is None:
            return
        if not self._allowed(chat_id):
            self._reply(chat_id, "Этот помощник работает только с одним владельцем. Если это вы - "
                                 "напишите /start ещё раз в личном чате с ботом.")
            return
        try:
            self._handle_message(message, chat_id)
        except Exception as exc:  # noqa: BLE001
            log.exception("ошибка обработки сообщения")
            self._reply(chat_id, f"Что-то пошло не так: {truncate(str(exc), 300)}\n\nПопробуйте ещё раз или "
                                 f"напишите /help.")

    def _handle_message(self, message: dict[str, Any], chat_id: Any) -> None:
        text = (message.get("text") or "").strip()
        document = message.get("document")
        photo = message.get("photo")
        audio = message.get("audio") or message.get("voice")

        if document or photo or audio:
            self._save_attachment(message, chat_id, document, photo, audio)
            return

        if not text:
            return

        command, args = parse_command(text)
        if command:
            self._run_command(command, args, chat_id, message)
            return

        draft = self.store.get_draft(str(chat_id))
        if draft:
            self._continue_draft(draft[0], draft[1], text, chat_id)
            return

        # обычный текст сохраняем как заметку - быстро и без лишних вопросов
        note_id = self.store.add_note(str(chat_id), text)
        self._reply(chat_id, f"📝 Сохранил как заметку №{note_id}.\n\nВсе заметки: /notes")

    def _run_command(self, command: str, args: str, chat_id: Any, message: dict[str, Any]) -> None:
        if command in ("/start", "/help", "/menu", "/about"):
            if command == "/start":
                self._reply(chat_id, WELCOME_TEXT, self._menu())
            elif command == "/help":
                self._reply(chat_id, HELP_TEXT, self._back())
            else:
                self._reply(chat_id, WELCOME_TEXT, self._menu())
            return

        if command == "/status":
            self._cmd_status(chat_id)
            return

        if command == "/unread":
            self._cmd_unread(chat_id)
            return

        if command == "/mail":
            self._cmd_mail(args, chat_id)
            return

        if command == "/read":
            self._cmd_read(args, chat_id)
            return

        if command == "/att":
            self._cmd_attach(args, chat_id)
            return

        if command == "/send":
            self._cmd_send(args, chat_id)
            return

        if command == "/sent":
            self._cmd_sent(chat_id)
            return

        if command == "/files":
            self._cmd_files(chat_id)
            return

        if command == "/file":
            self._cmd_file(args, chat_id)
            return

        if command == "/del":
            self._cmd_del_file(args, chat_id)
            return

        if command == "/tomail":
            self._cmd_tomail(args, chat_id)
            return

        if command == "/note":
            self._cmd_note(args, chat_id)
            return

        if command == "/notes":
            self._cmd_notes(chat_id)
            return

        if command == "/delnote":
            self._cmd_delnote(args, chat_id)
            return

        if command == "/remind":
            self._cmd_remind(args, chat_id)
            return

        if command == "/reminds":
            self._cmd_reminds(chat_id)
            return

        if command == "/cancel":
            self._cmd_cancel(args, chat_id)
            return

        if command == "/ask":
            self._cmd_ask(args, chat_id)
            return

        self._reply(chat_id, f"Не знаю команду {command}.\n\nПосмотрите /help — там всё, что я умею.")

    # -- кнопки ---------------------------------------------------------------

    def _handle_callback(self, query: dict[str, Any]) -> None:
        chat_id = (query.get("message") or {}).get("chat", {}).get("id")
        data = query.get("data") or ""
        callback_id = query.get("id") or ""
        if chat_id is None:
            return
        if not self._allowed(chat_id):
            self.tg.answer_callback(callback_id, "не для этого чата")
            return
        try:
            self._run_callback(data, chat_id)
        except Exception as exc:  # noqa: BLE001
            log.exception("ошибка обработки кнопки")
            self._reply(chat_id, f"Не получилось: {truncate(str(exc), 200)}")
        finally:
            self.tg.answer_callback(callback_id)

    def _run_callback(self, data: str, chat_id: Any) -> None:
        parts = data.split(":")
        action = parts[0]
        if action == "menu":
            self._reply(chat_id, WELCOME_TEXT, self._menu())
        elif action == "mail":
            self._cmd_unread(chat_id)
        elif action == "files":
            self._cmd_files(chat_id)
        elif action == "notes":
            self._cmd_notes(chat_id)
        elif action == "rem":
            self._cmd_reminds(chat_id)
        elif action == "status":
            self._cmd_status(chat_id)
        elif action == "ai":
            self._reply(chat_id, "Напишите вопрос обычным сообщением - я отвечу.\n\n"
                                 "Например: «Напиши короткое письмо клиенту про задержку сметы».")
        elif action == "att":
            uid = parts[1] if len(parts) > 1 else ""
            index = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
            self._send_attachment(uid, index, chat_id)
        elif action == "reply":
            address = parts[1] if len(parts) > 1 else ""
            self.store.save_draft(str(chat_id), "to", {"to": address})
            self._reply(chat_id, f"Отвечаю на {address}. Введите тему письма.")
        elif action == "cancel":
            self.store.clear_draft(str(chat_id))
            self._reply(chat_id, "Отменил.", self._back())

    # -- почта ----------------------------------------------------------------

    def _mail_guard(self, chat_id: Any) -> bool:
        if not self.cfg.mail_ready:
            self._reply(chat_id, "Почта пока не подключена: не задан пароль приложения Mail.ru.\n\n"
                                 "Как только пароль появится в настройках, всё заработает само.")
            return False
        return True

    def _cmd_status(self, chat_id: Any) -> None:
        uptime = int(time.time() - self.started_at)
        hours, minutes = divmod(uptime // 60, 60)
        days, hours = divmod(hours, 24)
        stats = self.store.stats(str(chat_id))
        parts = [
            "ℹ️ <b>Состояние помощника</b>\n",
            f"Работаю: {days} д {hours} ч {minutes} мин",
            f"Заметок: {stats['notes']}   Напоминаний: {stats['reminders']}   Файлов: {stats['files']}",
            f"Почта: {'подключена' if self.cfg.mail_ready else 'не подключена'}",
            f"ИИ: {'подключён' if (self.ai is not None and self.ai.ready) else 'не подключён'}",
        ]
        if self.cfg.public_url:
            parts.append(f"Загрузка файлов с компьютера: включена ({self.cfg.public_url}/drop)")
        self._reply(chat_id, "\n".join(parts), self._back())

    def _cmd_unread(self, chat_id: Any) -> None:
        if not self._mail_guard(chat_id):
            return
        try:
            count = self.mailbox.unread_count()
            items = self.mailbox.list_messages(limit=5, unread_only=True)
        except MailError as exc:
            self._reply(chat_id, f"Не получилось забрать почту: {exc}")
            return
        if not items:
            self._reply(chat_id, f"Непрочитанных писем: {count}. Новых нет.", self._back())
            return
        self.store.save_list(str(chat_id), "mail", items)
        lines = [f"📬 Непрочитанных писем: {count}. Последние:", ""]
        for index, item in enumerate(items, start=1):
            lines.append(self._mail_line(index, item))
        lines.append("")
        lines.append("Открыть: /read N   Вложение: /att N")
        self._reply(chat_id, "\n".join(lines), self._back())

    def _mail_line(self, index: int, item: dict[str, Any]) -> str:
        sender = truncate(item.get("from", ""), 34)
        subject = truncate(item.get("subject", ""), 46)
        marks = []
        if item.get("attachments"):
            marks.append(f"📎{item['attachments']}")
        if item.get("unread"):
            marks.append("•")
        tail = (" " + " ".join(marks)) if marks else ""
        date = item.get("date", "")
        return f"{index}. {sender} — {subject}\n    {date}{tail}"

    def _cmd_mail(self, args: str, chat_id: Any) -> None:
        if not self._mail_guard(chat_id):
            return
        query = args.strip()
        all_folders = False
        if not query:
            self._reply(chat_id, "Напишите, что искать: /mail смета\n"
                                 "Или по всем папкам: /mail все смета")
            return
        lowered = query.lower()
        if lowered.startswith("все "):
            all_folders = True
            query = query[4:].strip()
        elif lowered.startswith("по всем "):
            all_folders = True
            query = query[7:].strip()
        try:
            items = self.mailbox.search_messages(query, all_folders=all_folders, limit=15)
        except MailError as exc:
            self._reply(chat_id, f"Не получилось искать: {exc}")
            return
        if not items:
            self._reply(chat_id, f"По запросу «{query}» писем не нашлось.", self._back())
            return
        self.store.save_list(str(chat_id), "mail", items)
        lines = [f"🔍 Нашлось писем: {len(items)}", ""]
        for index, item in enumerate(items, start=1):
            lines.append(self._mail_line(index, item))
        lines.append("")
        lines.append("Открыть: /read N   Вложение: /att N")
        self._reply(chat_id, "\n".join(lines), self._back())

    def _letter_by_index(self, chat_id: Any, index: int) -> dict[str, Any] | None:
        items = self.store.get_list(str(chat_id), "mail")
        if not items or index < 1 or index > len(items):
            return None
        return items[index - 1]

    def _cmd_read(self, args: str, chat_id: Any) -> None:
        index = int(args) if args.strip().isdigit() else 0
        if not index:
            self._reply(chat_id, "Укажите номер письма: /read 1")
            return
        letter = self._letter_by_index(chat_id, index)
        if not letter:
            self._reply(chat_id, "Не помню такого письма. Покажите список заново: /unread")
            return
        try:
            message = self.mailbox.read_message(letter["uid"], letter.get("folder"))
        except MailError as exc:
            self._reply(chat_id, f"Не получилось открыть письмо: {exc}")
            return
        body = truncate(message.get("body", ""), 2500) or "(без текста)"
        text = (
            f"✉️ <b>{truncate(message.get('subject', ''), 120)}</b>\n"
            f"От: {truncate(message.get('from', ''), 80)}\n"
            f"Кому: {truncate(message.get('to', ''), 80)}\n"
            f"Когда: {message.get('date', '')}\n\n"
            f"{body}"
        )
        markup = {"inline_keyboard": []}
        for number, attachment in enumerate(message.get("attachments", []), start=1):
            markup["inline_keyboard"].append([{
                "text": f"📎 {truncate(attachment['name'], 30)} ({attachment['size'] // 1024} КБ)",
                "callback_data": f"att:{message['uid']}:{number - 1}",
            }])
        markup["inline_keyboard"].append([
            {"text": "✉️ Ответить", "callback_data": f"reply:{truncate(message.get('from', ''), 40)}"},
            {"text": "◀️ Меню", "callback_data": "menu:show"},
        ])
        self._reply(chat_id, text, markup)

    def _cmd_attach(self, args: str, chat_id: Any) -> None:
        index = int(args) if args.strip().isdigit() else 0
        if not index:
            self._reply(chat_id, "Укажите номер письма: /att 1")
            return
        letter = self._letter_by_index(chat_id, index)
        if not letter:
            self._reply(chat_id, "Не помню такого письма. Покажите список заново: /unread")
            return
        self._send_attachment(letter["uid"], 0, chat_id)

    def _send_attachment(self, uid: str, index: int, chat_id: Any) -> None:
        try:
            message = self.mailbox.read_message(uid, None)
        except MailError as exc:
            self._reply(chat_id, f"Не получилось забрать вложение: {exc}")
            return
        attachments = message.get("attachments", [])
        if not attachments:
            self._reply(chat_id, "В этом письме нет вложений.")
            return
        if index >= len(attachments):
            index = 0
        attachment = attachments[index]
        path = os.path.join(str(self.cfg.files_dir), f"mail_{uid}_{index}_{attachment['name']}")
        try:
            with open(path, "wb") as handle:
                handle.write(attachment["data"])
        except OSError as exc:
            self._reply(chat_id, f"Не удалось сохранить вложение: {exc}")
            return
        try:
            self.tg.send_document(chat_id, path, caption=f"Вложение из письма «{truncate(message.get('subject', ''), 60)}»")
            self._reply(chat_id, "Готово. Файл можно переслать или отправить на почту: /tomail <N> <адрес>")
        except Exception as exc:  # noqa: BLE001
            self._reply(chat_id, f"Не удалось прислать файл: {exc}")

    def _cmd_sent(self, chat_id: Any) -> None:
        if not self._mail_guard(chat_id):
            return
        try:
            items = self.mailbox.sent_messages(limit=8)
        except MailError as exc:
            self._reply(chat_id, f"Не получилось открыть «Отправленные»: {exc}")
            return
        if not items:
            self._reply(chat_id, "В папке «Отправленные» писем не нашлось.", self._back())
            return
        lines = ["📤 Отправленные (копии из папки «Отправленные»)", ""]
        for index, item in enumerate(items, start=1):
            lines.append(self._mail_line(index, item))
        self._reply(chat_id, "\n".join(lines), self._back())

    # -- отправка письма ------------------------------------------------------

    def _cmd_send(self, args: str, chat_id: Any) -> None:
        if not self._mail_guard(chat_id):
            return
        quick = args.strip()
        if quick:
            parts = [p.strip() for p in quick.split("|")]
            if len(parts) >= 3:
                self._finish_send(parts[0], parts[1], parts[2], [], chat_id)
                return
            if len(parts) == 2:
                self.store.save_draft(str(chat_id), "body", {"to": parts[0], "subject": parts[1]})
                self._reply(chat_id, "Введите текст письма (или «-» — без текста).")
                return
            self.store.save_draft(str(chat_id), "subject", {"to": parts[0]})
            self._reply(chat_id, "Введите тему письма.")
            return
        self.store.save_draft(str(chat_id), "to", {})
        self._reply(chat_id, "Кому пишем? Напишите адрес почты.")

    def _continue_draft(self, step: str, data: dict[str, Any], text: str, chat_id: Any) -> None:
        if text.lower() in ("отмена", "стоп", "хватит"):
            self.store.clear_draft(str(chat_id))
            self._reply(chat_id, "Отменил, письмо не отправлено.", self._back())
            return
        if step == "to":
            data["to"] = text
            self.store.save_draft(str(chat_id), "subject", data)
            self._reply(chat_id, "Тема письма?")
            return
        if step == "subject":
            data["subject"] = text
            self.store.save_draft(str(chat_id), "body", data)
            self._reply(chat_id, "Текст письма? Если текста не нужно - напишите «-».")
            return
        if step == "body":
            data["body"] = "" if text == "-" else text
            data.setdefault("attachments", [])
            self.store.save_draft(str(chat_id), "attach", data)
            self._reply(chat_id, "Вложить файл? Пришлите файл, номер файла из «Ящика» (/files), "
                                 "или напишите «нет».")
            return
        if step == "attach":
            if text.lower() in ("нет", "-", "без", "нет файла"):
                self.store.save_draft(str(chat_id), "confirm", data)
                self._confirm_text(data, chat_id)
                return
            if text.isdigit():
                file_row = self.store.get_file(str(chat_id), int(text))
                if file_row:
                    data.setdefault("attachments", []).append(file_row["path"])
                    self.store.save_draft(str(chat_id), "attach", data)
                    self._reply(chat_id, f"Файл «{file_row['filename']}» прикреплён. Ещё один - пришлите, "
                                         f"или напишите «нет».")
                    return
            self._reply(chat_id, "Не понял. Пришлите файл или номер файла из «Ящика», либо напишите «нет».")
            return
        if step == "confirm":
            if text.lower() in ("да", "отправить", "отправляй", "давай"):
                self._finish_send(data.get("to", ""), data.get("subject", ""),
                                  data.get("body", ""), data.get("attachments", []), chat_id)
                return
            if text.lower() in ("нет", "отмена", "стоп"):
                self.store.clear_draft(str(chat_id))
                self._reply(chat_id, "Отменил, письмо не отправлено.", self._back())
                return
            self._reply(chat_id, "Отправить письмо? Напишите «да» или «нет».")
            return

    def _confirm_text(self, data: dict[str, Any], chat_id: Any) -> None:
        attachments = data.get("attachments", [])
        names = [os.path.basename(p) for p in attachments]
        text = (
            "✉️ <b>Проверьте письмо</b>\n\n"
            f"Кому: {data.get('to', '')}\n"
            f"Тема: {data.get('subject', '')}\n"
            f"Текст: {truncate(data.get('body', ''), 600) or '(без текста)'}\n"
            f"Вложения: {', '.join(names) if names else 'нет'}\n\n"
            "Отправить? Напишите «да» или «нет»."
        )
        self._reply(chat_id, text)

    def _finish_send(self, to: str, subject: str, body: str,
                     attachments: list[str], chat_id: Any) -> None:
        self.store.clear_draft(str(chat_id))
        if not to:
            self._reply(chat_id, "Не указан адресат — письмо не отправлено.")
            return
        try:
            result = self.mailbox.send(to, subject, body, attachments)
        except MailError as exc:
            self._reply(chat_id, f"Письмо не ушло: {exc}")
            return
        files = ", ".join(result.get("attachments", [])) or "без вложений"
        copy = result.get("sent_copy")
        copy_text = (f"Копия в «Отправленные»: {result.get('sent_copy_detail')}"
                     if copy else "⚠️ Копия в «Отправленные» не легла — скажу как добавить.")
        self._reply(
            chat_id,
            f"✅ Письмо отправлено\n\n"
            f"Кому: {result.get('to')}\n"
            f"Тема: {result.get('subject')}\n"
            f"Вложения: {files}\n"
            f"{copy_text}\n\n"
            f"Проверить папку: /sent",
            self._back(),
        )

    # -- файлы ----------------------------------------------------------------

    def _save_attachment(self, message: dict[str, Any], chat_id: Any,
                         document: Any, photo: Any, audio: Any) -> None:
        """Сохранить присланный файл в «Ящик»."""
        file_id = None
        try:
            if document:
                file_id = self.tg.download_file(document["file_id"], self._temp_path(document))
            elif photo:
                biggest = max(photo, key=lambda p: p.get("file_size", 0))
                file_id = self.tg.download_file(biggest["file_id"], self._temp_path(biggest, ".jpg"))
            elif audio:
                file_id = self.tg.download_file(audio["file_id"], self._temp_path(audio, ".ogg"))
        except Exception as exc:  # noqa: BLE001
            self._reply(chat_id, f"Не удалось получить файл: {exc}")
            return
        if not file_id:
            self._reply(chat_id, "Этот тип вложения я пока не умею сохранять.")
            return
        name = self._display_name(message, document, photo, audio)
        size = os.path.getsize(file_id) if os.path.exists(file_id) else 0
        new_id = self.store.add_file(str(chat_id), name, "", size, file_id, source="telegram")
        self._reply(chat_id, f"📁 Сохранил в «Ящик» как файл №{new_id}\n\n"
                             f"Прислать: /file {new_id}\n"
                             f"Отправить на почту: /tomail {new_id} <адрес>")

    def _temp_path(self, part: dict[str, Any], suffix: str = "") -> str:
        name = part.get("file_name") or (part.get("file_id", "") + suffix)
        safe = re.sub(r"[^A-Za-zА-Яа-яЁё0-9._-]+", "_", name)[:100]
        return os.path.join(str(self.cfg.files_dir), f"tg_{safe}")

    @staticmethod
    def _display_name(message: dict[str, Any], document: Any, photo: Any, audio: Any) -> str:
        if document:
            return document.get("file_name") or "документ"
        if photo:
            return "фото.jpg"
        if audio:
            return audio.get("file_name") or "голосовое.ogg"
        return "файл"

    def _cmd_files(self, chat_id: Any) -> None:
        rows = self.store.list_files(str(chat_id), limit=50)
        if not rows:
            self._reply(chat_id, "📁 «Ящик» пуст. Пришлите мне файл - я его сохраню.", self._back())
            return
        lines = ["📁 Что лежит в «Ящике»", ""]
        for row in rows:
            size = row["size"] // 1024
            source = "с компьютера" if row["source"] == "computer" else "из Telegram"
            lines.append(f"{row['id']}. {truncate(row['filename'], 50)} ({size} КБ, {source})")
        lines.append("")
        lines.append("Прислать: /file N   На почту: /tomail N <адрес>   Удалить: /del N")
        self._reply(chat_id, "\n".join(lines), self._back())

    def _cmd_file(self, args: str, chat_id: Any) -> None:
        if not args.strip().isdigit():
            self._reply(chat_id, "Укажите номер файла: /file 1")
            return
        row = self.store.get_file(str(chat_id), int(args.strip()))
        if not row:
            self._reply(chat_id, "Такого файла нет. Список: /files")
            return
        try:
            self.tg.send_document(chat_id, row["path"], caption=f"Файл №{row['id']}: {row['filename']}")
        except Exception as exc:  # noqa: BLE001
            self._reply(chat_id, f"Не удалось прислать файл: {exc}")

    def _cmd_del_file(self, args: str, chat_id: Any) -> None:
        if not args.strip().isdigit():
            self._reply(chat_id, "Укажите номер файла: /del 1")
            return
        row = self.store.delete_file(str(chat_id), int(args.strip()))
        if not row:
            self._reply(chat_id, "Такого файла нет. Список: /files")
            return
        try:
            if os.path.exists(row["path"]):
                os.remove(row["path"])
        except OSError:
            pass
        self._reply(chat_id, f"🗑 Файл №{row['id']} удалён.", self._back())

    def _cmd_tomail(self, args: str, chat_id: Any) -> None:
        if not self._mail_guard(chat_id):
            return
        parts = args.strip().split(None, 1)
        if len(parts) < 2 or not parts[0].isdigit():
            self._reply(chat_id, "Напишите так: /tomail 1 ivanov@example.ru")
            return
        file_id = int(parts[0])
        address = parts[1].strip()
        row = self.store.get_file(str(chat_id), file_id)
        if not row:
            self._reply(chat_id, "Такого файла нет. Список: /files")
            return
        try:
            result = self.mailbox.send(address, f"Файл: {row['filename']}",
                                      "Файл во вложении.", [row["path"]])
        except MailError as exc:
            self._reply(chat_id, f"Не удалось отправить: {exc}")
            return
        copy = "Копия в «Отправленные» легла" if result.get("sent_copy") else "⚠️ Копия не легла"
        self._reply(chat_id, f"✅ Файл отправлен на {address}\n\n{copy}\nПроверить: /sent", self._back())

    # -- заметки --------------------------------------------------------------

    def _cmd_note(self, args: str, chat_id: Any) -> None:
        if not args.strip():
            self._reply(chat_id, "Что запомнить? Напишите: /note купить хлеб")
            return
        note_id = self.store.add_note(str(chat_id), args.strip())
        self._reply(chat_id, f"📝 Заметка №{note_id} сохранена.", self._back())

    def _cmd_notes(self, chat_id: Any) -> None:
        rows = self.store.list_notes(str(chat_id), limit=30)
        if not rows:
            self._reply(chat_id, "📝 Заметок пока нет. Добавить: /note текст", self._back())
            return
        lines = ["📝 Заметки", ""]
        for row in rows:
            when = datetime.fromtimestamp(row["created_at"], MSK).strftime("%d.%m %H:%M")
            lines.append(f"{row['id']}. {truncate(row['text'], 90)} ({when})")
        lines.append("")
        lines.append("Удалить: /delnote N")
        self._reply(chat_id, "\n".join(lines), self._back())

    def _cmd_delnote(self, args: str, chat_id: Any) -> None:
        if not args.strip().isdigit():
            self._reply(chat_id, "Укажите номер заметки: /delnote 1")
            return
        if self.store.delete_note(str(chat_id), int(args.strip())):
            self._reply(chat_id, "🗑 Заметка удалена.", self._back())
        else:
            self._reply(chat_id, "Такой заметки нет. Список: /notes")

    # -- напоминания ----------------------------------------------------------

    def _cmd_remind(self, args: str, chat_id: Any) -> None:
        if not args.strip():
            self._reply(chat_id, "Напишите, когда напомнить: /remind через 30 минут позвонить Марии")
            return
        when, text = parse_when(args)
        if when is None:
            self._reply(chat_id, "Не понял, когда напомнить. Примеры:\n"
                                 "• /remind через 30 минут позвонить Марии\n"
                                 "• /remind через 2 часа проверить смету\n"
                                 "• /remind завтра в 9:00 отправить отчёт\n"
                                 "• /remind в 18:00 закончить работу")
            return
        if not text:
            text = args.strip()
        reminder_id = self.store.add_reminder(str(chat_id), text, when.timestamp())
        stamp = when.strftime("%d.%m.%Y %H:%M")
        self._reply(chat_id, f"⏰ Напомню {stamp}.\n\n{text}\n\nОтменить: /cancel {reminder_id}",
                    self._back())

    def _cmd_reminds(self, chat_id: Any) -> None:
        rows = self.store.list_reminders(str(chat_id), limit=30)
        if not rows:
            self._reply(chat_id, "⏰ Напоминаний нет. Добавить: /remind через 30 минут текст",
                        self._back())
            return
        lines = ["⏰ Напоминания", ""]
        for row in rows:
            when = datetime.fromtimestamp(row["due_at"], MSK).strftime("%d.%m.%Y %H:%M")
            lines.append(f"{row['id']}. {when} — {truncate(row['text'], 70)}")
        lines.append("")
        lines.append("Отменить: /cancel N")
        self._reply(chat_id, "\n".join(lines), self._back())

    def _cmd_cancel(self, args: str, chat_id: Any) -> None:
        if not args.strip().isdigit():
            self._reply(chat_id, "Укажите номер напоминания: /cancel 1")
            return
        if self.store.cancel_reminder(str(chat_id), int(args.strip())):
            self._reply(chat_id, "🗑 Напоминание отменено.", self._back())
        else:
            self._reply(chat_id, "Такого напоминания нет. Список: /reminds")

    # -- ИИ -------------------------------------------------------------------

    def _cmd_ask(self, args: str, chat_id: Any) -> None:
        if not args.strip():
            self._reply(chat_id, "Что спросить? Напишите: /ask как ответить клиенту на претензию")
            return
        self._answer_ai(args.strip(), chat_id)

    def _answer_ai(self, question: str, chat_id: Any) -> None:
        if self.ai is None or not self.ai.ready:
            self._reply(chat_id, "ИИ пока не подключён. Остальное работает: /help")
            return
        self._reply(chat_id, "Думаю…")
        try:
            answer = self.ai.ask(question)
        except Exception as exc:  # noqa: BLE001
            self._reply(chat_id, f"Не получилось спросить модель: {truncate(str(exc), 200)}")
            return
        self._reply(chat_id, answer[:4000])
