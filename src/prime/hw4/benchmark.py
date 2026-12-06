"""Сравнение PostgreSQL и ClickHouse."""

import json
import logging

import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

from prime.hw4.data import DailyPayment, DataMismatchError
from prime.hw4.report import VariantPeriod

log = logging.getLogger(__name__)


def _parse_worker_result(stdout: str, database: str) -> dict[str, Any]:
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            result = json.loads(line)
        except json.JSONDecodeError:
            continue
        if result.get("database") == database:
            return result
    raise RuntimeError(f"Процесс замера {database} не вернул структурированный результат.")


def _run_worker(database: str, period: VariantPeriod, repeats: int) -> dict[str, Any]:
    command = [
        sys.executable,
        "-m",
        "prime.hw4.benchmark_worker",
        "--database",
        database,
        "--variant",
        str(period.variant),
        "--repeats",
        str(repeats),
    ]
    completed = subprocess.run(
        command,
        cwd=Path(__file__).resolve().parents[3],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if completed.returncode != 0:
        log.error("Изолированный процесс %s завершился с кодом %d.", database, completed.returncode)
        if completed.stderr.strip():
            log.error(
                "Диагностика процесса %s:\n%s",
                database,
                completed.stderr.strip(),
            )
        raise RuntimeError(
            f"Не удалось измерить {database}. Проверьте .env и logs/prime.log; "
            "секреты в консоль не выводятся."
        )
    return _parse_worker_result(completed.stdout, database)


def _rows_from_json(rows: list[dict[str, Any]]) -> list[DailyPayment]:
    return [
        DailyPayment(
            day=date.fromisoformat(row["day"]),
            attempts=int(row["attempts"]),
            successful=int(row["successful"]),
            revenue_kopecks=int(row["revenue_kopecks"]),
        )
        for row in rows
    ]


def assert_same_results(postgres: list[DailyPayment], clickhouse: list[DailyPayment]) -> None:
    """Сверить каждый день и остановиться на первой дате расхождения."""
    pg_by_day = {row.day: row for row in postgres}
    ch_by_day = {row.day: row for row in clickhouse}
    for day in sorted(set(pg_by_day) | set(ch_by_day)):
        pg = pg_by_day.get(day)
        ch = ch_by_day.get(day)
        if pg is None or ch is None:
            raise DataMismatchError(
                f"Расхождение за {day.isoformat()}: строка есть только в "
                f"{'ClickHouse' if pg is None else 'PostgreSQL'}."
            )
        for field in ("attempts", "successful", "revenue_kopecks"):
            pg_value = getattr(pg, field)
            ch_value = getattr(ch, field)
            if pg_value != ch_value:
                raise DataMismatchError(
                    f"Расхождение за {day.isoformat()} по {field}: "
                    f"PostgreSQL={pg_value}, ClickHouse={ch_value}. Сравнение остановлено."
                )


def compare_databases(
    period: VariantPeriod, repeats: int = 3
) -> tuple[dict[str, Any], dict[str, Any]]:
    if repeats < 3:
        raise ValueError("Для замеров нужно минимум три повтора на каждую базу.")

    # Сначала один процесс целиком завершается, затем запускается второй:
    # peak RSS одного драйвера не загрязняет измерение другого.
    postgres = _run_worker("postgres", period, repeats)
    clickhouse = _run_worker("clickhouse", period, repeats)

    assert_same_results(_rows_from_json(postgres["rows"]), _rows_from_json(clickhouse["rows"]))
    return postgres, clickhouse


def format_comparison(
    period: VariantPeriod, postgres: dict[str, Any], clickhouse: dict[str, Any]
) -> str:
    lines = [
        (
            f"Сравнение хранилищ — вариант {period.variant}, "
            f"{period.start:%d.%m.%Y}–{period.end:%d.%m.%Y} UTC"
        ),
        "Показатели сверены по всем семи датам: attempts, successful, revenue_kopecks совпали.",
        "",
        "База         Повторы, мс                       Медиана, мс   Пик RSS, МиБ",
        "-" * 79,
    ]
    for title, result in (("PostgreSQL", postgres), ("ClickHouse", clickhouse)):
        runs = ", ".join(f"{value:.3f}" for value in result["times_ms"])
        lines.append(
            f"{title:<12} {runs:<34} {result['median_ms']:>11.3f} {result['peak_mib']:>14.3f}"
        )
    lines.extend(
        [
            "",
            "RSS - пиковая резидентная память Python-процесса вместе с драйвером, "
            "не память сервера БД.",
            "Для воспроизводимости: прогрев одним запросом, затем повторы; "
            "процессы изолированы.",
        ]
    )
    return "\n".join(lines)
