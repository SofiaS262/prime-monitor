
from datetime import date
from decimal import Decimal

import pytest
import requests

from prime.hw4.data import DailyPayment, DataMismatchError, complete_week, query_postgres, query_clickhouse
from prime.hw4.fx import FxRate, FxRateStore, RateUnavailableError, fetch_rate, parse_rate_xml
from prime.hw4.report import build_weekly_rows, period_for_variant
from prime.hw4.benchmark import assert_same_results


XML = b'''<?xml version="1.0" encoding="windows-1251"?>
<ValCurs Date="12.04.2025" name="Foreign Currency Market">
  <Valute ID="R01235"><NumCode>840</NumCode><CharCode>USD</CharCode>
    <Nominal>1</Nominal><Name>US Dollar</Name><Value>85,0000</Value><VunitRate>85,0000</VunitRate>
  </Valute>
  <Valute ID="R01375"><NumCode>156</NumCode><CharCode>CNY</CharCode>
    <Nominal>1</Nominal><Name>Chinese Yuan</Name><Value>11,5000</Value><VunitRate>11,5000</VunitRate>
  </Valute>
  <Valute ID="R01820"><NumCode>392</NumCode><CharCode>JPY</CharCode>
    <Nominal>100</Nominal><Name>Japanese Yen</Name><Value>55,0000</Value><VunitRate>0,5500</VunitRate>
  </Valute>
</ValCurs>'''


class FakeResponse:
    def __init__(self, status_code: int, content: bytes = b"", headers=None, reason=""):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}
        self.reason = reason

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def get(self, *args, **kwargs):
        self.calls += 1
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def sample_payments(period):
    return [
        DailyPayment(day=day, attempts=5, successful=3, revenue_kopecks=123456)
        for day in period.days
    ]


def valid_rate(day, currency):
    # За воскресенье ЦБ может прислать субботнюю дату; это нормальный случай.
    cbr_day = date(2025, 4, 12) if day.weekday() == 6 else day
    return FxRate(day, cbr_day, currency, Decimal("85.0000"))


def test_variant_week_and_currency_mapping():
    p1 = period_for_variant(1)
    assert p1.start == date(2025, 4, 7)
    assert p1.end == date(2025, 4, 13)
    assert p1.currency == "USD"

    p3 = period_for_variant(3)
    assert p3.start == date(2025, 4, 9)
    assert p3.end == date(2025, 4, 15)
    assert p3.currency == "JPY"

    with pytest.raises(ValueError):
        period_for_variant(0)


def test_complete_week_adds_zero_rows():
    rows = complete_week(
        [(date(2025, 4, 7), 4, 2, 30000), (date(2025, 4, 9), 1, 1, 10000)],
        date(2025, 4, 7),
    )
    assert len(rows) == 7
    assert rows[0].attempts == 4
    assert rows[1].attempts == 0
    assert rows[1].successful == 0
    assert rows[1].revenue_kopecks == 0


def test_parse_rate_xml_uses_vunitrate_and_preserves_cbr_date():
    rate = parse_rate_xml(XML, date(2025, 4, 13), "JPY")
    assert rate.on_date == date(2025, 4, 13)
    assert rate.cbr_date == date(2025, 4, 12)
    assert rate.rub_per_unit == Decimal("0.5500")


def test_503_is_retried_three_times_then_returns_missing_rate():
    session = FakeSession(
        [
            FakeResponse(503, reason="Service Unavailable"),
            FakeResponse(503, reason="Service Unavailable"),
            FakeResponse(503, reason="Service Unavailable"),
        ]
    )
    pauses = []
    with pytest.raises(RateUnavailableError) as error:
        fetch_rate(
            date(2025, 4, 13),
            "JPY",
            session=session,
            sleep=pauses.append,
        )
    assert session.calls == 3
    assert pauses == [1.0, 2.0]
    assert error.value.attempts == 3
    assert "503" in error.value.reason


def test_403_is_not_retried():
    session = FakeSession([FakeResponse(403, reason="Forbidden")])
    pauses = []
    with pytest.raises(RateUnavailableError) as error:
        fetch_rate(
            date(2025, 4, 13),
            "JPY",
            session=session,
            sleep=pauses.append,
        )
    assert session.calls == 1
    assert pauses == []
    assert error.value.attempts == 1
    assert error.value.reason == "HTTP 403 Forbidden"


def test_retry_after_header_is_respected():
    session = FakeSession(
        [
            FakeResponse(429, headers={"Retry-After": "3"}, reason="Too Many Requests"),
            FakeResponse(200, content=XML),
        ]
    )
    pauses = []
    rate = fetch_rate(
        date(2025, 4, 13),
        "JPY",
        session=session,
        sleep=pauses.append,
    )
    assert session.calls == 2
    assert pauses == [3.0]
    assert rate.rub_per_unit == Decimal("0.5500")


