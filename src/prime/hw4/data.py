

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import Connection

from prime.config import Settings


@dataclass(frozen=True, slots=True)
class DailyPayment:
    day: date
    attempts: int
    successful: int
    revenue_kopecks: int

    def as_dict(self) -> dict[str, object]:
        return {
            "day": self.day.isoformat(),
            "attempts": self.attempts,
            "successful": self.successful,
            "revenue_kopecks": self.revenue_kopecks,
        }


class DataMismatchError(RuntimeError):
    """Результаты PostgreSQL и ClickHouse расходятся."""


POSTGRES_SQL = text("""
    SELECT
        (paid_at AT TIME ZONE 'UTC')::date AS day,
        COUNT(*)::bigint AS attempts,
        COUNT(*) FILTER (WHERE status = 'success')::bigint AS successful,
        COALESCE(
            ROUND(SUM(amount) FILTER (WHERE status = 'success') * 100),
            0
        )::bigint AS revenue_kopecks
    FROM prime.payments
    WHERE paid_at >= :start_utc
      AND paid_at < :end_utc
    GROUP BY (paid_at AT TIME ZONE 'UTC')::date
    ORDER BY day
""")

CLICKHOUSE_SQL = """
SELECT
    toDate(toTimeZone(paid_at, 'UTC')) AS day,
    count() AS attempts,
    countIf(status = 'success') AS successful,
    toInt64(round(sumIf(amount, status = 'success') * 100)) AS revenue_kopecks
FROM prime.payments
WHERE paid_at >= {start_utc:DateTime64(6, 'UTC')}
  AND paid_at < {end_utc:DateTime64(6, 'UTC')}
GROUP BY day
ORDER BY day
"""


def utc_bounds(
    start: date,
    end_exclusive: date,
) -> tuple[datetime, datetime]:
    """Преобразовать календарные границы в timezone-aware UTC datetimes."""
    return (
        datetime.combine(start, time.min, tzinfo=timezone.utc),
        datetime.combine(end_exclusive, time.min, tzinfo=timezone.utc),
    )


def create_postgres_engine(settings: Settings) -> Engine:
    """Создать движок SQLAlchemy для PostgreSQL."""
    dsn = settings.prime_dsn

    if dsn.startswith("postgresql://"):
        dsn = dsn.replace(
            "postgresql://",
            "postgresql+psycopg://",
            1,
        )

    return create_engine(
        dsn,
        pool_pre_ping=True,
        pool_recycle=300,
    )


def get_clickhouse_client(settings: Settings) -> Any:
    import clickhouse_connect

    return clickhouse_connect.get_client(
        host=settings.ch_host,
        port=settings.ch_port,
        username=settings.ch_user,
        password=settings.ch_password,
        database=settings.ch_database,
        secure=True,
    )


def _as_date(value: Any) -> date:
    """Привести полученное из БД значение к календарной дате."""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).date()
        return value.date()

    if isinstance(value, date):
        return value

    return date.fromisoformat(str(value))


def complete_week(
    records: Iterable[Any],
    start: date,
) -> list[DailyPayment]:
    """Вернуть семь дневных записей, заполняя отсутствующие нулями."""
    payments: dict[date, DailyPayment] = {}

    for record in records:
        if isinstance(record, Mapping):
            values = (
                record["day"],
                record["attempts"],
                record["successful"],
                record["revenue_kopecks"],
            )
        else:
            values = record

        day, attempts, successful, revenue_kopecks = values
        day = _as_date(day)

        if not 0 <= (day - start).days < 7:
            raise ValueError(f"Дата {day} находится вне отчётной недели.")

        if day in payments:
            raise ValueError(f"Повторная запись за {day}.")

        payments[day] = DailyPayment(
            day=day,
            attempts=int(attempts),
            successful=int(successful),
            revenue_kopecks=int(revenue_kopecks),
        )

    return [
        payments.get(
            start + timedelta(days=i),
            DailyPayment(
                day=start + timedelta(days=i),
                attempts=0,
                successful=0,
                revenue_kopecks=0,
            ),
        )
        for i in range(7)
    ]


def query_postgres(
    connection: Connection,
    start: date,
    end_exclusive: date,
) -> list[DailyPayment]:
    """Выполнить дневную агрегацию в PostgreSQL."""
    start_utc, end_utc = utc_bounds(start, end_exclusive)

    records = connection.execute(
        POSTGRES_SQL,
        {
            "start_utc": start_utc,
            "end_utc": end_utc,
        },
    ).mappings().all()

    return complete_week(records, start)


def query_clickhouse(
    client: Any,
    start: date,
    end_exclusive: date,
) -> list[DailyPayment]:
    """Выполнить дневную агрегацию в ClickHouse."""
    start_utc, end_utc = utc_bounds(start, end_exclusive)

    result = client.query(
        CLICKHOUSE_SQL,
        parameters={
            "start_utc_64": start_utc,
            "end_utc_64": end_utc,
        },
    )

    return complete_week(result.result_rows, start)


def get_postgres_daily(
    settings: Settings,
    start: date,
    end_exclusive: date,
) -> list[DailyPayment]:
    """Получить дневную статистику из PostgreSQL."""
    engine = create_postgres_engine(settings)

    try:
        with engine.connect() as connection:
            return query_postgres(connection, start, end_exclusive)
    finally:
        engine.dispose()


def get_user_variant(settings: Settings) -> int:
    """Получить вариант текущего пользователя учебной базы."""
    engine = create_postgres_engine(settings)

    try:
        with engine.connect() as connection:
            variant = connection.execute(
                text("""
                    SELECT variant
                    FROM prime.hw3_variants
                    WHERE login = current_user
                """)
            ).scalar_one_or_none()

        if variant is None:
            raise RuntimeError(
                "Не удалось определить вариант для текущего пользователя."
            )

        return int(variant)
    finally:
        engine.dispose()
