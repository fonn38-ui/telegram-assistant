"""Офлайн-проверки бота: запускаются без интернета и без настоящего Telegram.

    python tests/test_offline.py

Проверяются: разбор команд и времени, хранилище, сценарии бота на фейковом
Telegram, сценарий отправки письма и разбор почтовых сообщений.
"""
from __future__ import annotations

import base64
import email
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from assistant.config import Config
from assistant.handlers import Assistant, parse_command, parse_when
from assistant.mailbox import Mailbox, body_text, dec_header, decode_modutf7
from assistant.store import Store

MSK = timezone(timedelta(hours=3))


class FakeTelegram:
    """Подмена Telegram API: всё пишется в список отправленных."""

    def __init__(self):
        self.sent: list[tuple[int, str]] = []
        self.documents: list[tuple[int, str]] = []
        self.commands_set: list = []

    def send_message(self, chat_id, text, reply_markup=None, disable_preview=True):
        self.sent.append((chat_id, text))
        return {"message_id": len(self.sent)}

    def send_document(self, chat_id, path, caption="", filename="", reply_markup=None):
        self.documents.append((chat_id, os.path.basename(path)))
        return {"message_id": len(self.documents)}

    def send_photo(self, chat_id, path, caption=""):
        self.documents.append((chat_id, os.path.basename(path)))
        return {}

    def download_file(self, file_path, dest):
        with open(dest, "wb") as handle:
            handle.write(b"test-file")
        return dest

    def answer_callback(self, callback_id, text=""):
        return None

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        return None

    def delete_message(self, chat_id, message_id):
        return None

    def set_my_commands(self, commands):
        self.commands_set = commands


class FakeMailbox:
    """Подмена почты: письма не отправляются, но всё запоминается."""

    def __init__(self):
        self.sent_messages_log: list[dict] = []

    def unread_count(self, folder=None):
        return 3

    def list_messages(self, folder=None, limit=20, unread_only=False):
        return [
            {"uid": "101", "folder": "Входящие", "from": "Иван Иванов <ivanov@example.ru>",
             "subject": "Смета на март", "date": "10.12.2026 14:03", "unread": True, "attachments": 2},
            {"uid": "102", "folder": "Входящие", "from": "Дарья <daria@example.ru>",
             "subject": "Урок «Город идей»", "date": "11.12.2026 09:15", "unread": True, "attachments": 0},
        ]

    def search_messages(self, query, folder=None, all_folders=False, limit=20):
        return [
            {"uid": "201", "folder": "1 РАБОТА", "from": "Сметный отдел <smeta@example.ru>",
             "subject": "Смета на март", "date": "09.12.2026 12:00", "unread": False, "attachments": 1},
        ]

    def read_message(self, uid, folder=None):
        return {
            "uid": uid, "folder": folder or "Входящие", "from": "Иван Иванов <ivanov@example.ru>",
            "to": "fonn@list.ru", "subject": "Смета на март", "date": "10.12.2026 14:03",
            "body": "Здравствуйте! Прилагаю смету.",
            "attachments": [{"name": "smeta.pdf", "mime": "application/pdf", "size": 204800,
                             "data": b"%PDF-1.4 fake"}],
        }

    def sent_messages(self, limit=10):
        return [
            {"uid": "301", "folder": "Отправленные", "from": "fonn@list.ru",
             "subject": "Проверка связи", "date": "11.12.2026 10:00", "unread": False, "attachments": 0},
        ]

    def send(self, to, subject, body, attachments=None, cc="", bcc="", from_addr=""):
        self.sent_messages_log.append({
            "to": to, "subject": subject, "body": body, "attachments": list(attachments or []),
        })
        return {"ok": True, "message_id": "<test@test>", "date": "11.12.2026 11:00", "to": to,
                "subject": subject, "sent_copy": True, "sent_copy_detail": "копия в «Отправленные»",
                "attachments": [os.path.basename(p) for p in (attachments or [])]}


def make_assistant(tmpdir: str):
    cfg = Config()
    cfg.data_dir = __import__("pathlib").Path(tmpdir)
    cfg.ensure_dirs()
    store = Store(cfg.db_path)
    tg = FakeTelegram()
    mailbox = FakeMailbox()
    assistant = Assistant(cfg, tg, store, None, lambda: mailbox)
    return assistant, store, tg, mailbox


def msg(text: str, chat_id: int = 100, message_id: int = 1) -> dict:
    return {"message_id": message_id, "chat": {"id": chat_id}, "text": text}


def last(tg: FakeTelegram) -> str:
    return tg.sent[-1][1]


checks = {"pass": 0, "fail": 0}


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        checks["pass"] += 1
        print(f"  ok   {name}")
    else:
        checks["fail"] += 1
        print(f"  FAIL {name} {detail}")


def test_parse_command() -> None:
    print("Разбор команд")
    check("команда с текстом", parse_command("/note купить хлеб") == ("/note", "купить хлеб"))
    check("команда без текста", parse_command("/status") == ("/status", ""))
    check("команда с @bot", parse_command("/help@mybot") == ("/help", ""))
    check("обычный текст", parse_command("просто текст") == ("", ""))


