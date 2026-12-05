
import argparse
import logging
import sys
import traceback
from pathlib import Path

from prime.hw4.benchmark import compare_databases, format_comparison
from prime.config import Settings, load_settings, redact_secrets
from prime.hw4.data import DataMismatchError, get_postgres_daily, get_user_variant
from prime.hw4.fx import FxRateStore, fetch_rate
from prime.hw4.report import build_and_save_report, format_report, period_for_variant

log = logging.getLogger("prime.hw4")


def setup_logging(log_file: Path) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setLevel(logging.INFO)
    screen_handler = logging.StreamHandler(sys.stderr)
    screen_handler.setLevel(logging.WARNING)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[file_handler, screen_handler],
        force=True,
    )
   
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)


def _resolve_variant(settings: Settings, variant: int | None) -> int:
    return variant if variant is not None else get_user_variant(settings)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="prime-hw4",
        description="Недельная выручка ПРАЙМ, курсы ЦБ и сравнение PostgreSQL/ClickHouse",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    p_variant = commands.add_parser("variant", help="узнать вариант текущего пользователя БД")
    p_variant.set_defaults(command="variant")

    p_report = commands.add_parser(
        "report", help="собрать недельный отчёт с кэшированием курсов ЦБ"
    )
    p_report.add_argument(
        "--variant", type=int,
        help="номер варианта; без него читается из prime.hw3_variants",
    )

    p_compare = commands.add_parser(
        "compare", help="сверить и измерить PostgreSQL и ClickHouse"
    )
    p_compare.add_argument(
        "--variant", type=int,
        help="номер варианта; без него читается из prime.hw3_variants",
    )
    p_compare.add_argument(
        "--repeats", type=int, default=3,
        help="число замеров после прогрева (минимум 3)",
    )

    return parser


def _run_report(settings: Settings, variant: int) -> None:
    period = period_for_variant(variant)
    log.info(
        "Запуск недельного отчёта: вариант=%d, период=%s..%s UTC, валюта=%s",
        period.variant,
        period.start,
        period.end,
        period.currency,
    )

    payments = get_postgres_daily(settings, period.start, period.end_exclusive)
    store = FxRateStore(settings.fx_db_path)
    report_path = settings.report_dir / (
        f"hw4_variant_{period.variant}_{period.start.isoformat()}_{period.end.isoformat()}.csv"
    )
    rows, saved_path = build_and_save_report(
        period,
        payments,
        store,
        report_path,
        rate_fetcher=lambda day, currency: fetch_rate(day, currency, timeout=settings.cbr_timeout),
    )
    print(format_report(period, rows))
    try:
        display_path = saved_path.relative_to(settings.report_dir.parent)
    except ValueError:
        display_path = saved_path
    print(f"\nCSV: {display_path}")
    print(f"Сохранено курсов в локальной SQLite: {store.count()}")
    log.info(
        "Отчёт сохранён: %s; строк=%d; записей курсов=%d",
        saved_path.name, len(rows), store.count(),
    )


def _run_compare(settings: Settings, variant: int, repeats: int) -> None:
    if repeats < 3:
        raise ValueError("--repeats должен быть не меньше 3.")
    period = period_for_variant(variant)
    postgres, clickhouse = compare_databases(period, repeats)
    print(format_comparison(period, postgres, clickhouse))
    log.info("Сверка PostgreSQL и ClickHouse завершена: вариант=%d, дней=7", variant)


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)

    settings = None
    try:
        settings = load_settings()
        setup_logging(settings.log_file)
        if args.command == "variant":
            variant = get_user_variant(settings)
            period = period_for_variant(variant)
            print(
                f"Вариант {variant}: {period.start:%d.%m.%Y}–{period.end:%d.%m.%Y}, "
                f"валюта {period.currency}."
            )
        elif args.command == "report":
            _run_report(settings, _resolve_variant(settings, args.variant))
        elif args.command == "compare":
            _run_compare(settings, _resolve_variant(settings, args.variant), args.repeats)
        else:  # pragma: no cover - argparse не пропустит неизвестную команду
            parser.error("неизвестная команда")
    except DataMismatchError as error:
        logging.getLogger("prime.hw4").error("%s", error)
        parser.exit(1, f"Ошибка сверки: {error}\n")
    except Exception as error:
        # Полный traceback полезен для диагностики, но перед записью в журнал
        # маскируем DSN и пароль ClickHouse.
        logger_for_error = logging.getLogger("prime.hw4")
        safe_trace = redact_secrets(
            "".join(traceback.format_exception(error)),
            dsn=settings.prime_dsn if settings else "",
            password=settings.ch_password if settings else "",
        )
        logger_for_error.error(
            "Запуск завершился ошибкой (%s):\n%s",
            type(error).__name__, safe_trace,
        )
        parser.exit(
            1,
            f"Ошибка: {type(error).__name__}. "
            "Подробности без секретов — в logs/prime.log.\n",
        )


if __name__ == "__main__":
    main()
