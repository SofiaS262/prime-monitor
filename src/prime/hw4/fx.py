
import logging
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Iterable

import requests


@dataclass(frozen=True, slots=True)
class FxRate:
    on_date: date
    cbr_date: date
    currency: str
    rub_per_unit: Decimal


class RateUnavailableError(RuntimeError):
    """Курс ЦБ не получен после допустимого числа попыток."""

    def __init__(self, day: date, reason: str, attempts: int) -> None:
        self.day = day
        self.reason = reason
        self.attempts = attempts
        super().__init__(f"{day.isoformat()}: {reason} ({attempts} попыток)")


log = logging.getLogger(__name__)
CBR_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
MAX_ATTEMPTS = 3  # первая попытка включена
RETRYABLE_STATUS = {429}


def _decimal_cbr(value: str | None) -> Decimal:
    if value is None:
        raise ValueError("В XML ЦБ отсутствует числовое поле курса.")
    try:
        return Decimal(value.strip().replace(" ", "").replace(",", "."))
    except InvalidOperation as error:
        raise ValueError(f"Некорректное число в XML ЦБ: {value!r}.") from error


def parse_rate_xml(content: bytes, on_date: date, currency: str) -> FxRate:
    """Разобрать XML-ответ ЦБ. Парсер сам определит windows-1251 из байтов."""
    try:
        root = ET.fromstring(content)
    except ET.ParseError as error:
        raise ValueError("ЦБ вернул некорректный XML.") from error

    source_date = root.get("Date")
    if not source_date:
        raise ValueError("В XML ЦБ отсутствует атрибут Date.")
    try:
        cbr_date = datetime.strptime(source_date, "%d.%m.%Y").date()
    except ValueError as error:
        raise ValueError(f"Некорректный атрибут Date в XML ЦБ: {source_date!r}.") from error

    for item in root.findall("Valute"):
        if item.findtext("CharCode") != currency:
            continue

        # VunitRate — рубли за одну единицу. Если поля нет, используем
        # эквивалент Value / Nominal из самого ответа ЦБ.
        value_per_unit = item.findtext("VunitRate")
        if value_per_unit:
            rate = _decimal_cbr(value_per_unit)
        else:
            value = _decimal_cbr(item.findtext("Value"))
            nominal_text = item.findtext("Nominal")
            if not nominal_text:
                raise ValueError(f"Для {currency} отсутствует Nominal и VunitRate.")
            nominal = _decimal_cbr(nominal_text)
            if nominal == 0:
                raise ValueError(f"Для {currency} Nominal равен нулю.")
            rate = value / nominal
        if rate <= 0:
            raise ValueError(f"Курс {currency} должен быть положительным.")
        return FxRate(
            on_date=on_date,
            cbr_date=cbr_date,
            currency=currency,
            rub_per_unit=rate,
        )

    raise ValueError(f"В ответе ЦБ нет валюты {currency}.")


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(int(value.strip())))
    except (ValueError, TypeError):
        pass
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


def fetch_rate(
    on_date: date,
    currency: str,
    *,
    timeout: float = 5.0,
    session: requests.Session | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> FxRate:

    http = session or requests
    params = {"date_req": on_date.strftime("%d/%m/%Y")}

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = http.get(CBR_URL, params=params, timeout=timeout)
        except (requests.Timeout, requests.ConnectionError) as error:
            reason = type(error).__name__
            if attempt >= MAX_ATTEMPTS:
                log.error("ЦБ: дата %s, %s после %d попыток", on_date, reason, attempt)
                raise RateUnavailableError(on_date, reason, attempt) from error
            wait = float(2 ** (attempt - 1))
            log.warning(
                "ЦБ: дата %s, %s; попытка %d/%d, пауза %.1f с",
                on_date, reason, attempt, MAX_ATTEMPTS, wait,
            )
            sleep(wait)
            continue
        except requests.RequestException as error:
            reason = type(error).__name__
            log.error("ЦБ: дата %s, %s; повтор не выполняется", on_date, reason)
            raise RateUnavailableError(on_date, reason, attempt) from error

        status = response.status_code
        if status == 403:
            reason = "HTTP 403 Forbidden"
            log.error("ЦБ: дата %s, %s; повтор не выполняется", on_date, reason)
            raise RateUnavailableError(on_date, reason, attempt)

        retryable = status in RETRYABLE_STATUS or 500 <= status <= 599
        if retryable:
            reason = f"HTTP {status} {getattr(response, 'reason', '')}".strip()
            if attempt >= MAX_ATTEMPTS:
                log.error("ЦБ: дата %s, %s после %d попыток", on_date, reason, attempt)
                raise RateUnavailableError(on_date, reason, attempt)
            retry_after = _retry_after_seconds(response.headers.get("Retry-After"))
            wait = retry_after if retry_after is not None else float(2 ** (attempt - 1))
            log.warning(
                "ЦБ: дата %s, %s; попытка %d/%d, пауза %.1f с",
                on_date, reason, attempt, MAX_ATTEMPTS, wait,
            )
            sleep(wait)
            continue

        if 400 <= status <= 499:
            reason = f"HTTP {status} {getattr(response, 'reason', '')}".strip()
            log.error("ЦБ: дата %s, %s; повтор не выполняется", on_date, reason)
            raise RateUnavailableError(on_date, reason, attempt)

        try:
            response.raise_for_status()
            return parse_rate_xml(response.content, on_date, currency)
        except (requests.RequestException, ValueError) as error:
            reason = str(error) if isinstance(error, ValueError) else type(error).__name__
            log.error("ЦБ: дата %s, ошибка ответа: %s", on_date, reason)
            raise RateUnavailableError(on_date, reason, attempt) from error

    # Недостижимая ветка нужна для статического анализатора и страховки.
    raise RateUnavailableError(on_date, "неизвестная ошибка загрузки", MAX_ATTEMPTS)


SCHEMA = """
CREATE TABLE IF NOT EXISTS fx_rates (
    on_date   TEXT NOT NULL,
    currency  TEXT NOT NULL,
    cbr_date  TEXT NOT NULL,
    rate      TEXT NOT NULL,
    PRIMARY KEY (on_date, currency)
);
"""


class FxRateStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection, connection:
            connection.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        return connection

    def get(self, on_date: date, currency: str) -> FxRate | None:
        with closing(self._connect()) as connection, connection:
            row = connection.execute(
                """
                SELECT on_date, cbr_date, currency, rate
                FROM fx_rates
                WHERE on_date = ? AND currency = ?
                """,
                (on_date.isoformat(), currency),
            ).fetchone()

        if row is None:
            return None
        return FxRate(
            on_date=date.fromisoformat(row["on_date"]),
            cbr_date=date.fromisoformat(row["cbr_date"]),
            currency=row["currency"],
            rub_per_unit=Decimal(row["rate"]),
        )

    def upsert(self, rate: FxRate) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                INSERT INTO fx_rates (on_date, currency, cbr_date, rate)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (on_date, currency) DO UPDATE SET
                    cbr_date = excluded.cbr_date,
                    rate = excluded.rate
                """,
                (
                    rate.on_date.isoformat(),
                    rate.currency,
                    rate.cbr_date.isoformat(),
                    str(rate.rub_per_unit),
                ),
            )

    def get_many(self, on_dates: Iterable[date], currency: str) -> dict[date, FxRate]:
        return {
            day: rate
            for day in on_dates
            if (rate := self.get(day, currency)) is not None
        }

    def count(self) -> int:
        with closing(self._connect()) as connection, connection:
            return int(connection.execute("SELECT COUNT(*) FROM fx_rates").fetchone()[0])
