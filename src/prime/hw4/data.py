"""SQL-агрегации в PostgreSQL и ClickHouse."""

from dataclasses import dataclass
from datetime import date, datetime, time, timezone, timedelta
from typing import Any, Iterable, Mapping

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


POSTGRES_SQL = text(
    """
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
    """
)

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


def utc_bounds(start: date, end_exclusive: date) -> tuple[datetime, datetime]:
    """Преобразовать календарные границы в timezone-aware UTC datetimes."""
    return (
        datetime.combine(start, time.min, tzinfo=timezone.utc),
        datetime.combine(end_exclusive, time.min, tzinfo=timezone.utc),
    )


def create_postgres_engine(settings: Settings) -> Engine:
    """Создать SQLAlchemy Engine, используя psycopg из шаблона курса."""
    dsn = settings.prime_dsn
    # Строка из шаблона уже имеет postgresql+psycopg://. Поддержим и обычный
    # postgresql://, чтобы её не пришлось вручную переписывать.
    if dsn.startswith("postgresql://"):
        dsn = dsn.replace("postgresql://", "postgresql+psycopg://", 1)
    return create_engine(dsn, pool_pre_ping=True, pool_recycle=300)


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).date()
        return value.date()
    if isinstance(value, date):
        return value