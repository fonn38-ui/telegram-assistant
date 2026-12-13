"""Настройки бота: всё приходит из переменных окружения.

В облаке (Amvera) переменные задаются в настройках приложения, локально - в .env
или в окружении запуска. Секреты (токен бота, пароль почты) в коде не хранятся.
"""
from __future__ import annotations

import base64
import os
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = PROJECT_DIR / "data"

# В облаке Amvera постоянное хранилище смонтировано в /data - там должны
# лежать база и файлы, иначе они пропадут при каждой пересборке.
if os.path.isdir("/data"):
    DEFAULT_DATA_DIR = Path("/data")


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _bool(name: str, default: bool = False) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on", "да")


def _secret(name: str, default: str = "") -> str:
    """Прочитать секрет.

    В облаке значение может содержать спецсимволы (двоеточие, кавычки),
    из-за которых платформа отказывается разворачивать проект. Поэтому
    секрет можно передать рядом в base64: переменная с именем NAME_B64.
    """
    encoded = (os.environ.get(name + "_B64") or "").strip()
    if encoded:
        try:
            return base64.b64decode(encoded).decode("utf-8")
        except Exception:  # noqa: BLE001
            pass
    return _env(name, default)


@dataclass
class Config:
    """Собранная конфигурация бота."""

    telegram_token: str = ""
    telegram_api_base: str = "https://api.telegram.org"
    telegram_proxy: str = ""

    mail_user: str = "fonn@list.ru"
    mail_pass: str = ""
    mail_imap_host: str = "imap.mail.ru"
    mail_imap_port: int = 993

    data_dir: Path = field(default_factory=lambda: DEFAULT_DATA_DIR)
    owner_chat_id: str = ""
    timezone: str = "Europe/Moscow"

    ai_base_url: str = "https://inference.waw0.amvera.ru/v1"
    ai_token: str = ""
    ai_model: str = "gpt-4.1"

    # Мозги по подписке MiniMax Code: OAuth-токен + адрес обновления.
    minimax_base_url: str = "https://agent.minimax.io/mavis/api/v1/llm/v1"
    minimax_model: str = "MiniMax-M4"
    minimax_oauth_token: str = ""
    minimax_oauth_refresh: str = ""
    minimax_oauth_refresh_url: str = "https://account.minimax.io/oauth2/token"
    minimax_oauth_client_id: str = "mcode-public"
    minimax_oauth_audience: str = "agent-backend"
    minimax_oauth_scope: str = "agent.default"

    # Распознавание речи (для голосовых сообщений).
    asr_url: str = ""
    asr_key: str = ""
    asr_model: str = "whisper-large-v3-turbo"
    asr_language: str = "ru"

    public_url: str = ""
    drop_key: str = ""
    http_port: int = 80

    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> "Config":
        cfg = cls()
        cfg.telegram_token = _secret("TELEGRAM_TOKEN") or _secret("BOT_TOKEN")
        cfg.telegram_api_base = _env("TELEGRAM_API_BASE", "https://api.telegram.org")
        cfg.telegram_proxy = _env("TELEGRAM_PROXY")
        cfg.mail_user = _env("MAIL_USER", "fonn@list.ru")
        cfg.mail_pass = _secret("MAIL_PASS")
        cfg.mail_imap_host = _env("MAIL_IMAP_HOST", "imap.mail.ru")
        cfg.mail_imap_port = int(_env("MAIL_IMAP_PORT", "993") or 993)
        cfg.data_dir = Path(_env("DATA_DIR", str(DEFAULT_DATA_DIR)))
        cfg.owner_chat_id = _env("OWNER_CHAT_ID")
        cfg.timezone = _env("TZ", "Europe/Moscow")
        cfg.ai_base_url = _env("AI_BASE_URL", "https://inference.waw0.amvera.ru/v1")
        cfg.ai_token = _secret("AI_TOKEN")
        cfg.ai_model = _env("AI_MODEL", "gpt-4.1")
        cfg.minimax_base_url = _env("MINIMAX_BASE_URL", "https://agent.minimax.io/mavis/api/v1/llm/v1")
        cfg.minimax_model = _env("MINIMAX_MODEL", "MiniMax-M4")
        cfg.minimax_oauth_token = _secret("MINIMAX_OAUTH_TOKEN")
        cfg.minimax_oauth_refresh = _secret("MINIMAX_OAUTH_REFRESH")
        cfg.minimax_oauth_refresh_url = _env("MINIMAX_OAUTH_REFRESH_URL",
                                             "https://account.minimax.io/oauth2/token")
        cfg.minimax_oauth_client_id = _env("MINIMAX_OAUTH_CLIENT_ID", "mcode-public")
        cfg.minimax_oauth_audience = _env("MINIMAX_OAUTH_AUDIENCE", "agent-backend")
        cfg.minimax_oauth_scope = _env("MINIMAX_OAUTH_SCOPE", "agent.default")
        cfg.asr_url = _env("ASR_URL")
        cfg.asr_key = _secret("ASR_KEY")
        cfg.asr_model = _env("ASR_MODEL", "whisper-large-v3-turbo")
        cfg.asr_language = _env("ASR_LANGUAGE", "ru")
        cfg.public_url = _env("PUBLIC_URL").rstrip("/")
        cfg.drop_key = _secret("DROP_KEY")
        cfg.http_port = int(_env("PORT", "80") or 80)
        cfg.log_level = _env("LOG_LEVEL", "INFO").upper()
        return cfg

    # -- производные значения -------------------------------------------------

    @property
    def db_path(self) -> Path:
        return self.data_dir / "assistant.sqlite3"

    @property
    def files_dir(self) -> Path:
        return self.data_dir / "files"

    @property
    def mail_ready(self) -> bool:
        return bool(self.mail_pass)

    @property
    def ai_ready(self) -> bool:
        return bool(self.ai_token)

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.files_dir.mkdir(parents=True, exist_ok=True)
