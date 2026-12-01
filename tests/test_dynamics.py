from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import create_autospec
from uuid import UUID

import pytest

from contracts import AppError, AssetPair, DynamicsResult, ErrorCode, Quote
from dynamics import HourlyDynamicsService, calculate_dynamics
from ports import Clock, QuoteRepository, UnitOfWork


PAIR = AssetPair(UUID(int=1), "BTC", "USD", "crypto")
START = datetime(2026, 11, 30, 12, 15, tzinfo=UTC)
END = START + timedelta(days=1)


def point(timestamp, price, *, source="history", pair_id=PAIR.id, delay=1):
    return Quote(pair_id, Decimal(price), source, timestamp, timestamp + timedelta(minutes=delay))


@pytest.mark.parametrize(
    ("end_price", "change", "percent", "direction"),
    [
        ("125.125", "25.025", "25", "up"),
        ("75.075", "-25.025", "-25", "down"),
        ("100.10", "0", "0", "unchanged"),
    ],
)
def test_dynamics_uses_actual_boundaries_and_extremes(end_price, change, percent, direction):
    first = point(START + timedelta(minutes=45), "100.10")
    last = point((END - timedelta(minutes=15)).astimezone(timezone(timedelta(hours=3))), end_price)
    quotes = [
        point(END + timedelta(seconds=1), "5000"),
        point(START + timedelta(hours=5), "60.025"),
        last,
        point(START - timedelta(seconds=1), "1"),
        point(START + timedelta(hours=2), "650", pair_id=UUID(int=2)),
        point(START + timedelta(hours=10), "140.075"),
        first,
    ]

    result = calculate_dynamics(PAIR.id, START, END, quotes)

    assert result == DynamicsResult(
        pair_id=PAIR.id,
        period_start=first.quoted_at,
        period_end=last.quoted_at,
        start_price=Decimal("100.10"),
        end_price=Decimal(end_price),
        absolute_change=Decimal(change),
        percent_change=Decimal(percent),
        minimum=Decimal("60.025"),
        maximum=Decimal("140.075"),
        direction=direction,
        sample_count=4,
        source="history",
    )
    assert result.period_end.utcoffset() == timedelta(hours=3)


@pytest.mark.parametrize(
    "quotes",
    [
        [],
        [point(START, "100")],
        [point(START + timedelta(hours=1), "100"), point(END, "101")],
        [point(START, "100"), point(END - timedelta(hours=1), "101")],
        [point(START, "100", source="first"), point(END, "101", source="second")],
    ],
    ids=["empty", "single-point", "missing-start", "missing-end", "different-sources"],
)
def test_dynamics_reports_incomplete_history(quotes):
    with pytest.raises(AppError) as caught:
        calculate_dynamics(PAIR.id, START, END, quotes)

    assert caught.value.code is ErrorCode.HISTORY_INCOMPLETE
    assert caught.value.retryable
    assert "за весь выбранный период" in caught.value.user_message


def test_dynamics_prefers_full_coverage_and_deduplicates_points():
    quotes = [
        point(START, "120", delay=2),
        point(START, "1", delay=1),
        point(END, "90"),
        point(START + timedelta(minutes=1), "1", source="other"),
        point(END, "9", source="other"),
    ]

    result = calculate_dynamics(PAIR.id, START, END, quotes)

    assert result.source == "history"
    assert result.start_price == result.maximum == Decimal("120")
    assert result.end_price == result.minimum == Decimal("90")
    assert result.sample_count == 2


@pytest.fixture
def service_and_repository():
    clock = create_autospec(Clock, instance=True)
    clock.now.return_value = END.astimezone(timezone(timedelta(hours=3)))
    uow = create_autospec(UnitOfWork, instance=True)
    uow.quotes = repository = create_autospec(QuoteRepository, instance=True)
    repository.get_pair.return_value = PAIR

    @asynccontextmanager
    async def open_uow():
        yield uow

    return HourlyDynamicsService(open_uow, clock), repository


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [1, 7, 30])
async def test_analyze_reads_the_requested_hourly_window(service_and_repository, days):
    service, repository = service_and_repository
    start = END - timedelta(days=days)
    repository.get_series.return_value = [point(start, "1.25"), point(END, "1.5")]

    result = await service.analyze(PAIR.id, days)

    repository.get_pair.assert_awaited_once_with(PAIR.id)
    repository.get_series.assert_awaited_once_with(PAIR.id, start, END, kind="hour")
    assert result.period_start == start
    assert result.period_end == END
    assert result.percent_change == Decimal("20")


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [0, 3, 31, True])
async def test_analyze_rejects_unsupported_period(service_and_repository, days):
    service, repository = service_and_repository

    with pytest.raises(AppError) as caught:
        await service.analyze(PAIR.id, days)

    assert caught.value.code is ErrorCode.INVALID_NUMBER
    repository.get_pair.assert_not_awaited()


@pytest.mark.asyncio
async def test_analyze_rejects_unknown_pair(service_and_repository):
    service, repository = service_and_repository
    repository.get_pair.return_value = None

    with pytest.raises(AppError) as caught:
        await service.analyze(PAIR.id, 1)

    assert caught.value.code is ErrorCode.INVALID_PAIR
    repository.get_series.assert_not_awaited()