def test_failed_rate_does_not_remove_ruble_revenue_and_retries_only_missing_day(tmp_path):
    period = period_for_variant(3)
    selected_day = period.days[2]
    store = FxRateStore(tmp_path / "fx.sqlite")
    should_fail = True
    calls = []

    def fetcher(day, currency):
        nonlocal should_fail
        calls.append(day)
        if day == selected_day and should_fail:
            raise RateUnavailableError(day, "HTTP 503 Service Unavailable", 3)
        return valid_rate(day, currency)

    first = build_weekly_rows(period, sample_payments(period), store, rate_fetcher=fetcher)
    assert len(first) == 7
    missed = first[2]
    assert missed.day == selected_day
    assert missed.revenue_kopecks == 123456
    assert missed.revenue_in_currency is None
    assert "503" in missed.fx_status
    assert store.count() == 6
    assert len(calls) == 7

    # На втором запуске успешные шесть курсов читаются из SQLite,
    # а повторяется только день, который не удалось загрузить.
    calls.clear()
    should_fail = False
    second = build_weekly_rows(period, sample_payments(period), store, rate_fetcher=fetcher)
    assert calls == [selected_day]
    assert second[2].revenue_in_currency == Decimal("14.52")
    assert store.count() == 7

    # Полный повтор уже не обращается к источнику.
    calls.clear()
    third = build_weekly_rows(period, sample_payments(period), store, rate_fetcher=fetcher)
    assert calls == []
    assert [row.as_csv_row() for row in second] == [row.as_csv_row() for row in third]
    assert store.count() == 7


def test_403_missing_rate_keeps_all_seven_ruble_rows(tmp_path):
    period = period_for_variant(1)
    selected_day = period.days[0]
    calls = []

    def fetcher(day, currency):
        calls.append(day)
        if day == selected_day:
            raise RateUnavailableError(day, "HTTP 403 Forbidden", 1)
        return valid_rate(day, currency)

    rows = build_weekly_rows(
        period,
        sample_payments(period),
        FxRateStore(tmp_path / "403.sqlite"),
        rate_fetcher=fetcher,
    )
    assert len(rows) == 7
    assert calls.count(selected_day) == 1
    assert rows[0].revenue_kopecks == 123456
    assert rows[0].revenue_in_currency is None
    assert rows[1].revenue_in_currency is not None


def test_sqlite_upsert_does_not_create_duplicates(tmp_path):
    store = FxRateStore(tmp_path / "fx.sqlite")
    day = date(2025, 4, 7)
    store.upsert(FxRate(day, day, "USD", Decimal("85.0000")))
    store.upsert(FxRate(day, day, "USD", Decimal("86.0000")))
    assert store.count() == 1
    assert store.get(day, "USD").rub_per_unit == Decimal("86.0000")


def test_database_comparison_identifies_first_mismatch_date():
    day = date(2025, 4, 7)
    left = [DailyPayment(day, 4, 2, 1000)]
    right = [DailyPayment(day, 4, 2, 2000)]
    with pytest.raises(DataMismatchError, match="2025-04-07"):
        assert_same_results(left, right)


def test_timeout_is_retried_three_times():
    session = FakeSession(
        [
            requests.Timeout("connect timeout"),
            requests.Timeout("read timeout"),
            requests.Timeout("read timeout"),
        ]
    )
    pauses = []
    with pytest.raises(RateUnavailableError) as error:
        fetch_rate(
            date(2025, 4, 13),
            "JPY",
            session=session,
            sleep=pauses.append,
        )
    assert session.calls == 3
    assert pauses == [1.0, 2.0]
    assert error.value.attempts == 3
    assert error.value.reason == "Timeout"


def test_postgres_only_settings_do_not_require_clickhouse(monkeypatch, tmp_path):
    from prime import config

    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setenv("PRIME_DSN", "postgresql+psycopg://user:password@host:5432/prime")
    monkeypatch.delenv("CH_HOST", raising=False)
    monkeypatch.delenv("CH_USER", raising=False)
    monkeypatch.delenv("CH_USERNAME", raising=False)
    monkeypatch.delenv("CH_PASSWORD", raising=False)
    monkeypatch.setenv("CH_PORT", "8443")

    settings = config.load_settings()
    assert settings.prime_dsn.startswith("postgresql+psycopg://")
    assert settings.ch_host == ""
    assert settings.ch_password == ""

    with pytest.raises(RuntimeError, match="CH_HOST"):
        config.load_settings(require_clickhouse=True)


def test_redact_secrets_masks_dsn_password_and_clickhouse_password():
    from prime.config import redact_secrets

    dsn = "postgresql+psycopg://alice:pg-secret@db.example:5432/prime"
    message = f"Could not connect to {dsn}; password=ch-secret; url=postgresql://alice:pg-secret@db.example"
    safe = redact_secrets(message, dsn=dsn, password="ch-secret")
    assert "pg-secret" not in safe
    assert "ch-secret" not in safe
    assert "***" in safe
