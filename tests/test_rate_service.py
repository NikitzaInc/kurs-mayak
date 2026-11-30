"""Tests for MarketRateService daily-cycle caching and miss refresh."""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from contracts import AppError, AssetPair, ErrorCode, Quote, SeriesKind
from market import MarketRateService
from ports import UnitOfWork

NOW = datetime(2026, 11, 30, 17, 0, tzinfo=UTC)
PAIR = AssetPair(UUID(int=10), "USD", "RUB", "fiat")


@dataclass
class FrozenClock:
    value: datetime = NOW

    def now(self) -> datetime:
        return self.value


@dataclass
class FakeQuoteRepo:
    pair: AssetPair | None = PAIR
    cached: Quote | None = None
    saved: list[tuple[list[Quote], SeriesKind]] = field(default_factory=list)

    async def get_pair(self, pair_id: UUID) -> AssetPair | None:
        return self.pair if self.pair and self.pair.id == pair_id else None

    async def latest(self, pair_id: UUID, *, kind: SeriesKind) -> Quote | None:
        return self.cached if kind == "live" else None

    async def get_series(
        self, pair_id: UUID, start: datetime, end: datetime, *, kind: SeriesKind
    ) -> Sequence[Quote]:
        return []

    async def save(self, quotes: Sequence[Quote], *, kind: SeriesKind) -> None:
        self.saved.append((list(quotes), kind))


@dataclass
class MemoryUoW:
    quotes: FakeQuoteRepo
    committed: int = 0
    alerts: object = None
    sessions: object = None
    outbox: object = None

    async def commit(self) -> None:
        self.committed += 1


@dataclass
class StubProvider:
    quotes: Sequence[Quote] = ()
    error: Exception | None = None
    calls: list[list[AssetPair]] = field(default_factory=list)

    async def get_batch(self, pairs: Sequence[AssetPair]) -> Sequence[Quote]:
        self.calls.append(list(pairs))
        if self.error is not None:
            raise self.error
        return self.quotes


def _make_service(repo: FakeQuoteRepo, provider: StubProvider, now: datetime = NOW):
    uows: list[MemoryUoW] = []

    @asynccontextmanager
    async def open_uow() -> AsyncIterator[UnitOfWork]:
        uow = MemoryUoW(quotes=repo)
        uows.append(uow)
        yield uow  # type: ignore[misc]

    service = MarketRateService(provider, open_uow, FrozenClock(now))
    return service, uows


@pytest.mark.asyncio
async def test_daily_cache_hit_returns_db_quote_without_calling_provider() -> None:
    cached_quote = Quote(
        PAIR.id,
        Decimal("95.5"),
        "currencyapi",
        datetime(2026, 11, 29, 23, 59, 59, tzinfo=UTC),
        datetime(2026, 11, 30, 0, 2, 0, tzinfo=UTC),
    )
    repo = FakeQuoteRepo(cached=cached_quote)
    provider = StubProvider()
    service, uows = _make_service(repo, provider)

    result = await service.get_current(PAIR.id)

    assert result == cached_quote
    assert provider.calls == []
    assert repo.saved == []
    assert len(uows) == 1
    assert uows[0].committed == 0


@pytest.mark.asyncio
async def test_sync_window_keeps_previous_day_cache_before_five_minutes_elapse() -> None:
    now_inside_window = datetime(2026, 12, 1, 0, 3, 0, tzinfo=UTC)
    yesterday_quote = Quote(
        PAIR.id,
        Decimal("95.5"),
        "currencyapi",
        datetime(2026, 11, 29, 23, 59, 59, tzinfo=UTC),
        datetime(2026, 11, 30, 0, 2, 0, tzinfo=UTC),
    )
    repo = FakeQuoteRepo(cached=yesterday_quote)
    provider = StubProvider()
    service, _ = _make_service(repo, provider, now=now_inside_window)

    result = await service.get_current(PAIR.id)

    assert result == yesterday_quote
    assert provider.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cached, now",
    [
        (None, NOW),
        (
            Quote(
                PAIR.id,
                Decimal("90.0"),
                "currencyapi",
                datetime(2026, 11, 29, 23, 59, 59, tzinfo=UTC),
                datetime(2026, 11, 30, 0, 2, 0, tzinfo=UTC),
            ),
            datetime(2026, 12, 1, 0, 5, 0, tzinfo=UTC),
        ),
    ],
)
async def test_cache_miss_or_expired_cycle_fetches_saves_and_commits(
    cached: Quote | None, now: datetime
) -> None:
    upstream = Quote(
        PAIR.id,
        Decimal("96.25"),
        "currencyapi",
        now - timedelta(hours=17),
        now,
    )
    repo = FakeQuoteRepo(cached=cached)
    provider = StubProvider(quotes=[upstream])
    service, uows = _make_service(repo, provider, now=now)

    result = await service.get_current(PAIR.id)

    assert result == upstream
    assert provider.calls == [[PAIR]]
    assert repo.saved == [([upstream], "live")]
    assert len(uows) == 2
    assert uows[1].committed == 1


@pytest.mark.asyncio
async def test_unknown_pair_raises_invalid_pair() -> None:
    repo = FakeQuoteRepo(pair=None)
    provider = StubProvider()
    service, _ = _make_service(repo, provider)

    with pytest.raises(AppError) as caught:
        await service.get_current(PAIR.id)

    assert caught.value.code is ErrorCode.INVALID_PAIR
    assert provider.calls == []


@pytest.mark.asyncio
async def test_provider_error_propagates_without_db_write() -> None:
    err = AppError(
        ErrorCode.QUOTE_UNAVAILABLE,
        "Данные о курсе временно недоступны.",
        retryable=True,
        correlation_id=UUID(int=99),
    )
    repo = FakeQuoteRepo(cached=None)
    provider = StubProvider(error=err)
    service, uows = _make_service(repo, provider)

    with pytest.raises(AppError) as caught:
        await service.get_current(PAIR.id)

    assert caught.value is err
    assert repo.saved == []
    assert all(uow.committed == 0 for uow in uows)
