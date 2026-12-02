"""Расчёт динамики по сохранённым почасовым наблюдениям."""

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from contracts import AppError, DynamicsResult, ErrorCode, HistoryDays, Quote
from ports import Clock, OpenUnitOfWork
from services import DynamicsService


HOUR = timedelta(hours=1)


def calculate_dynamics(
    pair_id: UUID, start: datetime, end: datetime, quotes: Iterable[Quote]
) -> DynamicsResult:
    """Использует один источник и фактические точки в часовом шаге от границ."""
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("Границы периода должны содержать часовой пояс")
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    if start >= end:
        raise ValueError("Начало периода должно быть раньше окончания")

    by_source: dict[str, dict[datetime, Quote]] = {}
    for quote in quotes:
        timestamp = quote.quoted_at.astimezone(UTC)
        if quote.pair_id != pair_id or not start <= timestamp <= end:
            continue
        points = by_source.setdefault(quote.source, {})
        previous = points.get(timestamp)
        if previous is None or quote.received_at.astimezone(UTC) >= previous.received_at.astimezone(UTC):
            points[timestamp] = quote

    best: dict[datetime, Quote] = {}
    best_rank: tuple[timedelta, int, str] | None = None
    for source, points in by_source.items():
        first, last = min(points), max(points)
        if first == last or first - start >= HOUR or end - last >= HOUR:
            continue
        # Приоритет у наиболее широкого покрытия, затем у более плотного ряда.
        rank = (first - last, -len(points), source)
        if best_rank is None or rank < best_rank:
            best, best_rank = points, rank

    if not best:
        raise AppError(
            ErrorCode.HISTORY_INCOMPLETE,
            "Недостаточно исторических данных для анализа за весь выбранный период.",
            retryable=True,
            correlation_id=uuid4(),
        )

    first_quote, last_quote = best[min(best)], best[max(best)]
    change = last_quote.price - first_quote.price
    return DynamicsResult(
        pair_id=pair_id,
        period_start=first_quote.quoted_at,
        period_end=last_quote.quoted_at,
        start_price=first_quote.price,
        end_price=last_quote.price,
        absolute_change=change,
        percent_change=change * 100 / first_quote.price,
        minimum=min(quote.price for quote in best.values()),
        maximum=max(quote.price for quote in best.values()),
        direction="up" if change > 0 else "down" if change < 0 else "unchanged",
        sample_count=len(best),
        source=first_quote.source,
    )


class HourlyDynamicsService(DynamicsService):
    def __init__(self, open_uow: OpenUnitOfWork, clock: Clock) -> None:
        self._open_uow = open_uow
        self._clock = clock

    async def analyze(self, pair_id: UUID, days: HistoryDays) -> DynamicsResult:
        if type(days) is not int or days not in (1, 7, 30):
            raise AppError(
                ErrorCode.INVALID_NUMBER,
                "Выберите период 1, 7 или 30 дней.",
                retryable=False,
                correlation_id=uuid4(),
            )

        end = self._clock.now().astimezone(UTC)
        start = end - timedelta(days=days)
        async with self._open_uow() as uow:
            if await uow.quotes.get_pair(pair_id) is None:
                raise AppError(
                    ErrorCode.INVALID_PAIR,
                    "Выбранная валютная пара не найдена.",
                    retryable=False,
                    correlation_id=uuid4(),
                )
            quotes = await uow.quotes.get_series(pair_id, start, end, kind="hour")

        return calculate_dynamics(pair_id, start, end, quotes)
