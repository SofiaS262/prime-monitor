
import argparse
import json
import logging
import statistics
import sys
import traceback
import time
from datetime import date
from typing import Any

from prime.config import Settings, load_settings, redact_secrets
from prime.hw4.data import (
    create_postgres_engine,
    get_clickhouse_client,
    query_clickhouse,
    query_postgres,
)
from prime.hw4.report import period_for_variant

log = logging.getLogger("prime.hw4.benchmark_worker")


def peak_mib() -> float:
    """Пиковый RSS процесса с учётом драйвера."""
    if sys.platform == "win32":
        try:
            import psutil
        except ImportError as error:
            raise RuntimeError(
                "На Windows для peak_mib установите psutil: uv add --dev psutil"
            ) from error
        return psutil.Process().memory_info().peak_wset / 2**20

    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (2**20 if sys.platform == "darwin" else 2**10)


def run_benchmark(
    database: str, settings: Settings, start: date, end_exclusive: date, repeats: int
) -> dict[str, Any]:
    
    samples_ms: list[float] = []

    if database == "postgres":
        engine = create_postgres_engine(settings)
        try:
            with engine.connect() as connection:
                query_postgres(connection, start, end_exclusive)  # прогрев, не входит в замеры
                last_rows = []
                for _ in range(repeats):
                    started = time.perf_counter()
                    last_rows = query_postgres(connection, start, end_exclusive)
                    samples_ms.append((time.perf_counter() - started) * 1000)
        finally:
            engine.dispose()
    elif database == "clickhouse":
        client = get_clickhouse_client(settings)
        try:
            query_clickhouse(client, start, end_exclusive)  # прогрев, не входит в замеры
            last_rows = []
            for _ in range(repeats):
                started = time.perf_counter()
                last_rows = query_clickhouse(client, start, end_exclusive)
                samples_ms.append((time.perf_counter() - started) * 1000)
        finally:
            client.close()
    else:
        raise ValueError(f"Неизвестная БД: {database}.")

    return {
        "database": database,
        "times_ms": [round(value, 3) for value in samples_ms],
        "median_ms": round(statistics.median(samples_ms), 3),
        "peak_mib": round(peak_mib(), 3),
        "rows": [row.as_dict() for row in last_rows],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", choices=("postgres", "clickhouse"), required=True)
    parser.add_argument("--variant", type=int, required=True)
    parser.add_argument("--repeats", type=int, required=True)
    args = parser.parse_args()
    
    if args.repeats < 3:
        parser.error("--repeats должен быть не меньше 3.")

    settings = None
    try:
        settings = load_settings(require_clickhouse=(args.database == "clickhouse"))
        period = period_for_variant(args.variant)
        result = run_benchmark(
            args.database,
            settings,
            period.start,
            period.end_exclusive,
            args.repeats,
        )
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    except Exception as error:
        trace = redact_secrets(
            "".join(traceback.format_exception(error)),
            dsn=settings.prime_dsn if settings else "",
            password=settings.ch_password if settings else "",
        )
        log.error(
            "Замер %s завершился ошибкой (%s):\n%s",
            args.database, type(error).__name__, trace,
        )
        print(f"Ошибка замера {args.database}: {type(error).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
