"""Почта: IMAP для чтения, SMTP для отправки.

Код перенесён из навыка mailru-mail, поэтому работает с тем же ящиком
fonn@list.ru и соблюдает правило «Отправленные»: после каждой отправки
копия письма кладётся в папку «Отправленные» через IMAP APPEND.
"""
from __future__ import annotations

import base64
import email
import email.header
import email.utils
import imaplib
import mimetypes
import os
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any

MSK = timezone(timedelta(hours=3))

SMTP_TARGETS = [
    ("smtp.mail.ru", 465, "ssl"),
    ("smtp.mail.ru", 587, "starttls"),
    ("smtp.list.ru", 465, "ssl"),
    ("smtp.list.ru", 587, "starttls"),
]
SENT_NAMES = ("Отправленные", "Sent", "Отправленные письма", "Sent Messages")
BATCH = 25


def decode_modutf7(name: str) -> str:
    """Расшифровать имя папки IMAP (modified UTF-7) в читаемый вид."""
    out: list[str] = []
    i = 0
    while i < len(name):
        if name[i] != "&":
            out.append(name[i])
            i += 1
            continue
        j = name.find("-", i)
        if j == -1:
            out.append(name[i:])
            break
        chunk = name[i + 1:j]
        if chunk == "":
            out.append("&")
        else:
            try:
                raw = base64.b64decode(chunk.replace(",", "/") + "=" * (-len(chunk) % 4))
                out.append(raw.decode("utf-16-be", "replace"))
            except Exception:
                out.append(name[i:j + 1])
        i = j + 1
    return "".join(out)


def dec_header(value: Any) -> str:
    """Декодировать заголовок письма (RFC 2047) в строку."""
    if not value:
        return ""
    parts: list[str] = []
    try:
        chunks = email.header.decode_header(value)
    except Exception:
        return str(value)
    for chunk, charset in chunks:
        if isinstance(chunk, bytes):
            try:
                parts.append(chunk.decode(charset or "utf-8", "replace"))
            except (LookupError, TypeError):
                parts.append(chunk.decode("utf-8", "replace"))
        else:
            parts.append(chunk)
    return "".join(parts)


def body_text(msg: email.message.Message) -> str:
    """Текстовая часть письма без вложений."""
    chunks: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_maintype() == "multipart":
                continue
            if "attachment" in (part.get("Content-Disposition") or "").lower():
                continue
            if part.get_content_type() == "text/plain":
                payload = part.get_payload(decode=True)
                if payload:
                    chunks.append(payload.decode(part.get_content_charset() or "utf-8", "replace"))
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            chunks.append(payload.decode(msg.get_content_charset() or "utf-8", "replace"))
    return "\n".join(chunks).strip()


def mail_datetime(msg: email.message.Message) -> datetime | None:
    """Дата письма в московском времени."""
    raw = dec_header(msg.get("Date"))
    if not raw:
        return None
    try:
        stamp = email.utils.parsedate_to_datetime(raw)
    except Exception:
        return None
    if stamp is None:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(MSK)


def fmt_date(msg: email.message.Message) -> str:
    stamp = mail_datetime(msg)
    return stamp.strftime("%d.%m.%Y %H:%M") if stamp else dec_header(msg.get("Date"))


class MailError(RuntimeError):
    """Ошибка почтового сервера."""


