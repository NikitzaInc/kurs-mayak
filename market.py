"""Market services and daily synchronized fiat cache worker."""

from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, time as dt_time, timedelta
from decimal import Decimal
import logging
import time
from uuid import UUID, uuid4

from application import MarketServices
from contracts import AppError, AssetPair, ConversionDirection, ConversionResult, ErrorCode, Quote
from ports import Clock, OpenUnitOfWork, QuoteProvider, Scheduler
from services import ConversionService, RateService

logger = logging.getLogger(__name__)

DEFAULT_UPDATE_TIME_UTC = dt_time(0, 0, tzinfo=UTC)
DEFAULT_SYNC_WINDOW = timedelta(minutes=5)
PAIR_NOT_FOUND_MESSAGE = "Выбранная валютная пара не найдена."
QUOTE_UNAVAILABLE_MESSAGE = "Данные о курсе временно недоступны. Попробуйте позже."


def latest_cycle_start(now: datetime, update_time_utc: dt_time = DEFAULT_UPDATE_TIME_UTC) -> datetime:
    """Return the start timestamp of the latest daily currencyapi update cycle."""
    utc_now = now.astimezone(UTC)
    candidate = datetime.combine(utc_now.date(), update_time_utc).replace(tzinfo=UTC)
    if utc_now >= candidate:
        return candidate
    return candidate - timedelta(days=1)


def effective_cache_boundary(
    now: datetime,
    update_time_utc: dt_time = DEFAULT_UPDATE_TIME_UTC,
    sync_window: timedelta = DEFAULT_SYNC_WINDOW,
) -> datetime:
    """Return the minimum received_at timestamp considered valid for the active daily cycle."""
    cycle_start = latest_cycle_start(now, update_time_utc)
    if now.astimezone(UTC) < cycle_start + sync_window:
        return cycle_start - timedelta(days=1)
    return cycle_start


class _UnimplementedConversionService(ConversionService):
    async def convert(
        self, pair_id: UUID, direction: ConversionDirection, amount: Decimal
    ) -> ConversionResult:
        raise NotImplementedError("ConversionService ещё не подключён")


class MarketRateService(RateService):
    """Serves daily-cached live quotes from PostgreSQL and populates on miss/cycle rollover."""

    def __init__(
        self,
        quote_provider: QuoteProvider,
        open_uow: OpenUnitOfWork,
        clock: Clock,
        *,
        update_time_utc: dt_time = DEFAULT_UPDATE_TIME_UTC,
        sync_window: timedelta = DEFAULT_SYNC_WINDOW,
    ) -> None:
        self._quote_provider = quote_provider
        self._open_uow = open_uow
        self._clock = clock
        self._update_time_utc = update_time_utc
        self._sync_window = sync_window

    def _is_cached_for_cycle(self, quote: Quote, now: datetime) -> bool:
        boundary = effective_cache_boundary(now, self._update_time_utc, self._sync_window)
        return quote.received_at.astimezone(UTC) >= boundary

    async def get_current(self, pair_id: UUID) -> Quote:
        correlation_id = uuid4()
        started = time.monotonic()

        async with self._open_uow() as uow:
            pair = await uow.quotes.get_pair(pair_id)
            if pair is None:
                raise AppError(
                    ErrorCode.INVALID_PAIR,
                    PAIR_NOT_FOUND_MESSAGE,
                    retryable=False,
                    correlation_id=correlation_id,
                )
            cached = await uow.quotes.latest(pair_id, kind="live")

        now = self._clock.now()
        if cached is not None and self._is_cached_for_cycle(cached, now):
            logger.info(
                "rate cache hit",
                extra={
                    "correlation_id": str(correlation_id),
                    "operation": "rate.get_current",
                    "pair_id": str(pair_id),
                    "duration_ms": round((time.monotonic() - started) * 1000, 2),
                },
            )
            return cached

        quotes = await self._quote_provider.get_batch([pair])
        quote = next((item for item in quotes if item.pair_id == pair.id), None)
        if quote is None:
            raise AppError(
                ErrorCode.QUOTE_UNAVAILABLE,
                QUOTE_UNAVAILABLE_MESSAGE,
                retryable=True,
                correlation_id=correlation_id,
            )

        async with self._open_uow() as uow:
            await uow.quotes.save(quotes, kind="live")
            await uow.commit()

        logger.info(
            "rate cache updated on miss",
            extra={
                "correlation_id": str(correlation_id),
                "operation": "rate.get_current",
                "pair_id": str(pair_id),
                "duration_ms": round((time.monotonic() - started) * 1000, 2),
            },
        )
        return quote


