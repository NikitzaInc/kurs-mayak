"""Tests for CurrencyApiQuoteProvider (HLD 5)."""

from datetime import UTC, datetime
from decimal import Decimal
import json
import logging
from uuid import UUID

import httpx
import pytest

from contracts import AppError, AssetPair, ErrorCode
from infrastructure.providers.currencyapi import CurrencyApiQuoteProvider

NOW = datetime(2026, 11, 30, 15, 0, tzinfo=UTC)
UPDATED_AT = "2026-11-30T14:59:00Z"


class FrozenClock:
    def __init__(self, value: datetime = NOW) -> None:
        self._value = value

    def now(self) -> datetime:
        return self._value


def _pair(idx: int, base: str, quote: str, kind: str = "fiat") -> AssetPair:
    return AssetPair(UUID(int=idx), base, quote, kind)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_get_batch_fetches_hld5_endpoint_and_calculates_all_fiat_pairs() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        body = {
            "meta": {"last_updated_at": UPDATED_AT},
            "data": {
                "USD": {"code": "USD", "value": 1},
                "RUB": {"code": "RUB", "value": 95.5},
                "EUR": {"code": "EUR", "value": 0.92},
            },
        }
        return httpx.Response(200, text=json.dumps(body))

    pairs = [
        _pair(1, "USD", "RUB"),
        _pair(2, "RUB", "USD"),
        _pair(3, "USD", "EUR"),
        _pair(4, "EUR", "USD"),
        _pair(5, "EUR", "RUB"),
        _pair(6, "RUB", "EUR"),
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CurrencyApiQuoteProvider(
            client,
            "secret-api-key",
            FrozenClock(),
            base_url="https://stub.local/",
        )
        quotes = await provider.get_batch(pairs)

    assert len(captured) == 1
    req = captured[0]
    assert req.method == "GET"
    assert req.url.path == "/v3/latest"
    assert req.url.params["base_currency"] == "USD"
    assert req.url.params["currencies"] == "EUR,RUB,USD"
    assert req.url.params["type"] == "fiat"
    assert req.headers["apikey"] == "secret-api-key"

    by_id = {q.pair_id: q for q in quotes}
    expected_quoted_at = datetime(2026, 11, 30, 14, 59, tzinfo=UTC)
    assert by_id[UUID(int=1)].price == Decimal("95.5")
    assert by_id[UUID(int=2)].price == Decimal("1") / Decimal("95.5")
    assert by_id[UUID(int=3)].price == Decimal("0.92")
    assert by_id[UUID(int=4)].price == Decimal("1") / Decimal("0.92")
    assert by_id[UUID(int=5)].price == Decimal("95.5") / Decimal("0.92")
    assert by_id[UUID(int=6)].price == Decimal("0.92") / Decimal("95.5")
    for quote in quotes:
        assert quote.source == "currencyapi"
        assert quote.quoted_at == expected_quoted_at
        assert quote.received_at == NOW


@pytest.mark.asyncio
async def test_empty_pairs_makes_no_http_call() -> None:
    called = False

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CurrencyApiQuoteProvider(client, "key", FrozenClock())
        assert await provider.get_batch([]) == []
    assert not called


@pytest.mark.asyncio
async def test_rejects_non_fiat_pair() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200))
    ) as client:
        provider = CurrencyApiQuoteProvider(client, "key", FrozenClock())
        with pytest.raises(AppError) as caught:
            await provider.get_batch([_pair(1, "BTC", "USD", kind="crypto")])
    assert caught.value.code is ErrorCode.UNSUPPORTED_ASSET


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response_or_exc",
    [
        httpx.Response(401, text="Unauthorized"),
        httpx.Response(429, text="Rate limit"),
        httpx.Response(500, text="Server error"),
        httpx.Response(200, text="not-json"),
        httpx.Response(200, text=json.dumps({"meta": {}, "data": {}})),
        httpx.Response(
            200,
            text=json.dumps(
                {
                    "meta": {"last_updated_at": "2026-11-30T14:59:00"},  # naive
                    "data": {"USD": {"value": 1}, "RUB": {"value": 95}},
                }
            ),
        ),
        httpx.Response(
            200,
            text=json.dumps(
                {
                    "meta": {"last_updated_at": UPDATED_AT},
                    "data": {"USD": {"value": 1}, "RUB": {"value": 0}},
                }
            ),
        ),
        httpx.ReadTimeout("timed out"),
    ],
)
async def test_errors_map_to_quote_unavailable_without_leaking_api_key(
    response_or_exc: httpx.Response | Exception,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "super-secret-apikey-123"

    def handler(_: httpx.Request) -> httpx.Response:
        if isinstance(response_or_exc, Exception):
            raise response_or_exc
        return response_or_exc

    caplog.set_level(logging.INFO)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CurrencyApiQuoteProvider(client, secret, FrozenClock())
        with pytest.raises(AppError) as caught:
            await provider.get_batch([_pair(1, "USD", "RUB")])

    error = caught.value
    assert error.code is ErrorCode.QUOTE_UNAVAILABLE
    assert error.retryable is True
    assert secret not in error.user_message
    assert secret not in caplog.text
