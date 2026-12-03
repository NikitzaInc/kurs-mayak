"""Tests for the current quote service and manual refresh."""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock
from uuid import UUID

import httpx
import pytest

from contracts import AppError, AssetPair, ErrorCode, Quote, SeriesKind
from infrastructure.providers.market_fallbacks import MarketFallbackQuoteProvider
from market import MarketRateService
from ports import Clock, QuoteProvider, UnitOfWork

NOW = datetime(2026, 11, 30, 17, 0, tzinfo=UTC)
PAIR = AssetPair(UUID(int=10), "USD", "RUB", "fiat")
METHODS = ("get_current", "refresh_current")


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


def _make_service(
    repo: FakeQuoteRepo, provider: QuoteProvider, clock: Clock | None = None
):
    uows: list[MemoryUoW] = []

    @asynccontextmanager
    async def open_uow() -> AsyncIterator[UnitOfWork]:
        uow = MemoryUoW(quotes=repo)
        uows.append(uow)
        yield uow  # type: ignore[misc]

    service = MarketRateService(provider, open_uow, clock or FrozenClock())
    return service, uows


@pytest.mark.asyncio
@pytest.mark.parametrize("method", METHODS)
async def test_quote_exactly_five_minutes_old_is_reused(method: str) -> None:
    cached_quote = Quote(
        PAIR.id,
        Decimal("95.5"),
        "currencyapi",
        NOW - timedelta(minutes=5),
        NOW - timedelta(minutes=1),
    )
    repo = FakeQuoteRepo(cached=cached_quote)
    provider = StubProvider()
    service, uows = _make_service(repo, provider)

    result = await getattr(service, method)(PAIR.id)

    assert result == cached_quote
    assert provider.calls == []
    assert repo.saved == []
    assert len(uows) == 1
    assert uows[0].committed == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize(
    "cached_at",
    [
        None,
        NOW - timedelta(minutes=5, microseconds=1),
        NOW + timedelta(seconds=1),
    ],
    ids=["missing", "stale-even-when-just-received", "future"],
)
async def test_cache_miss_fetches_and_saves_provider_quote(
    method: str, cached_at: datetime | None
) -> None:
    cached = (
        Quote(PAIR.id, Decimal("90"), "currencyapi", cached_at, NOW)
        if cached_at is not None
        else None
    )
    upstream = Quote(
        PAIR.id,
        Decimal("96.25"),
        "twelvedata",
        NOW - timedelta(seconds=10),
        NOW - timedelta(seconds=1),
    )
    repo = FakeQuoteRepo(cached=cached)
    provider = StubProvider(quotes=[upstream])
    service, uows = _make_service(repo, provider)

    result = await getattr(service, method)(PAIR.id)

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
    cached = Quote(PAIR.id, Decimal("90"), "currencyapi", NOW - timedelta(hours=1), NOW)
    repo = FakeQuoteRepo(cached=cached)
    provider = StubProvider(error=err)
    service, uows = _make_service(repo, provider)

    with pytest.raises(AppError) as caught:
        await service.get_current(PAIR.id)

    assert caught.value is err
    assert provider.calls == [[PAIR]]
    assert repo.saved == []
    assert all(uow.committed == 0 for uow in uows)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "quotes, code",
    [
        ([], ErrorCode.QUOTE_UNAVAILABLE),
        ([Quote(UUID(int=99), Decimal("1"), "bitstamp", NOW, NOW)], ErrorCode.QUOTE_UNAVAILABLE),
        (
            [Quote(PAIR.id, Decimal("1"), "bitstamp", NOW - timedelta(minutes=6), NOW)],
            ErrorCode.STALE_QUOTE,
        ),
    ],
)
async def test_unusable_provider_quote_is_rejected_without_writing(
    quotes: list[Quote], code: ErrorCode
) -> None:
    repo = FakeQuoteRepo()
    service, uows = _make_service(repo, StubProvider(quotes=quotes))

    with pytest.raises(AppError) as caught:
        await service.get_current(PAIR.id)

    assert caught.value.code is code
    assert caught.value.retryable
    assert repo.saved == []
    assert all(uow.committed == 0 for uow in uows)


@pytest.mark.asyncio
async def test_crypto_provider_error_keeps_code_and_correlation_id() -> None:
    pair = AssetPair(UUID(int=11), "BTC", "USD", "crypto")
    error = AppError(
        ErrorCode.STALE_QUOTE,
        "Свежая котировка временно недоступна.",
        retryable=True,
        correlation_id=UUID(int=99),
    )
    service, _ = _make_service(FakeQuoteRepo(pair=pair), StubProvider(error=error))

    with pytest.raises(AppError) as caught:
        await service.get_current(pair.id)

    assert caught.value.code is error.code
    assert caught.value.correlation_id == error.correlation_id
    assert "Криптовалютные данные временно недоступны" in caught.value.user_message


@pytest.mark.asyncio
async def test_quote_expiring_during_persistence_is_not_returned() -> None:
    quote = Quote(PAIR.id, Decimal("96.25"), "twelvedata", NOW - timedelta(minutes=5), NOW)
    clock = Mock(spec=Clock)
    clock.now.side_effect = [NOW, NOW + timedelta(seconds=1)]
    service, _ = _make_service(FakeQuoteRepo(), StubProvider(quotes=[quote]), clock)

    with pytest.raises(AppError) as caught:
        await service.get_current(PAIR.id)

    assert caught.value.code is ErrorCode.STALE_QUOTE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "price_fields, status",
    [({}, 200), ({"last": "invalid"}, 200), ({"last": "0"}, 200), ({"last": "-1"}, 200), ({}, 503)],
    ids=["missing", "nonnumeric", "zero", "negative", "http-unavailable"],
)
async def test_bitstamp_invalid_price_or_failure_is_reported_as_unavailable(
    price_fields: dict[str, str], status: int
) -> None:
    pair = AssetPair(UUID(int=11), "BTC", "USD", "crypto")
    repo = FakeQuoteRepo(pair=pair)
    clock = FrozenClock()

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.bitstamp.net"
        ticker = {"pair": "BTC/USD", "timestamp": int(NOW.timestamp()), **price_fields}
        return httpx.Response(status, json=[ticker])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        provider = MarketFallbackQuoteProvider(client, None, clock)
        service, _ = _make_service(repo, provider, clock)
        with pytest.raises(AppError, match="Криптовалютные данные временно недоступны") as caught:
            await service.get_current(pair.id)

    assert caught.value.code is ErrorCode.QUOTE_UNAVAILABLE
    assert repo.saved == []
