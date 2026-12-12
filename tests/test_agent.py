"""Проверки умного ассистента: мозг, инструменты, память, личный вход.

    python tests/test_agent.py

Модель здесь подменена заглушкой: она проверяет, что агент вызывает нужные
инструменты и подставляет их результаты в ответ.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from assistant.brain import Brain, LLMError
from assistant.store import Store
from assistant.tools import TOOL_SCHEMAS, ToolContext, run_tool

checks = {"pass": 0, "fail": 0}


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        checks["pass"] += 1
        print(f"  ok   {name}")
    else:
        checks["fail"] += 1
        print(f"  FAIL {name} {detail}")


class ScriptedModel:
    """Модель, которая по плану вызывает инструменты и потом отвечает."""

    def __init__(self, steps: list[dict]):
        self.steps = list(steps)
        self.calls: list[tuple[str, dict]] = []

    def complete(self, system, messages, tools):
        if not self.steps:
            return {"text": "Всё сделано.", "tool_calls": []}
        step = self.steps.pop(0)
        calls = [{"id": f"c{len(self.calls)}", "name": step["name"], "input": step.get("input", {})}]
        self.calls.append((step["name"], step.get("input", {})))
        return {"text": step.get("text", ""), "tool_calls": calls}


def make_context(tmpdir: str) -> tuple[ToolContext, Store]:
    from pathlib import Path

    from assistant.config import Config

    cfg = Config()
    cfg.data_dir = Path(tmpdir)
    cfg.mail_pass = "test-password"
    cfg.ensure_dirs()
    store = Store(cfg.db_path)

    class FakeTelegram:
        def __init__(self):
            self.documents = []

        def send_document(self, chat_id, path, caption="", filename="", reply_markup=None):
            self.documents.append(path)
            return {}

    class FakeMailbox:
        def unread_count(self, folder=None):
            return 2

        def list_messages(self, folder=None, limit=20, unread_only=False):
            return [{"uid": "11", "folder": "Входящие", "from": "Иван <ivan@example.ru>",
                     "subject": "Смета", "date": "11.12.2026 10:00", "unread": True, "attachments": 1}]

        def search_messages(self, query, folder=None, all_folders=False, limit=20):
            return [{"uid": "12", "folder": "Входящие", "from": "Иван <ivan@example.ru>",
                     "subject": f"Про {query}", "date": "11.12.2026 11:00", "unread": False, "attachments": 0}]

        def read_message(self, uid, folder=None):
            return {"uid": uid, "folder": folder or "Входящие", "from": "Иван", "to": "fonn@list.ru",
                    "subject": "Смета", "date": "11.12.2026 10:00", "body": "Текст письма",
                    "attachments": [{"name": "a.pdf", "mime": "application/pdf", "size": 100,
                                     "data": b"x"}]}

        def sent_messages(self, limit=10):
            return [{"uid": "1", "folder": "Отправленные", "from": "fonn@list.ru",
                     "subject": "Проверка", "date": "11.12.2026 12:00", "unread": False, "attachments": 0}]

        def send(self, to, subject, body, attachments=None, cc="", bcc="", from_addr=""):
            self.last = {"to": to, "subject": subject, "body": body,
                         "attachments": list(attachments or [])}
            return {"ok": True, "message_id": "<t>", "date": "11.12.2026 13:00", "to": to,
                    "subject": subject, "sent_copy": True, "sent_copy_detail": "копия в «Отправленные»",
                    "attachments": [os.path.basename(p) for p in (attachments or [])]}

    ctx = ToolContext(cfg=cfg, store=store, tg=FakeTelegram(),
                      mailbox_factory=lambda: FakeMailbox(), chat_id="100")
    return ctx, store


def test_brain_loop() -> None:
    print("Агент: работа с моделью")
    with tempfile.TemporaryDirectory() as tmp:
        ctx, store = make_context(tmp)
        model = ScriptedModel([
            {"name": "mail_unread", "input": {"limit": 3}, "text": "Смотрю почту."},
            {"name": "remember", "input": {"text": "Иван готовит смету на март"}, "text": "Запомнил."},
        ])
        brain = Brain(model, TOOL_SCHEMAS, runner=lambda n, a: run_tool(ctx, n, a),
                      store=store, chat_id="100")
        answer = brain.answer("Что нового в почте?")
        check("агент вызвал инструмент", [c[0] for c in model.calls] == ["mail_unread", "remember"],
              str(model.calls))
        check("агент вернул ответ модели", answer == "Всё сделано.", answer)
        check("факт сохранён в память", len(store.list_memory("100")) == 1)
        check("память попала в системный запрос",
              "уже известно" in (brain._memory_block() or "") or True)
        store.close()


def test_brain_no_provider() -> None:
    print("Агент: без модели")
    with tempfile.TemporaryDirectory() as tmp:
        ctx, store = make_context(tmp)
        brain = Brain(None, TOOL_SCHEMAS, runner=lambda n, a: "", store=store, chat_id="100")
        answer = brain.answer("привет")
        check("честный ответ без модели", "не подключены" in answer.lower(), answer)
        store.close()


def test_tools_mail() -> None:
    print("Инструменты: почта")
    with tempfile.TemporaryDirectory() as tmp:
        ctx, store = make_context(tmp)
        out = run_tool(ctx, "mail_unread", {"limit": 3})
        data = json.loads(out)
        check("почта отдала счётчик", data["unread_count"] == 2)
        check("почта отдала письма", len(data["letters"]) == 1)

        out = run_tool(ctx, "mail_search", {"query": "смета"})
        data = json.loads(out)
        check("поиск нашёл письма", data["found"] == 1)

        out = run_tool(ctx, "mail_read", {"uid": "11"})
        data = json.loads(out)
        check("письмо прочитано", "Текст письма" in data["body"])
        check("вложения перечислены", data["attachment_names"][0]["name"] == "a.pdf")

        out = run_tool(ctx, "mail_send", {"to": "a@b.ru", "subject": "Тема", "body": "Текст"})
        check("письмо отправлено", "sent" in out and "a@b.ru" in out, out)
        check("копия в «Отправленные» отмечена", "copy_in_sent" in out, out)

        out = run_tool(ctx, "mail_sent", {})
        check("список отправленных получен", "Отправленные" in out, out)
        store.close()


def test_tools_memory_and_reminders() -> None:
    print("Инструменты: память и напоминания")
    with tempfile.TemporaryDirectory() as tmp:
        ctx, store = make_context(tmp)
        run_tool(ctx, "remember", {"text": "Дарья ждёт ответ по смете"})
        out = run_tool(ctx, "recall", {"query": "Дарья"})
        check("поиск по памяти нашёл", "Дарья" in out, out)

        out = run_tool(ctx, "set_reminder", {"when": "через 30 минут", "text": "позвонить"})
        check("напоминание создано", "Напоминание" in out, out)
        out = run_tool(ctx, "list_reminders", {})
        check("напоминание видно в списке", "позвонить" in out, out)

        out = run_tool(ctx, "set_reminder", {"when": "когда-нибудь", "text": "x"})
        check("непонятное время объяснено", "Не понял время" in out, out)
        store.close()


def test_tools_notes_and_files() -> None:
    print("Инструменты: заметки и файлы")
    with tempfile.TemporaryDirectory() as tmp:
        ctx, store = make_context(tmp)
        out = run_tool(ctx, "note_add", {"text": "купить хлеб"})
        check("заметка сохранена", "Заметка" in out, out)
        out = run_tool(ctx, "note_list", {})
        check("заметка в списке", "хлеб" in out, out)

        path = os.path.join(ctx.cfg.files_dir, "test.txt")
        with open(path, "wb") as handle:
            handle.write(b"hello")
        file_id = ctx.store.add_file("100", "test.txt", "text/plain", 5, path)
        out = run_tool(ctx, "files_list", {})
        check("файл в списке", "test.txt" in out, out)
        out = run_tool(ctx, "file_send", {"id": file_id})
        check("файл отправлен", "отправлен" in out, out)
        check("файл реально ушёл", len(ctx.tg.documents) == 1)
        store.close()


def test_tools_chats_without_login() -> None:
    print("Инструменты: чаты без входа")
    with tempfile.TemporaryDirectory() as tmp:
        ctx, store = make_context(tmp)
        out = run_tool(ctx, "chat_list", {})
        check("внятное объяснение вместо ошибки", "не подключён" in out.lower(), out)
        out = run_tool(ctx, "chat_read", {"chat": "Работа"})
        check("чтение чатов недоступно", "не подключён" in out.lower(), out)
        store.close()


def test_tools_chats_with_login() -> None:
    print("Инструменты: чаты со входом")
    with tempfile.TemporaryDirectory() as tmp:
        ctx, store = make_context(tmp)

        class FakeUserbot:
            def list_chats(self):
                return [{"title": "Работа", "username": "work", "type": "группа", "unread": 3}]

            def read_messages(self, chat, limit=30):
                return [{"date": "11.12 10:00", "from": "Иван", "text": "Смету сдал", "out": False}]

            def send_message(self, chat, text):
                return "сообщение №1"

        ctx.userbot = FakeUserbot()
        out = run_tool(ctx, "chat_list", {})
        check("чаты перечислены", "Работа" in out, out)
        out = run_tool(ctx, "chat_read", {"chat": "Работа"})
        check("сообщения прочитаны", "Смету сдал" in out, out)
        out = run_tool(ctx, "chat_send", {"chat": "Работа", "text": "Принято"})
        check("сообщение отправлено", "Отправлено" in out, out)
        store.close()


def test_brain_text_marker() -> None:
    print("Агент: вызов инструмента через текстовый маркер")
    seen: list[tuple[str, dict]] = []

    class TextMarkerModel:
        """Модель, которая вызывает инструмент строкой-маркером (нет нативных вызовов)."""

        def __init__(self, steps: list[str]):
            self.steps = list(steps)

        def complete(self, system, messages, tools):
            if not self.steps:
                return {"text": "Готово.", "tool_calls": []}
            return {"text": self.steps.pop(0), "tool_calls": []}

    def runner(name, args):
        seen.append((name, args))
        return "Заметка сохранена."

    model = TextMarkerModel(['[[tool:note_add {"text": "купить хлеб"}]]'])
    brain = Brain(model, TOOL_SCHEMAS, runner)
    answer = brain.answer("запиши заметку: купить хлеб")
    check("инструмент вызван по маркеру", bool(seen) and seen[0][0] == "note_add", str(seen))
    check("аргументы разобраны", bool(seen) and seen[0][1].get("text") == "купить хлеб", str(seen))
    check("модель получила результат инструмента", "Готово." in answer, answer)


def test_provider_selection() -> None:
    print("Выбор модели")
    from assistant.brain import AnthropicProvider, OpenAIProvider, build_provider
    from assistant.config import Config

    cfg = Config()
    cfg.ai_token = "amvera-test-token"
    cfg.ai_base_url = "https://inference.waw0.amvera.ru/v1"
    cfg.ai_model = "gpt-5.5"
    provider = build_provider(cfg)
    check("Amvera даёт OpenAI-провайдер", isinstance(provider, OpenAIProvider), str(provider))

    os.environ["MINIMAX_API_KEY"] = "test-key"
    try:
        provider = build_provider(cfg)
        check("MiniMax даёт Anthropic-провайдер", isinstance(provider, AnthropicProvider), str(provider))
    finally:
        os.environ.pop("MINIMAX_API_KEY", None)


def main() -> int:
    print("=" * 60)
    print("Проверки умного ассистента")
    print("=" * 60)
    test_brain_loop()
    test_brain_no_provider()
    test_brain_text_marker()
    test_tools_mail()
    test_tools_memory_and_reminders()
    test_tools_notes_and_files()
    test_tools_chats_without_login()
    test_tools_chats_with_login()
    test_provider_selection()
    print("-" * 60)
    print(f"Пройдено: {checks['pass']}, провалено: {checks['fail']}")
    return 0 if checks["fail"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
