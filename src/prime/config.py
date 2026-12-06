"""Подключение к учебной базе ПРАЙМ.

Строка подключения живёт в файле .env, а не в коде. Причина простая:
ноутбук вы покажете преподавателю, выложите на GitHub, отправите
однокурснику — и пароль поедет вместе с ним. Файл .env закрыт
в .gitignore и не уедет никуда.
"""

import os
from dataclasses import dataclass, field
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

from dotenv import find_dotenv, load_dotenv
from sqlalchemy import Engine, create_engine


ROOT = Path(__file__).resolve().parents[2]


def get_engine() -> Engine:
    """Вернуть движок SQLAlchemy к базе ПРАЙМ.

    Файл .env ищется вверх по дереву от текущей папки, поэтому функция
    работает и из корня проекта, и из notebooks/.
    """
    load_dotenv(find_dotenv(usecwd=True))

    dsn = os.environ.get("PRIME_DSN")
    if not dsn:
        raise RuntimeError(
            "Не найдена переменная PRIME_DSN. "
            "Скопируйте .env.example в .env и впишите строку, "
            "которую выдал бот курса по команде /db."
        )

    return create_engine(dsn)



@dataclass(frozen=True)
class Settings:
    data_dir: Path
    # repr=False: токен не печатается, даже если напечатать настройки целиком
    prime_dsn: str = field(repr=False)
    ch_host: str
    ch_port: int
    ch_user: str
    ch_password: str = field(repr=False)
    ch_database: str
    fx_db_path: Path
    report_dir: Path
    log_file: Path
    cbr_timeout: float = 5.0



def load_settings(*, require_clickhouse: bool = False) -> Settings:
    load_dotenv(ROOT / ".env")

    prime_dsn = os.getenv("PRIME_DSN", "").strip()
    ch_host = os.getenv("CH_HOST", "").strip()
    ch_user = (os.getenv("CH_USER") or os.getenv("CH_USERNAME") or "").strip()
    ch_password = os.getenv("CH_PASSWORD", "")
    ch_database = os.getenv("CH_DATABASE", "prime").strip()

    if not prime_dsn:
        raise RuntimeError("Не задана переменная PRIME_DSN.")

    if require_clickhouse:
        required = {
            "CH_HOST": ch_host,
            "CH_USER": ch_user,
            "CH_PASSWORD": ch_password,
            "CH_PORT": os.getenv("CH_PORT", "").strip(),
        }
        missing = [name for name, value in required.items() if not value]

        if missing:
            raise RuntimeError(
                f"Не заданы настройки ClickHouse: {', '.join(missing)}."
            )

    return Settings(
        data_dir=ROOT / "data",
        prime_dsn=prime_dsn,
        ch_host=ch_host,
        ch_port=int(os.getenv("CH_PORT", "")) if os.getenv("CH_PORT", "") else 8443,
        ch_user=ch_user,
        ch_password=ch_password,
        ch_database=ch_database,
        fx_db_path=ROOT / os.getenv("FX_DB_PATH", "data/fx.db"),
        report_dir=ROOT / os.getenv("REPORT_DIR", "reports"),
        log_file=ROOT / os.getenv("LOG_FILE", "logs/prime.log"),
        cbr_timeout=float(os.getenv("CBR_TIMEOUT", 5.0)),
    )

def redact_secrets(message: str, *, dsn: str = "", password: str = "") -> str:
    """Убрать пароли из диагностического сообщения перед записью в лог."""
    for secret in (dsn, password):
        if secret:
            message = message.replace(secret, "***")

    message = re.sub(r"(?i)(://[^:/@\s]+:)[^/@\s]+(@)", r"\1***\2", message)
    message = re.sub(r"(?i)(password\s*[=:]\s*)[^\s,;]+", r"\1***", message)
    if dsn:
        try:
            password_in_url = urlsplit(dsn).password
            if password_in_url:
                message = message.replace(password_in_url, "***")
                message = message.replace(unquote(password_in_url), "***")
        except ValueError:
            pass
    return message