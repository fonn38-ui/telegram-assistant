"""Напоминания: отдельный поток, который будит бота и отправляет напоминание."""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

log = logging.getLogger("assistant.reminders")


class ReminderWorker:
    """Проверяет базу раз в N секунд и отправляет подошедшие напоминания."""

    def __init__(self, store: Any, send: Callable[[str, str], None], interval: int = 20):
        self.store = store
        self.send = send
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="reminders", daemon=True)
        self._thread.start()
        log.info("планировщик напоминаний запущен")

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - поток не должен падать
                log.warning("ошибка проверки напоминаний: %s", exc)
            self._stop.wait(self.interval)

    def tick(self) -> int:
        """Отправить все подошедшие напоминания. Возвращает их количество."""
        due = self.store.due_reminders()
        sent = 0
        for row in due:
            try:
                self.send(str(row["chat_id"]), f"⏰ Напоминание\n\n{row['text']}")
                self.store.finish_reminder(int(row["id"]))
                sent += 1
            except Exception as exc:  # noqa: BLE001
                log.warning("не удалось отправить напоминание %s: %s", row["id"], exc)
        return sent
