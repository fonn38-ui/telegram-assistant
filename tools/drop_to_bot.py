"""Отправить файл с этого компьютера в «Ящик» бота.

    python tools/drop_to_bot.py "C:\\Users\\User\\Desktop\\смета.pdf"
    python tools/drop_to_bot.py --config "C:\\Users\\User\\Desktop\\drop-config.json" файл.pdf

Настройки (адрес бота и ключ) берутся из файла drop-config.json рядом со
скриптом, либо из переменных DROP_URL и DROP_KEY. После загрузки бот сам
напишет в Telegram, что файл принят.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = SCRIPT_DIR / "drop-config.json"


def load_settings() -> tuple[str, str]:
    url = (os.environ.get("DROP_URL") or "").strip().rstrip("/")
    key = (os.environ.get("DROP_KEY") or "").strip()
    config_path = Path(os.environ.get("DROP_CONFIG", DEFAULT_CONFIG))
    if config_path.exists():
        with open(config_path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
        url = url or (data.get("url") or "").rstrip("/")
        key = key or (data.get("key") or "")
    if not url or not key:
        print("Не заданы адрес бота или ключ.", file=sys.stderr)
        print("Создайте файл drop-config.json рядом со скриптом:", file=sys.stderr)
        print('  {"url": "https://<домен>", "key": "<ключ>"}', file=sys.stderr)
        sys.exit(2)
    return url, key


def upload(url: str, key: str, path: Path) -> None:
    size = path.stat().st_size
    request = urllib.request.Request(
        f"{url}/drop",
        data=path.read_bytes(),
        headers={
            "Content-Type": "application/octet-stream",
            # Заголовки X-Drop-Key, X-Box-Key и X-File-Key шлюз Amvera
            # отклоняет с ошибкой 503, поэтому ключ идёт под другим именем.
            "X-Session-Token": key,
            # Имя файла кодируем: HTTP-заголовки не принимают кириллицу.
            "X-File-Name": quote(path.name, safe=""),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            answer = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:200]
        print(f"Ошибка {exc.code}: {detail}", file=sys.stderr)
        sys.exit(1)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"Не удалось отправить файл: {exc}", file=sys.stderr)
        sys.exit(1)
    print(f"Файл «{path.name}» ({size // 1024} КБ) отправлен. Ответ сервера: {answer}")
    print("Бот напишет вам в Telegram, под каким номером он сохранён.")


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    config_arg = None
    for index, item in enumerate(sys.argv):
        if item == "--config" and index + 1 < len(sys.argv):
            config_arg = sys.argv[index + 1]
    if config_arg:
        os.environ["DROP_CONFIG"] = config_arg
    if not args:
        print(__doc__)
        return 1
    url, key = load_settings()
    for argument in args:
        path = Path(argument)
        if not path.exists():
            print(f"Файл не найден: {path}", file=sys.stderr)
            continue
        upload(url, key, path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
