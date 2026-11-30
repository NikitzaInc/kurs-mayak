"""CurrencyAPI adapter for current fiat exchange rates (HLD 5)."""

from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
import json
import logging
import time
from uuid import UUID, uuid4

import httpx

from contracts import AppError, AssetPair, ErrorCode, Quote
from ports import Clock, QuoteProvider

logger = logging.getLogger(__name__)

SOURCE_NAME = "currencyapi"
DEFAULT_BASE_URL = "https://api.currencyapi.com"
UNAVAILABLE_MESSAGE = "Данные о курсе временно недоступны. Попробуйте позже."
UNSUPPORTED_MESSAGE = "Поддерживаются только валютные пары."


def _unavailable_error(correlation_id: UUID) -> AppError:
    return AppError(
        ErrorCode.QUOTE_UNAVAILABLE,
        UNAVAILABLE_MESSAGE,
        retryable=True,
        correlation_id=correlation_id,
    )


def _parse_quoted_at(raw_meta: object, correlation_id: UUID) -> datetime:
    if not isinstance(raw_meta, dict):
        raise _unavailable_error(correlation_id)
    raw_timestamp = raw_meta.get("last_updated_at")
    if not isinstance(raw_timestamp, str) or not raw_timestamp:
        raise _unavailable_error(correlation_id)
    try:
        parsed = datetime.fromisoformat(raw_timestamp)
    except ValueError as exc:
        raise _unavailable_error(correlation_id) from exc
    if parsed.utcoffset() is None:
        raise _unavailable_error(correlation_id)
    return parsed.astimezone(UTC)


def _parse_usd_rates(
    raw_data: object, required_codes: set[str], correlation_id: UUID
) -> dict[str, Decimal]:
    if not isinstance(raw_data, dict):
        raise _unavailable_error(correlation_id)

    rates: dict[str, Decimal] = {}
    for code in required_codes:
        entry = raw_data.get(code)
        if not isinstance(entry, dict):
            raise _unavailable_error(correlation_id)
        value = entry.get("value")
        if isinstance(value, bool) or not isinstance(value, (Decimal, int, str)):
            raise _unavailable_error(correlation_id)
        try:
            decimal_value = value if isinstance(value, Decimal) else Decimal(str(value))
        except Exception as exc:
            raise _unavailable_error(correlation_id) from exc
        if not decimal_value.is_finite() or decimal_value <= 0:
            raise _unavailable_error(correlation_id)
        rates[code] = decimal_value
    return rates


class CurrencyApiQuoteProvider(QuoteProvider):
    """Fetches latest fiat quotes from currencyapi /v3/latest using USD as base."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        api_key: str,
        clock: Clock,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 2.0,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ValueError("CURRENCYAPI_KEY должен быть задан")
        self._client = client
        self._api_key = api_key
        self._clock = clock
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout

    async def get_batch(self, pairs: Sequence[AssetPair]) -> Sequence[Quote]:
        if not pairs:
            return []

        correlation_id = uuid4()
        for pair in pairs:
            if pair.kind != "fiat":
                raise AppError(
                    ErrorCode.UNSUPPORTED_ASSET,
                    UNSUPPORTED_MESSAGE,
                    retryable=False,
                    correlation_id=correlation_id,
                )

        required_codes = {
            code for pair in pairs for code in (pair.base_code, pair.quote_code)
        } | {"USD"}
        params = {
            "base_currency": "USD",
            "currencies": ",".join(sorted(required_codes)),
            "type": "fiat",
        }

        started = time.monotonic()
        try:
            response = await self._client.get(
                f"{self._base_url}/v3/latest",
                params=params,
                headers={"apikey": self._api_key},
                timeout=self._timeout,
            )
            response.raise_for_status()
            payload = json.loads(response.text, parse_float=Decimal, parse_int=Decimal)
        except (httpx.HTTPError, ValueError) as exc:
            duration_ms = round((time.monotonic() - started) * 1000, 2)
            logger.warning(
                "currencyapi request failed",
                extra={
                    "correlation_id": str(correlation_id),
                    "operation": "currencyapi.latest",
                    "code": ErrorCode.QUOTE_UNAVAILABLE.value,
                    "duration_ms": duration_ms,
                },
            )
            raise _unavailable_error(correlation_id) from exc

        if not isinstance(payload, dict):
            raise _unavailable_error(correlation_id)

        quoted_at = _parse_quoted_at(payload.get("meta"), correlation_id)
        usd_rates = _parse_usd_rates(payload.get("data"), required_codes, correlation_id)
        received_at = self._clock.now()

        quotes: list[Quote] = []
        for pair in pairs:
            price = usd_rates[pair.quote_code] / usd_rates[pair.base_code]
            if not price.is_finite() or price <= 0:
                raise _unavailable_error(correlation_id)
            quotes.append(
                Quote(
                    pair_id=pair.id,
                    price=price,
                    source=SOURCE_NAME,
                    quoted_at=quoted_at,
                    received_at=received_at,
                )
            )

        duration_ms = round((time.monotonic() - started) * 1000, 2)
        logger.info(
            "currencyapi latest succeeded",
            extra={
                "correlation_id": str(correlation_id),
                "operation": "currencyapi.latest",
                "duration_ms": duration_ms,
            },
        )
        return quotes
