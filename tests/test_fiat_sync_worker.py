"""Tests for FiatCacheSyncWorker daily synchronization within 5m of currencyapi update."""

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, time as dt_time, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from bot import parse_update_time_utc
from contracts import AppError, AssetPair, ErrorCode, Quote, SeriesKind
from market import DEFAULT_UPDATE_TIME_UTC, FiatCacheSyncWorker
from ports import UnitOfWork

FIAT_USD_RUB = AssetPair(UUID(int=1), "USD", "RUB", "fiat")
FIAT_EUR_RUB = AssetPair(UUID(int=2), "EUR", "RUB", "fiat")
CRYPTO_BTC_USD = AssetPair(UUID(int=3), "BTC", "USD", "crypto")


@dataclass
class FrozenClock:
    value: datetime

    def now(self) -> datetime:
        return self.value


class ManualScheduler:
    def __init__(self, ticks_before_stop: int = 1) -> None:
        self.ticks = 0
        self._limit = ticks_before_stop

    async def tick(self) -> None:
        if self.ticks >= self._limit:
            raise asyncio.CancelledError
        self.ticks += 1


@dataclass
class MemoryQuoteRepo:
    latest_by_pair: dict[UUID, Quote] = field(default_factory=dict)
    saves: list[list[Quote]] = field(default_factory=list)

    async def get_pair(self, pair_id: UUID) -> AssetPair | None:
        return None

    async def latest(
        self, pair_id: UUID, *, kind: SeriesKind, source: str | None = None
    ) -> Quote | None:
        quote = self.latest_by_pair.get(pair_id) if kind == "live" else None
        if quote is not None and (source is None or quote.source == source):
            return quote
        return None

    async def get_series(
        self, pair_id: UUID, start: datetime, end: datetime, *, kind: SeriesKind
    ) -> Sequence[Quote]:
        return []

    async def save(self, quotes: Sequence[Quote], *, kind: SeriesKind) -> None:
        items = list(quotes)
        self.saves.append(items)
        for quote in items:
            self.latest_by_pair[quote.pair_id] = quote


@dataclass
class MemoryUoW:
    quotes: MemoryQuoteRepo
    committed: int = 0
    alerts: object = None
    sessions: object = None
    outbox: object = None

    async def commit(self) -> None:
        self.committed += 1


@dataclass
class ScriptedProvider:
    clock: FrozenClock
    responses: list[datetime | AppError] = field(default_factory=list)
    requests: list[list[AssetPair]] = field(default_factory=list)

    async def get_batch(self, pairs: Sequence[AssetPair]) -> Sequence[Quote]:
        self.requests.append(list(pairs))
        item = self.responses.pop(0)
        if isinstance(item, AppError):
            raise item
        now = self.clock.now()
        return [
            Quote(pair.id, Decimal("95.5"), "currencyapi", item, now)
            for pair in pairs
        ]


def _make_worker(
    clock: FrozenClock,
    repo: MemoryQuoteRepo,
    provider: ScriptedProvider,
    scheduler: ManualScheduler | None = None,
) -> tuple[FiatCacheSyncWorker, list[MemoryUoW]]:
    uows: list[MemoryUoW] = []

    @asynccontextmanager
    async def open_uow() -> AsyncIterator[UnitOfWork]:
        uow = MemoryUoW(quotes=repo)
        uows.append(uow)
        yield uow  # type: ignore[misc]

    async def load_pairs() -> Sequence[AssetPair]:
        return [FIAT_USD_RUB, FIAT_EUR_RUB, CRYPTO_BTC_USD]

    worker = FiatCacheSyncWorker(
        provider,
        open_uow,
        clock,
        scheduler or ManualScheduler(),
        load_pairs,
    )
    return worker, uows


@pytest.mark.asyncio
async def test_startup_sync_populates_empty_cache_with_fiat_pairs_only() -> None:
    clock = FrozenClock(datetime(2026, 11, 30, 17, 30, tzinfo=UTC))
    repo = MemoryQuoteRepo()
    provider = ScriptedProvider(clock, [datetime(2026, 11, 29, 23, 59, 59, tzinfo=UTC)])
    worker, uows = _make_worker(clock, repo, provider)

    synced = await worker.sync_on_startup()

    assert synced is True
    assert provider.requests == [[FIAT_USD_RUB, FIAT_EUR_RUB]]
    assert set(repo.latest_by_pair) == {FIAT_USD_RUB.id, FIAT_EUR_RUB.id}
    assert uows[-1].committed == 1


@pytest.mark.asyncio
async def test_startup_sync_skips_when_today_cycle_already_cached() -> None:
    clock = FrozenClock(datetime(2026, 11, 30, 17, 30, tzinfo=UTC))
    today_sync = datetime(2026, 11, 30, 0, 2, tzinfo=UTC)
    quoted_at = datetime(2026, 11, 29, 23, 59, 59, tzinfo=UTC)
    repo = MemoryQuoteRepo(
        latest_by_pair={
            FIAT_USD_RUB.id: Quote(FIAT_USD_RUB.id, Decimal("95.5"), "currencyapi", quoted_at, today_sync),
            FIAT_EUR_RUB.id: Quote(FIAT_EUR_RUB.id, Decimal("101.0"), "currencyapi", quoted_at, today_sync),
        }
    )
    provider = ScriptedProvider(clock)
    worker, _ = _make_worker(clock, repo, provider)

    assert await worker.sync_on_startup() is False
    assert provider.requests == []