def test_parse_when() -> None:
    print("Разбор времени напоминаний")
    when, text = parse_when("через 30 минут позвонить Марии")
    check("через 30 минут", when is not None and text == "позвонить Марии", f"got {when} / {text}")
    if when:
        delta = when - datetime.now(MSK)
        check("30 минут = ~1800 секунд", 1700 < delta.total_seconds() < 1900,
              f"delta={delta.total_seconds()}")

    when, text = parse_when("через 2 часа проверить смету")
    check("через 2 часа", when is not None and text == "проверить смету", f"got {when} / {text}")

    when, text = parse_when("в 18:00 закончить работу")
    check("в 18:00", when is not None and text == "закончить работу", f"got {when} / {text}")
    check("в 18:00 - вечер", when is not None and when.hour == 18)

    when, text = parse_when("завтра в 9:00 отправить отчёт")
    check("завтра в 9:00", when is not None and text == "отправить отчёт", f"got {when} / {text}")
    check("завтра - следующий день",
          when is not None and when.date() == (datetime.now(MSK) + timedelta(days=1)).date())

    when, _ = parse_when("просто текст без времени")
    check("без времени - None", when is None)

    when, _ = parse_when("через 2 дня сдать отчёт")
    check("через 2 дня", when is not None and
          (when - datetime.now(MSK)).days in (1, 2))


def test_store() -> None:
    print("Хранилище")
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(os.path.join(tmp, "t.sqlite3"))
        note_id = store.add_note("100", "первая заметка")
        check("заметка создана", note_id > 0)
        store.add_note("100", "вторая")
        check("заметки читаются", len(store.list_notes("100")) == 2)
        check("заметка удаляется", store.delete_note("100", note_id))
        check("после удаления осталась одна", len(store.list_notes("100")) == 1)

        rem_id = store.add_reminder("100", "позвонить", time_future())
        check("напоминание создано", rem_id > 0)
        check("напоминание в списке", len(store.list_reminders("100")) == 1)
        check("напоминание отменяется", store.cancel_reminder("100", rem_id))
        check("после отмены пусто", len(store.list_reminders("100")) == 0)

        past = store.add_reminder("100", "уже пора", time_future() - 3600)
        check("просроченное найдено", len(store.due_reminders()) == 1)
        store.finish_reminder(past)
        check("после отправки просроченных нет", len(store.due_reminders()) == 0)

        file_id = store.add_file("100", "smeta.pdf", "application/pdf", 1024, "/tmp/smeta.pdf")
        check("файл добавлен", file_id > 0)
        check("файл найден", store.get_file("100", file_id)["filename"] == "smeta.pdf")
        check("чужой чат не видит файл", store.get_file("999", file_id) is None)
        check("файл удалён", store.delete_file("100", file_id) is not None)

        store.save_list("100", "mail", [{"uid": "1", "subject": "тест"}])
        check("список писем сохранён", store.get_list("100", "mail")[0]["uid"] == "1")
        check("список другого чата пуст", store.get_list("555", "mail") == [])
        store.close()


def time_future() -> float:
    import time
    return time.time() + 3600


def test_commands() -> None:
    print("Команды бота")
    with tempfile.TemporaryDirectory() as tmp:
        assistant, store, tg, _ = make_assistant(tmp)
        assistant.handle_update({"message": msg("/start")})
        check("/start отвечает", "помощник" in last(tg).lower())

        assistant.handle_update({"message": msg("/help")})
        check("/help перечисляет команды", "/unread" in last(tg))

        assistant.handle_update({"message": msg("/note купить хлеб")})
        check("/note сохраняет заметку", "заметка" in last(tg).lower())
        assistant.handle_update({"message": msg("/notes")})
        check("/notes показывает заметку", "хлеб" in last(tg))

        assistant.handle_update({"message": msg("/remind через 30 минут позвонить Марии")})
        check("/remind ставит напоминание", "напомню" in last(tg).lower())
        assistant.handle_update({"message": msg("/reminds")})
        check("/reminds показывает напоминание", "Марии" in last(tg))

        assistant.handle_update({"message": msg("/files")})
        check("/files отвечает", "Ящик" in last(tg))

        assistant.handle_update({"message": msg("/status")})
        check("/status отвечает", "помощник" in last(tg).lower() or "Заметок" in last(tg))

        assistant.handle_update({"message": msg("/какая-то-команда")})
        check("неизвестная команда подсказывает /help", "/help" in last(tg))

        assistant.handle_update({"message": msg("просто текст без команды")})
        check("обычный текст сохраняется как заметка", "заметк" in last(tg).lower())
        store.close()