class Mailbox:
    """Чтение и отправка писем в ящике пользователя."""

    def __init__(self, user: str, password: str, host: str = "imap.mail.ru", port: int = 993):
        self.user = user
        self.password = password
        self.host = host
        self.port = port

    # -- подключение ----------------------------------------------------------

    def connect(self) -> imaplib.IMAP4_SSL:
        if not self.password:
            raise MailError("пароль почты не задан")
        try:
            conn = imaplib.IMAP4_SSL(self.host, self.port, timeout=60)
        except Exception as exc:
            raise MailError(f"не удалось подключиться к {self.host}: {exc}") from exc
        try:
            conn.login(self.user, self.password)
        except Exception as exc:
            raise MailError(f"вход не удался: {exc}") from exc
        return conn

    @staticmethod
    def close(conn: imaplib.IMAP4_SSL | None) -> None:
        if conn is None:
            return
        try:
            conn.logout()
        except Exception:
            pass

    # -- папки ----------------------------------------------------------------

    @staticmethod
    def list_folders(conn: imaplib.IMAP4_SSL) -> list[tuple[str, str]]:
        """Список папок: (читаемое имя, исходное имя IMAP)."""
        try:
            _, boxes = conn.list()
        except Exception:
            return []
        folders: list[tuple[str, str]] = []
        for box in boxes or []:
            raw = box.decode("utf-8", "replace")
            if "\\NOSELECT" in raw.upper():
                continue
            raw_name = raw.split('" "')[-1].strip('"')
            if raw_name.endswith('"'):
                raw_name = raw_name[:-1]
            folders.append((decode_modutf7(raw_name), raw_name))
        return folders

    @classmethod
    def resolve_folder(cls, conn: imaplib.IMAP4_SSL, wanted: str | None) -> tuple[str | None, str]:
        """Найти папку по читаемому или исходному имени."""
        folders = cls.list_folders(conn)
        if not wanted:
            for readable, raw in folders:
                if readable.upper() == "INBOX":
                    return raw, readable
            return (folders[0][1], folders[0][0]) if folders else (None, "")
        low = wanted.strip().lower()
        for readable, raw in folders:
            if readable.lower() == low or raw.lower() == low:
                return raw, readable
        for readable, raw in folders:
            if low in readable.lower():
                return raw, readable
        available = "; ".join(r for r, _ in folders)
        raise MailError(f"папка «{wanted}» не найдена. Доступны: {available}")

    @staticmethod
    def find_sent_folder(conn: imaplib.IMAP4_SSL) -> str | None:
        """Исходное имя папки «Отправленные»."""
        try:
            _, boxes = conn.list()
        except Exception:
            return None
        fallback = None
        for line in boxes or []:
            parts = line.decode("utf-8", "replace").split(' "/" ')
            if len(parts) != 2:
                continue
            raw = parts[1].strip('"')
            name = decode_modutf7(raw).strip()
            if name.lower() in [n.lower() for n in SENT_NAMES]:
                return raw
            if fallback is None and name.lower().startswith("отправ"):
                fallback = raw
        return fallback

    # -- чтение ---------------------------------------------------------------

    @staticmethod
    def fetch_headers_batch(conn: imaplib.IMAP4_SSL, uids: list[bytes]) -> list[dict[str, Any]]:
        """Забрать заголовки (и счётчик вложений) пачкой - меньше кругов."""
        rows: list[dict[str, Any]] = []
        for i in range(0, len(uids), BATCH):
            chunk = uids[i:i + BATCH]
            try:
                _, data = conn.uid(
                    "FETCH",
                    b",".join(chunk),
                    "(BODY.PEEK[HEADER.FIELDS (SUBJECT FROM TO DATE)] BODYSTRUCTURE FLAGS)",
                )
            except Exception:
                continue
            for item in data or []:
                if not isinstance(item, tuple) or len(item) < 2:
                    continue
                meta = item[0] if isinstance(item[0], (bytes, bytearray)) else b""
                import re
                match = re.search(rb"UID (\d+)", meta)
                uid = match.group(1).decode() if match else ""
                flags = b"".join(
                    part for part in item[1:-1] if isinstance(part, (bytes, bytearray))
                ) if len(item) > 2 else b""
                try:
                    msg = email.message_from_bytes(item[1])
                except Exception:
                    continue
                structure = b""
                for part in item[2:]:
                    if isinstance(part, (bytes, bytearray)) and b"attachment" in part.lower() or (
                        isinstance(part, (bytes, bytearray)) and b"ATTACHMENT" in part.upper()
                    ):
                        structure = bytes(part)
                        break
                rows.append({
                    "uid": uid,
                    "msg": msg,
                    "attachments": structure.upper().count(b"ATTACHMENT"),
                    "unread": b"\\Seen" not in flags,
                })
        return rows

    def list_messages(self, folder: str | None = None, limit: int = 20,
                      unread_only: bool = False) -> list[dict[str, Any]]:
        """Последние письма папки (по умолчанию - входящие)."""
        conn = self.connect()
        try:
            raw, readable = self.resolve_folder(conn, folder)
            if not raw:
                return []
            conn.select(f'"{raw}"', readonly=True)
            criteria = "UNSEEN" if unread_only else "ALL"
            _, data = conn.uid("SEARCH", criteria)
            uids = (data[0].split() if data and data[0] else [])[-200:]
            rows = self.fetch_headers_batch(conn, uids)
            items = [self._to_item(row, readable) for row in rows]
            items.reverse()
            return items[-limit:]
        finally:
            self.close(conn)

    def unread_count(self, folder: str | None = None) -> int:
        conn = self.connect()
        try:
            raw, _ = self.resolve_folder(conn, folder)
            if not raw:
                return 0
            conn.select(f'"{raw}"', readonly=True)
            _, data = conn.uid("SEARCH", "UNSEEN")
            return len(data[0].split()) if data and data[0] else 0
        finally:
            self.close(conn)

    def search_messages(self, query: str, folder: str | None = None,
                        all_folders: bool = False, limit: int = 20) -> list[dict[str, Any]]:
        """Поиск по отправителю, теме и телу письма."""
        needle = query.strip().lower()
        conn = self.connect()
        try:
            folders = self.list_folders(conn)
            if not folders:
                return []
            if all_folders:
                targets = folders
            else:
                raw, readable = self.resolve_folder(conn, folder)
                targets = [(readable, raw)] if raw else []
            hits: list[dict[str, Any]] = []
            for readable, raw in targets:
                try:
                    conn.select(f'"{raw}"', readonly=True)
                except Exception:
                    continue
                _, data = conn.uid("SEARCH", "ALL")
                uids = (data[0].split() if data and data[0] else [])[-150:]
                for row in self.fetch_headers_batch(conn, uids):
                    msg = row["msg"]
                    hay = " ".join([
                        dec_header(msg.get("From")),
                        dec_header(msg.get("To")),
                        dec_header(msg.get("Subject")),
                    ]).lower()
                    if needle in hay:
                        hits.append(self._to_item(row, readable))
                    else:
                        try:
                            body = body_text(msg).lower()
                        except Exception:
                            body = ""
                        if needle and needle in body:
                            hits.append(self._to_item(row, readable))
            hits.reverse()
            return hits[:limit]
        finally:
            self.close(conn)

    def read_message(self, uid: str, folder: str | None = None) -> dict[str, Any]:
        """Полное письмо: заголовки, текст и список вложений."""
        conn = self.connect()
        try:
            raw, readable = self.resolve_folder(conn, folder)
            conn.select(f'"{raw}"', readonly=True)
            _, data = conn.uid("FETCH", uid, "(BODY.PEEK[])")
            if not data or not data[0] or not isinstance(data[0], tuple):
                raise MailError(f"письмо {uid} не найдено в папке «{readable}»")
            msg = email.message_from_bytes(data[0][1])
            attachments: list[dict[str, Any]] = []
            for part in msg.walk():
                name = part.get_filename()
                if not name:
                    continue
                payload = part.get_payload(decode=True) or b""
                attachments.append({
                    "name": dec_header(name),
                    "mime": part.get_content_type(),
                    "size": len(payload),
                    "data": payload,
                })
            return {
                "uid": uid,
                "folder": readable,
                "from": dec_header(msg.get("From")),
                "to": dec_header(msg.get("To")),
                "subject": dec_header(msg.get("Subject")),
                "date": fmt_date(msg),
                "body": body_text(msg),
                "attachments": attachments,
            }
        finally:
            self.close(conn)

    def sent_messages(self, limit: int = 10) -> list[dict[str, Any]]:
        """Последние письма из папки «Отправленные»."""
        conn = self.connect()
        try:
            raw = self.find_sent_folder(conn)
            if not raw:
                return []
            readable = decode_modutf7(raw).strip()
            conn.select(f'"{raw}"', readonly=True)
            _, data = conn.uid("SEARCH", "ALL")
            uids = (data[0].split() if data and data[0] else [])[-50:]
            rows = self.fetch_headers_batch(conn, uids)
            items = [self._to_item(row, readable) for row in rows]
            items.reverse()
            return items[-limit:]
        finally:
            self.close(conn)

    @staticmethod
    def _to_item(row: dict[str, Any], readable: str) -> dict[str, Any]:
        msg = row["msg"]
        return {
            "uid": row["uid"],
            "folder": readable,
            "from": dec_header(msg.get("From")) or "(без отправителя)",
            "subject": dec_header(msg.get("Subject")) or "(без темы)",
            "date": fmt_date(msg),
            "unread": bool(row.get("unread")),
            "attachments": int(row.get("attachments", 0)),
        }

    # -- отправка -------------------------------------------------------------

    def build_message(self, to: str, subject: str, body: str,
                      attachments: list[str] | None = None, cc: str = "",
                      bcc: str = "", from_addr: str = "") -> EmailMessage:
        msg = EmailMessage()
        msg["From"] = from_addr or self.user
        msg["To"] = to
        if cc:
            msg["Cc"] = cc
        if bcc:
            msg["Bcc"] = bcc
        msg["Subject"] = subject
        msg["Date"] = email.utils.formatdate(localtime=True)
        msg["Message-ID"] = email.utils.make_msgid(domain=self.user.split("@")[-1])
        msg.set_content(body or "")
        for path in attachments or []:
            ctype, _ = mimetypes.guess_type(path)
            maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
            with open(path, "rb") as handle:
                msg.add_attachment(handle.read(), maintype=maintype, subtype=subtype,
                                  filename=os.path.basename(path))
        return msg

    def send(self, to: str, subject: str, body: str, attachments: list[str] | None = None,
             cc: str = "", bcc: str = "", from_addr: str = "") -> dict[str, Any]:
        """Отправить письмо и положить копию в «Отправленные»."""
        msg = self.build_message(to, subject, body, attachments, cc, bcc, from_addr)
        context = ssl.create_default_context()
        failures: list[str] = []
        for host, port, mode in SMTP_TARGETS:
            try:
                if mode == "ssl":
                    with smtplib.SMTP_SSL(host, port, timeout=60, context=context) as smtp:
                        smtp.login(self.user, self.password)
                        smtp.send_message(msg)
                else:
                    with smtplib.SMTP(host, port, timeout=60) as smtp:
                        smtp.ehlo()
                        smtp.starttls(context=context)
                        smtp.ehlo()
                        smtp.login(self.user, self.password)
                        smtp.send_message(msg)
                break
            except Exception as exc:
                failures.append(f"{host}:{port} — {type(exc).__name__}: {exc}")
        else:
            raise MailError("отправить не удалось: " + "; ".join(failures))

        ok, detail = self.copy_to_sent(msg)
        return {
            "ok": True,
            "message_id": msg["Message-ID"],
            "date": msg["Date"],
            "to": msg["To"],
            "subject": msg["Subject"],
            "sent_copy": ok,
            "sent_copy_detail": detail,
            "attachments": [os.path.basename(p) for p in (attachments or [])],
        }

    def copy_to_sent(self, msg: EmailMessage) -> tuple[bool, str]:
        """Положить копию отправленного письма в «Отправленные»."""
        conn = None
        try:
            conn = self.connect()
            target = self.find_sent_folder(conn)
            if not target:
                return False, "папка «Отправленные» не найдена"
            raw = msg.as_bytes()
            try:
                stamp = email.utils.parsedate_to_datetime(msg["Date"])
            except Exception:
                stamp = None
            if stamp is not None and stamp.tzinfo is None:
                stamp = stamp.astimezone()
            typ, res = conn.append('"' + target + '"', "(\\Seen)", stamp, raw)
            if typ != "OK":
                return False, f"IMAP APPEND: {typ} {res}"
            return True, "копия в «Отправленные»"
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"
        finally:
            self.close(conn)
