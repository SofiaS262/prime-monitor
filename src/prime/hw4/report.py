
import csv
from dataclasses import dataclass
import logging
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Callable, Iterable

from prime.hw4.data import DailyPayment
from prime.hw4.fx import FxRate, FxRateStore, RateUnavailableError, fetch_rate


BASE_DATE = date(2025, 4, 7)
CURRENCIES = ("USD", "CNY", "JPY")


@dataclass(frozen=True, slots=True)
class VariantPeriod:
    variant: int
    start: date
    end: date
    currency: str

    @property
    def end_exclusive(self) -> date:
        return self.end + timedelta(days=1)

    @property
    def days(self) -> tuple[date, ...]:
        return tuple(self.start + timedelta(days=offset) for offset in range(7))


def period_for_variant(variant: int) -> VariantPeriod:
    """Рассчитать неделю и валюту по номеру варианта из README ДЗ-4."""
    if isinstance(variant, bool) or not isinstance(variant, int) or variant < 1:
        raise ValueError("Номер варианта должен быть положительным целым числом.")
    start = BASE_DATE + timedelta(days=variant - 1)
    return VariantPeriod(variant, start, start + timedelta(days=6), CURRENCIES[(variant - 1) % 3])


@dataclass(frozen=True, slots=True)
class WeeklyReportRow:
    day: date
    attempts: int
    successful: int
    revenue_kopecks: int
    currency: str
    cbr_date: date | None
    rub_per_unit: Decimal | None
    revenue_in_currency: Decimal | None
    fx_status: str

    def as_csv_row(self) -> dict[str, str | int]:
        return {
            "day": self.day.isoformat(),
            "attempts": self.attempts,
            "successful": self.successful,
            "revenue_kopecks": self.revenue_kopecks,
            "currency": self.currency,
            "cbr_date": self.cbr_date.isoformat() if self.cbr_date else "",
            "rate_rub_per_unit": str(self.rub_per_unit) if self.rub_per_unit is not None else "",
            "revenue_in_currency": (
                f"{self.revenue_in_currency:.2f}"
                if self.revenue_in_currency is not None else ""
            ),
            "fx_status": self.fx_status,
        }


log = logging.getLogger(__name__)
CURRENCY_PRECISION = Decimal("0.01")


def _revenue_in_currency(revenue_kopecks: int, rate: Decimal) -> Decimal:
    rubles = Decimal(revenue_kopecks) / Decimal(100)
    return (rubles / rate).quantize(CURRENCY_PRECISION, rounding=ROUND_HALF_UP)


def build_weekly_rows(
    period: VariantPeriod,
    payments: Iterable[DailyPayment],
    store: FxRateStore,
    *,
    rate_fetcher: Callable[[date, str], FxRate] | None = None,
) -> list[WeeklyReportRow]:
    """Присоединить курсы ЦБ; запросить только отсутствующие в SQLite даты."""
    fetcher = rate_fetcher or fetch_rate
    payments_by_day = {item.day: item for item in payments}
    expected_days = period.days
    if set(payments_by_day) != set(expected_days):
        missing = sorted(set(expected_days) - set(payments_by_day))
        extra = sorted(set(payments_by_day) - set(expected_days))
        raise ValueError(f"Для отчёта нужны ровно семь дней. Нет: {missing}; лишние: {extra}.")

    cached = store.get_many(expected_days, period.currency)
    rows: list[WeeklyReportRow] = []

    for day in expected_days:
        payment = payments_by_day[day]
        rate = cached.get(day)
        fx_status = "OK"

        if rate is None:
            try:
                rate = fetcher(day, period.currency)
                if rate.on_date != day or rate.currency != period.currency:
                    raise ValueError(
                        "Загрузчик вернул курс не на запрошенную дату или не той валюты."
                    )
                store.upsert(rate)
            except RateUnavailableError as error:
                rate = None
                fx_status = f"курс недоступен: {error.reason}; попыток: {error.attempts}"
                log.warning("Курс %s за %s пропущен: %s", period.currency, day, fx_status)
            except (ValueError, OSError) as error:
                rate = None
                fx_status = f"ошибка курса: {type(error).__name__}: {error}"
                log.warning("Курс %s за %s пропущен: %s", period.currency, day, fx_status)

        if rate is None:
            cbr_date = None
            rub_per_unit = None
            revenue_currency = None
        else:
            cbr_date = rate.cbr_date
            rub_per_unit = rate.rub_per_unit
            revenue_currency = _revenue_in_currency(payment.revenue_kopecks, rate.rub_per_unit)

        rows.append(
            WeeklyReportRow(
                day=day,
                attempts=payment.attempts,
                successful=payment.successful,
                revenue_kopecks=payment.revenue_kopecks,
                currency=period.currency,
                cbr_date=cbr_date,
                rub_per_unit=rub_per_unit,
                revenue_in_currency=revenue_currency,
                fx_status=fx_status,
            )
        )
    return rows


def save_report_csv(rows: Iterable[WeeklyReportRow], path: Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "day",
        "attempts",
        "successful",
        "revenue_kopecks",
        "currency",
        "cbr_date",
        "rate_rub_per_unit",
        "revenue_in_currency",
        "fx_status",
    ]
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(row.as_csv_row() for row in rows)
    return path


def format_report(period: VariantPeriod, rows: Iterable[WeeklyReportRow]) -> str:
    lines = [
        f"ПРАЙМ — недельная выручка, вариант {period.variant}",
        f"Период: {period.start:%d.%m.%Y}–{period.end:%d.%m.%Y} (UTC); валюта: {period.currency}",
        "",
        (
            "День       Попытки  Успешно  Выручка, ₽   Дата курса  ₽ за 1 ед.  "
            f"Выручка, {period.currency}  Статус"
        ),
        "-" * 112,
    ]
    for row in rows:
        rubles = Decimal(row.revenue_kopecks) / Decimal(100)
        date_text = row.cbr_date.strftime("%d.%m.%Y") if row.cbr_date else "—"
        rate_text = f"{row.rub_per_unit:.4f}" if row.rub_per_unit is not None else "—"
        currency_revenue = (
            f"{row.revenue_in_currency:.2f}"
            if row.revenue_in_currency is not None else "—"
        )
        status = "OK" if row.fx_status == "OK" else row.fx_status
        lines.append(
            f"{row.day:%d.%m.%Y}  {row.attempts:>7}  {row.successful:>7}  "
            f"{rubles:>11,.2f}  {date_text:>10}  {rate_text:>10}  {currency_revenue:>14}  {status}"
        )
    return "\n".join(lines)


def build_and_save_report(
    period: VariantPeriod,
    payments: list[DailyPayment],
    store: FxRateStore,
    report_path: Path,
    *,
    rate_fetcher: Callable[[date, str], FxRate] | None = None,
) -> tuple[list[WeeklyReportRow], Path]:
    rows = build_weekly_rows(period, payments, store, rate_fetcher=rate_fetcher)
    saved = save_report_csv(rows, report_path)
    return rows, saved
