"""Хранилище бота: SQLite.

Хранит заметки, напоминания, файлы, черновики писем и последние списки.
Один файл БД живёт на постоянном диске облака, поэтому после перезапуска
бота все записи и нумерация файлов сохраняются.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable


class Store:
    """Потокобезопасная обёртка над SQLite."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS kv (
                    key TEXT PRIMARY KEY,
                    value TEXT,
                    updated_at REAL
                );
                CREATE TABLE IF NOT EXISTS notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    text TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    text TEXT NOT NULL,
                    due_at REAL NOT NULL,
                    created_at REAL NOT NULL,
                    done INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    mime TEXT,
                    size INTEGER NOT NULL DEFAULT 0,
                    path TEXT NOT NULL,
                    source TEXT,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS drafts (
                    chat_id TEXT PRIMARY KEY,
                    step TEXT NOT NULL,
                    data TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS memory (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'fact',
                    text TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(due_at, done);
                CREATE INDEX IF NOT EXISTS idx_files_chat ON files(chat_id, id);
                """
            )
            self._conn.commit()

    # -- служебное ------------------------------------------------------------

    def _exec(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, tuple(args))
            self._conn.commit()
            return cur

    def _query(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, tuple(args)))

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- настройки ------------------------------------------------------------

    def get_value(self, key: str, default: str = "") -> str:
        rows = self._query("SELECT value FROM kv WHERE key = ?", (key,))
        return rows[0]["value"] if rows else default

    def set_value(self, key: str, value: str) -> None:
        self._exec(
            "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, value, time.time()),
        )

    def owner_chat_id(self) -> str:
        return self.get_value("owner_chat_id", "")

    def set_owner_chat_id(self, chat_id: str) -> None:
        self.set_value("owner_chat_id", str(chat_id))

    # -- заметки --------------------------------------------------------------

    def add_note(self, chat_id: str, text: str) -> int:
        cur = self._exec(
            "INSERT INTO notes (chat_id, text, created_at) VALUES (?, ?, ?)",
            (str(chat_id), text, time.time()),
        )
        return int(cur.lastrowid)

    def list_notes(self, chat_id: str, limit: int = 50) -> list[sqlite3.Row]:
        return self._query(
            "SELECT * FROM notes WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
            (str(chat_id), limit),
        )

    def delete_note(self, chat_id: str, note_id: int) -> bool:
        cur = self._exec("DELETE FROM notes WHERE id = ? AND chat_id = ?", (note_id, str(chat_id)))
        return cur.rowcount > 0

    # -- напоминания ----------------------------------------------------------

    def add_reminder(self, chat_id: str, text: str, due_at: float) -> int:
        cur = self._exec(
            "INSERT INTO reminders (chat_id, text, due_at, created_at) VALUES (?, ?, ?, ?)",
            (str(chat_id), text, due_at, time.time()),
        )
        return int(cur.lastrowid)

    def list_reminders(self, chat_id: str, limit: int = 50) -> list[sqlite3.Row]:
        return self._query(
            "SELECT * FROM reminders WHERE chat_id = ? AND done = 0 ORDER BY due_at LIMIT ?",
            (str(chat_id), limit),
        )

    def due_reminders(self, now: float | None = None, limit: int = 50) -> list[sqlite3.Row]:
        now = time.time() if now is None else now
        return self._query(
            "SELECT * FROM reminders WHERE done = 0 AND due_at <= ? ORDER BY due_at LIMIT ?",
            (now, limit),
        )

    def finish_reminder(self, reminder_id: int) -> None:
        self._exec("UPDATE reminders SET done = 1 WHERE id = ?", (reminder_id,))

    def cancel_reminder(self, chat_id: str, reminder_id: int) -> bool:
        cur = self._exec(
            "DELETE FROM reminders WHERE id = ? AND chat_id = ? AND done = 0",
            (reminder_id, str(chat_id)),
        )
        return cur.rowcount > 0

    # -- файлы ----------------------------------------------------------------

    def add_file(self, chat_id: str, filename: str, mime: str, size: int,
                 path: str, source: str = "telegram") -> int:
        cur = self._exec(
            "INSERT INTO files (chat_id, filename, mime, size, path, source, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (str(chat_id), filename, mime, int(size), path, source, time.time()),
        )
        return int(cur.lastrowid)

    def list_files(self, chat_id: str, limit: int = 100) -> list[sqlite3.Row]:
        return self._query(
            "SELECT * FROM files WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
            (str(chat_id), limit),
        )

    def get_file(self, chat_id: str, file_id: int) -> sqlite3.Row | None:
        rows = self._query(
            "SELECT * FROM files WHERE id = ? AND chat_id = ?", (file_id, str(chat_id))
        )
        return rows[0] if rows else None

    def delete_file(self, chat_id: str, file_id: int) -> sqlite3.Row | None:
        row = self.get_file(chat_id, file_id)
        if row is not None:
            self._exec("DELETE FROM files WHERE id = ? AND chat_id = ?", (file_id, str(chat_id)))
        return row

    # -- списки (нумерация писем) --------------------------------------------

    def save_list(self, chat_id: str, kind: str, items: list[dict[str, Any]]) -> None:
        payload = json.dumps(items, ensure_ascii=False)
        self.set_value(f"list:{chat_id}:{kind}", payload)

    def get_list(self, chat_id: str, kind: str) -> list[dict[str, Any]]:
        raw = self.get_value(f"list:{chat_id}:{kind}", "")
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return []
        return data if isinstance(data, list) else []

    # -- черновик письма ------------------------------------------------------

    def save_draft(self, chat_id: str, step: str, data: dict[str, Any]) -> None:
        self._exec(
            "INSERT INTO drafts (chat_id, step, data, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(chat_id) DO UPDATE SET step = excluded.step, "
            "data = excluded.data, updated_at = excluded.updated_at",
            (str(chat_id), step, json.dumps(data, ensure_ascii=False), time.time()),
        )

    def get_draft(self, chat_id: str) -> tuple[str, dict[str, Any]] | None:
        rows = self._query("SELECT step, data FROM drafts WHERE chat_id = ?", (str(chat_id),))
        if not rows:
            return None
        try:
            data = json.loads(rows[0]["data"])
        except json.JSONDecodeError:
            data = {}
        return rows[0]["step"], data if isinstance(data, dict) else {}

    def clear_draft(self, chat_id: str) -> None:
        self._exec("DELETE FROM drafts WHERE chat_id = ?", (str(chat_id),))

    # -- долговременная память ------------------------------------------------

    def add_memory(self, chat_id: str, text: str, kind: str = "fact") -> int:
        cur = self._exec(
            "INSERT INTO memory (chat_id, kind, text, created_at) VALUES (?, ?, ?, ?)",
            (str(chat_id), kind, text, time.time()),
        )
        return int(cur.lastrowid)

    def list_memory(self, chat_id: str, limit: int = 100) -> list[sqlite3.Row]:
        return self._query(
            "SELECT * FROM memory WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
            (str(chat_id), limit),
        )

    def search_memory(self, chat_id: str, query: str, limit: int = 30) -> list[sqlite3.Row]:
        """Поиск по памяти. Фильтр делаем в Python: SQLite не умеет менять регистр кириллицы."""
        rows = self._query(
            "SELECT * FROM memory WHERE chat_id = ? ORDER BY id DESC", (str(chat_id),)
        )
        needle = (query or "").strip().lower()
        if not needle:
            return rows[:limit]
        return [row for row in rows if needle in row["text"].lower()][:limit]

    # -- сводка ---------------------------------------------------------------

    def stats(self, chat_id: str) -> dict[str, int]:
        def count(table: str) -> int:
            rows = self._query(f"SELECT COUNT(*) AS n FROM {table} WHERE chat_id = ?", (str(chat_id),))
            return int(rows[0]["n"]) if rows else 0

        return {
            "notes": count("notes"),
            "reminders": count("reminders"),
            "files": count("files"),
        }