class FiatCacheSyncWorker:
    """Syncs all fiat pairs once per day within 5 minutes of currencyapi's daily update."""

    def __init__(
        self,
        quote_provider: QuoteProvider,
        open_uow: OpenUnitOfWork,
        clock: Clock,
        scheduler: Scheduler,
        load_fiat_pairs: Callable[[], Awaitable[Sequence[AssetPair]]],
        *,
        update_time_utc: dt_time = DEFAULT_UPDATE_TIME_UTC,
        sync_window: timedelta = DEFAULT_SYNC_WINDOW,
    ) -> None:
        self._quote_provider = quote_provider
        self._open_uow = open_uow
        self._clock = clock
        self._scheduler = scheduler
        self._load_fiat_pairs = load_fiat_pairs
        self._update_time_utc = update_time_utc
        self._sync_window = sync_window
        self._next_cycle_start = latest_cycle_start(clock.now(), update_time_utc) + timedelta(days=1)

    async def _fetch_and_save(self, fiat_pairs: Sequence[AssetPair]) -> Sequence[Quote]:
        quotes = await self._quote_provider.get_batch(fiat_pairs)
        if quotes:
            async with self._open_uow() as uow:
                await uow.quotes.save(quotes, kind="live")
                await uow.commit()
        return quotes

    async def sync_on_startup(self) -> bool:
        """Populate missing or outdated daily fiat cache entries when the bot starts."""
        now = self._clock.now().astimezone(UTC)
        cycle_start = latest_cycle_start(now, self._update_time_utc)
        fiat_pairs = [pair for pair in await self._load_fiat_pairs() if pair.kind == "fiat"]
        if not fiat_pairs:
            return False

        needs_sync = False
        async with self._open_uow() as uow:
            for pair in fiat_pairs:
                cached = await uow.quotes.latest(pair.id, kind="live")
                if cached is None or cached.received_at.astimezone(UTC) < cycle_start:
                    needs_sync = True
                    break

        if not needs_sync:
            return False

        try:
            quotes = await self._fetch_and_save(fiat_pairs)
        except AppError as exc:
            logger.warning(
                "startup fiat cache sync failed",
                extra={
                    "operation": "fiat_sync.startup",
                    "code": exc.code.value,
                    "correlation_id": str(exc.correlation_id),
                },
            )
            return False

        logger.info(
            "startup fiat cache synced",
            extra={
                "operation": "fiat_sync.startup",
                "count": len(quotes),
            },
        )
        return bool(quotes)

    def _advance_cycle(self, now: datetime) -> None:
        self._next_cycle_start = latest_cycle_start(now, self._update_time_utc) + timedelta(days=1)

    async def step(self) -> bool:
        """Execute one scheduler check; syncs inside the daily 5-minute window."""
        now = self._clock.now().astimezone(UTC)
        if now < self._next_cycle_start:
            return False

        window_end = self._next_cycle_start + self._sync_window
        fiat_pairs = [pair for pair in await self._load_fiat_pairs() if pair.kind == "fiat"]
        if not fiat_pairs:
            self._advance_cycle(now)
            return False

        try:
            quotes = await self._quote_provider.get_batch(fiat_pairs)
        except AppError as exc:
            logger.warning(
                "daily fiat cache sync request failed",
                extra={
                    "operation": "fiat_sync.daily",
                    "code": exc.code.value,
                    "correlation_id": str(exc.correlation_id),
                },
            )
            if now >= window_end:
                self._advance_cycle(now)
            return False

        if not quotes:
            if now >= window_end:
                self._advance_cycle(now)
            return False

        age = max(now - quote.quoted_at.astimezone(UTC) for quote in quotes)
        if age <= self._sync_window:
            async with self._open_uow() as uow:
                await uow.quotes.save(quotes, kind="live")
                await uow.commit()
            logger.info(
                "daily fiat cache synchronized within 5m window",
                extra={
                    "operation": "fiat_sync.daily",
                    "count": len(quotes),
                    "age_seconds": round(age.total_seconds(), 2),
                },
            )
            self._advance_cycle(now)
            return True

        if now < window_end:
            return False

        async with self._open_uow() as uow:
            await uow.quotes.save(quotes, kind="live")
            await uow.commit()
        logger.warning(
            "daily fiat cache synced after 5m window elapsed",
            extra={
                "operation": "fiat_sync.daily",
                "count": len(quotes),
                "age_seconds": round(age.total_seconds(), 2),
            },
        )
        self._advance_cycle(now)
        return True

    async def run_forever(self) -> None:
        await self.sync_on_startup()
        while True:
            await self._scheduler.tick()
            await self.step()


def build_market(
    quote_provider: QuoteProvider,
    open_uow: OpenUnitOfWork,
    clock: Clock,
    *,
    update_time_utc: dt_time = DEFAULT_UPDATE_TIME_UTC,
    sync_window: timedelta = DEFAULT_SYNC_WINDOW,
) -> MarketServices:
    """Factory matching application.build_application signature."""
    return MarketServices(
        rates=MarketRateService(
            quote_provider,
            open_uow,
            clock,
            update_time_utc=update_time_utc,
            sync_window=sync_window,
        ),
        conversion=_UnimplementedConversionService(),
    )