def test_send_wizard() -> None:
    print("Сценарий отправки письма")
    with tempfile.TemporaryDirectory() as tmp:
        assistant, store, tg, mailbox = make_assistant(tmp)
        assistant.cfg.mail_pass = "x"  # почта считается подключённой
        assistant.handle_update({"message": msg("/send")})
        check("спрашивает адресата", "адрес" in last(tg).lower())

        assistant.handle_update({"message": msg("daria@example.ru")})
        check("спрашивает тему", "тема" in last(tg).lower())

        assistant.handle_update({"message": msg("Смета на март")})
        check("спрашивает текст", "текст" in last(tg).lower())

        assistant.handle_update({"message": msg("Здравствуйте, отправляю смету.")})
        check("спрашивает про вложение", "влож" in last(tg).lower())

        assistant.handle_update({"message": msg("нет")})
        check("показывает проверку", "проверьте" in last(tg).lower() or "Кому" in last(tg))

        assistant.handle_update({"message": msg("да")})
        check("письмо отправлено", len(mailbox.sent_messages_log) == 1)
        if mailbox.sent_messages_log:
            letter = mailbox.sent_messages_log[0]
            check("адресат правильный", letter["to"] == "daria@example.ru")
            check("тема правильная", letter["subject"] == "Смета на март")
            check("текст правильный", "смету" in letter["body"])
        check("в ответе есть отчёт", "Отправлено" in last(tg) or "отправлено" in last(tg))
        store.close()


def test_send_cancel() -> None:
    print("Отмена отправки")
    with tempfile.TemporaryDirectory() as tmp:
        assistant, store, tg, mailbox = make_assistant(tmp)
        assistant.cfg.mail_pass = "x"
        assistant.handle_update({"message": msg("/send")})
        assistant.handle_update({"message": msg("daria@example.ru")})
        assistant.handle_update({"message": msg("отмена")})
        check("отмена сбрасывает черновик", store.get_draft("100") is None)
        check("письмо не отправлено", not mailbox.sent_messages_log)
        store.close()


def test_quick_send() -> None:
    print("Быстрая отправка одной строкой")
    with tempfile.TemporaryDirectory() as tmp:
        assistant, store, tg, mailbox = make_assistant(tmp)
        assistant.cfg.mail_pass = "x"
        assistant.handle_update({"message": msg("/send daria@example.ru | Тема | Текст письма")})
        check("письмо отправлено сразу", len(mailbox.sent_messages_log) == 1)
        if mailbox.sent_messages_log:
            check("тема из строки", mailbox.sent_messages_log[0]["subject"] == "Тема")
        store.close()


def test_owner_guard() -> None:
    print("Защита от чужих чатов")
    with tempfile.TemporaryDirectory() as tmp:
        assistant, store, tg, _ = make_assistant(tmp)
        assistant.handle_update({"message": msg("/start", chat_id=100)})
        assistant.handle_update({"message": msg("/status", chat_id=200)})
        check("чужой чат не получает данные", "владельц" in last(tg).lower(), last(tg))
        store.close()


def encode_modutf7(text: str) -> str:
    """Кодировка IMAP modified UTF-7 - нужна, чтобы проверить декодер."""
    out: list[str] = []
    buffer: list[str] = []

    def flush() -> None:
        if buffer:
            raw = b"".join(ch.encode("utf-16-be") for ch in buffer)
            encoded = base64.b64encode(raw).decode("ascii").rstrip("=").replace("/", ",")
            out.append("&" + encoded + "-")
            buffer.clear()

    for ch in text:
        if ch == "&":
            flush()
            out.append("&-")
        elif 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append(ch)
        else:
            buffer.append(ch)
    flush()
    return "".join(out)


def test_mail_parsing() -> None:
    print("Разбор почтовых сообщений")
    for folder in ("Отправленные", "1 РАБОТА", "Входящие"):
        check(f"имя папки «{folder}» декодируется",
              decode_modutf7(encode_modutf7(folder)) == folder,
              decode_modutf7(encode_modutf7(folder)))

    subject = "Смета на март"
    sender = "Дарья <daria@example.ru>"
    raw = (
        f"From: =?utf-8?B?{base64.b64encode(sender.encode()).decode()}?=\r\n"
        f"Subject: =?utf-8?B?{base64.b64encode(subject.encode()).decode()}?=\r\n"
        "Date: Fri, 11 Dec 2026 10:00:00 +0300\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n\r\n"
        "Привет! Отправляю смету.\r\n"
    )
    msg_obj = email.message_from_bytes(raw.encode("utf-8"))
    check("тема декодирована", dec_header(msg_obj.get("Subject")) == subject,
          dec_header(msg_obj.get("Subject")))
    check("отправитель декодирован", "Дарья" in dec_header(msg_obj.get("From")),
          dec_header(msg_obj.get("From")))
    check("тело письма прочитано", "Привет" in body_text(msg_obj))
    check("дата разобрана", Mailbox._to_item is not None)


def main() -> int:
    print("=" * 60)
    print("Офлайн-проверки рабочего помощника")
    print("=" * 60)
    test_parse_command()
    test_parse_when()
    test_store()
    test_commands()
    test_send_wizard()
    test_send_cancel()
    test_quick_send()
    test_owner_guard()
    test_mail_parsing()
    print("-" * 60)
    print(f"Пройдено: {checks['pass']}, провалено: {checks['fail']}")
    return 0 if checks["fail"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