@pytest.mark.asyncio
async def test_startup_sync_handles_provider_error_gracefully() -> None:
    clock = FrozenClock(datetime(2026, 11, 30, 17, 30, tzinfo=UTC))
    repo = MemoryQuoteRepo()
    provider = ScriptedProvider(
        clock,
        [AppError(ErrorCode.QUOTE_UNAVAILABLE, "down", retryable=True, correlation_id=UUID(int=1))],
    )
    worker, _ = _make_worker(clock, repo, provider)

    assert await worker.sync_on_startup() is False
    assert repo.saves == []


@pytest.mark.asyncio
async def test_worker_syncs_within_5m_of_currencyapi_update_and_skips_rest_of_day() -> None:
    clock = FrozenClock(datetime(2026, 11, 30, 23, 59, 30, tzinfo=UTC))
    repo = MemoryQuoteRepo()
    provider = ScriptedProvider(
        clock,
        [datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC)],
    )
    worker, _ = _make_worker(clock, repo, provider)

    assert await worker.step() is False
    assert provider.requests == []

    clock.value = datetime(2026, 12, 1, 0, 0, 30, tzinfo=UTC)
    assert await worker.step() is True
    assert len(provider.requests) == 1
    assert repo.latest_by_pair[FIAT_USD_RUB.id].received_at == clock.value
    assert (
        repo.latest_by_pair[FIAT_USD_RUB.id].received_at
        - repo.latest_by_pair[FIAT_USD_RUB.id].quoted_at
    ) <= timedelta(minutes=5)

    clock.value = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    assert await worker.step() is False
    assert len(provider.requests) == 1


@pytest.mark.asyncio
async def test_worker_retries_within_5m_window_when_upstream_lags_then_syncs() -> None:
    clock = FrozenClock(datetime(2026, 11, 30, 23, 59, 30, tzinfo=UTC))
    repo = MemoryQuoteRepo()
    stale_prev_day = datetime(2026, 11, 29, 23, 59, 59, tzinfo=UTC)
    fresh_update = datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC)
    provider = ScriptedProvider(clock, [stale_prev_day, fresh_update])
    worker, _ = _make_worker(clock, repo, provider)

    clock.value = datetime(2026, 12, 1, 0, 0, 30, tzinfo=UTC)
    assert await worker.step() is False
    assert repo.saves == []

    clock.value = datetime(2026, 12, 1, 0, 2, 0, tzinfo=UTC)
    assert await worker.step() is True
    assert len(provider.requests) == 2
    assert len(repo.saves) == 1
    assert repo.latest_by_pair[FIAT_USD_RUB.id].quoted_at == fresh_update


@pytest.mark.asyncio
async def test_worker_saves_and_advances_cycle_when_5m_window_expires() -> None:
    clock = FrozenClock(datetime(2026, 11, 30, 23, 59, 30, tzinfo=UTC))
    repo = MemoryQuoteRepo()
    older = datetime(2026, 11, 29, 23, 59, 59, tzinfo=UTC)
    provider = ScriptedProvider(clock, [older])
    worker, _ = _make_worker(clock, repo, provider)

    clock.value = datetime(2026, 12, 1, 0, 5, 1, tzinfo=UTC)
    assert await worker.step() is True
    assert len(repo.saves) == 1
    clock.value = datetime(2026, 12, 1, 0, 6, 0, tzinfo=UTC)
    assert await worker.step() is False


@pytest.mark.asyncio
async def test_run_forever_executes_startup_and_scheduler_ticks() -> None:
    clock = FrozenClock(datetime(2026, 11, 30, 23, 59, 0, tzinfo=UTC))
    repo = MemoryQuoteRepo()
    scheduler = ManualScheduler(ticks_before_stop=1)
    provider = ScriptedProvider(clock, [datetime(2026, 11, 29, 23, 59, 59, tzinfo=UTC)])
    worker, _ = _make_worker(clock, repo, provider, scheduler=scheduler)

    with pytest.raises(asyncio.CancelledError):
        await worker.run_forever()

    assert scheduler.ticks == 1
    assert len(repo.saves) == 1


def test_parse_update_time_utc() -> None:
    assert parse_update_time_utc(None) == DEFAULT_UPDATE_TIME_UTC
    assert parse_update_time_utc("  ") == DEFAULT_UPDATE_TIME_UTC
    assert parse_update_time_utc("01:15") == dt_time(1, 15, tzinfo=UTC)
    with pytest.raises(ValueError):
        parse_update_time_utc("invalid")
