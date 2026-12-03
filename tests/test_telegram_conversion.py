"""KURS-28 through the real Dispatcher, market services and HTTP adapter."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
import httpx
import pytest
import pytest_asyncio

import bot as entrypoint
from contracts import AppError, AssetPair, ErrorCode
from infrastructure.db.catalog import PAIRS
from infrastructure.providers.market_fallbacks import BITSTAMP_URL, MarketFallbackQuoteProvider
from market import build_market
from telegram_conversion import AMOUNT, DIRECTION, RESULT
from telegram_menu import MENU, STALE_BUTTON

NOW = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)


@dataclass
class Store:
    pairs: dict = field(default_factory=lambda: {
        p["id"]: AssetPair(p["id"], p["base_code"], p["quote_code"], p["kind"])
        for p in PAIRS
    })
    dialogs: dict = field(default_factory=dict)
    cached: dict = field(default_factory=dict)

    async def get_pair(self, pair_id):
        return self.pairs.get(pair_id)

    async def latest(self, pair_id, *, kind):
        return self.cached.get(pair_id)

    async def save(self, quotes, *, kind):
        for quote in quotes:
            self.cached[quote.pair_id] = quote


class Scenario:
    def __init__(self, monkeypatch):
        self.store = Store()
        self.clock = SimpleNamespace(value=NOW)
        self.clock.now = lambda: self.clock.value
        self.failure = False
        self.price = Decimal("100000")
        self.requests = []

        def respond(request):
            self.requests.append(request)
            if self.failure:
                return httpx.Response(503)
            timestamp = str(int(self.clock.now().timestamp()))
            if str(request.url) == BITSTAMP_URL:
                return httpx.Response(200, json=[
                    {"pair": pair, "last": str(price), "timestamp": timestamp, "market_type": "SPOT"}
                    for pair, price in [
                        ("BTC/USD", self.price), ("BTC/EUR", self.price),
                        ("ETH/USD", Decimal("2000")), ("ETH/EUR", Decimal("1800")),
                        ("EUR/USD", Decimal("1.10")),
                    ]
                ])
            assert request.url.host == "api.twelvedata.com"
            return httpx.Response(200, json={"symbol": "USD/RUB", "rate": "95.5", "timestamp": timestamp})

        self.http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        provider = MarketFallbackQuoteProvider(self.http, "fixture-key", self.clock)

        @asynccontextmanager
        async def open_uow():
            yield SimpleNamespace(quotes=self.store, commit=AsyncMock())

        self.market = build_market(provider, open_uow, self.clock)

        @asynccontextmanager
        async def transaction():
            yield object()

        store = self.store

        class Repository:
            async def get_user_id(self, telegram_user_id, chat_id, *, create):
                uid = UUID(int=telegram_user_id)
                if telegram_user_id != chat_id:
                    return None
                return uid if create or uid in store.dialogs else None

            async def get(self, user_id):
                return store.dialogs.get(user_id)

            async def save(self, value, *, expected_version):
                current = store.dialogs.get(value.user_id)
                version = current.version if current else None
                if version != expected_version:
                    raise AppError(ErrorCode.CONFLICT, STALE_BUTTON, retryable=False, correlation_id=value.user_id)
                saved = replace(value, version=(version or 0) + 1)
                store.dialogs[value.user_id] = saved
                return saved

        monkeypatch.setattr(entrypoint, "PostgresSessionRepository", lambda _: Repository())
        monkeypatch.setattr(entrypoint, "list_enabled_pairs", AsyncMock(return_value=list(store.pairs.values())))

        # load_pairs uses sessions(), while open_dialog uses sessions.begin().
        class Sessions:
            def __call__(self):
                return transaction()

            begin = staticmethod(transaction)

        self.dispatcher = entrypoint.create_dispatcher(
            Sessions(), rate_service=self.market.rates, conversion_service=self.market.conversion
        )
        self.bot = Bot("123456:TEST")
        self.network = AsyncMock(return_value=True)
        self.bot.session.make_request = self.network
        self.sequence = 0

    @property
    def current(self):
        return self.store.dialogs[UUID(int=1)]

    async def send(self, text):
        self.sequence += 1
        self.network.reset_mock()
        message = Message(
            message_id=self.sequence, date=NOW, chat=Chat(id=1, type="private"),
            from_user=User(id=1, is_bot=False, first_name="Test"), text=text,
        )
        await self.dispatcher.feed_update(self.bot, Update(update_id=self.sequence, message=message))
        return [call.args[1] for call in self.network.await_args_list]

    async def click(self, route, *, version=None, actor=1, chat_id=None, chat_type="private"):
        self.sequence += 1
        self.network.reset_mock()
        if version is None:
            version = self.current.version
        message = Message(
            message_id=10, date=NOW,
            chat=Chat(id=actor if chat_id is None else chat_id, type=chat_type), text="screen",
        )
        callback = CallbackQuery(
            id=str(self.sequence), from_user=User(id=actor, is_bot=False, first_name="Test"),
            chat_instance="test", message=message, data=f"{route}:{version}",
        )
        await self.dispatcher.feed_update(self.bot, Update(update_id=self.sequence, callback_query=callback))
        return [call.args[1] for call in self.network.await_args_list]

    async def choose(self, section="crypto", base="BTC", quote="USD"):
        await self.send("/start")
        await self.click(f"m:{section}")
        await self.click(f"b:{base}")
        return await self.click(f"q:{quote}")

    async def begin(self, *, kind="crypto", direction="to_quote"):
        if kind == "fiat":
            await self.choose("rate", "USD", "RUB")
        else:
            await self.choose()
        await self.click("c:start")
        if kind == "crypto":
            await self.click(f"c:{direction}")


@pytest_asyncio.fixture
async def scenario(monkeypatch):
    scenario = Scenario(monkeypatch)
    yield scenario
    await scenario.http.aclose()
    await scenario.bot.session.close()


def rendered(calls):
    return next(c for c in calls if isinstance(c, (EditMessageText, SendMessage)))


def labels(calls):
    return [row[0].text for row in rendered(calls).reply_markup.inline_keyboard]


@pytest.mark.asyncio
@pytest.mark.parametrize("section,base,quote,source", [
    ("rate", "USD", "RUB", "twelvedata"), ("crypto", "BTC", "USD", "bitstamp"),
])
async def test_real_dispatcher_shows_quote_and_keeps_calculation_after_refresh(scenario, section, base, quote, source):
    calls = await scenario.choose(section, base, quote)
    text = rendered(calls).text
    assert f"{base}/{quote}" in text and f"Источник: {source}" in text
    assert "03.12.2026 10:00 UTC" in text
    assert labels(calls) == ["Обновить", "Рассчитать", "Назад", "Главное меню"]
    refreshed = await scenario.click("r:refresh")
    assert labels(refreshed) == labels(calls)
    assert len(scenario.requests) == 1  # Existing five-minute cache also applies to refresh.


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,direction,amount,expected", [
    ("fiat", "to_quote", " 2,00 ", "191,00 RUB"),
    ("crypto", "to_quote", "0.001", "100,00 USD"),
    ("crypto", "to_base", "100", "0,00100000 BTC"),
    ("crypto", "to_base", "0.000001", "Менее 0,00000001 BTC"),
])
async def test_conversion_from_menu_uses_existing_decimal_service(scenario, kind, direction, amount, expected):
    await scenario.begin(kind=kind, direction=direction)
    assert scenario.current.state == AMOUNT
    calls = await scenario.send(amount)
    assert scenario.current.state == RESULT
    text = rendered(calls).text
    assert f"Результат: {expected}" in text
    assert "Источник:" in text and "03.12.2026 10:00 UTC" in text
    assert labels(calls) == ["Назад", "Главное меню"]
    assert all(len(b.callback_data.encode()) <= 64 for row in rendered(calls).reply_markup.inline_keyboard for b in row)


@pytest.mark.asyncio
async def test_crypto_has_explicit_bidirectional_choice_and_input_currency(scenario):
    await scenario.choose()
    choices = await scenario.click("c:start")
    assert scenario.current.state == DIRECTION
    assert labels(choices) == ["BTC в USD", "USD в BTC", "Назад", "Главное меню"]
    prompt = await scenario.click("c:to_base")
    assert "Введите сумму в USD" in rendered(prompt).text


@pytest.mark.asyncio
@pytest.mark.parametrize("value,error", [
    ("abc", "Введите числовое значение"), ("NaN", "Введите числовое значение"),
    ("Infinity", "Введите числовое значение"), ("1e3", "Введите числовое значение"),
    ("0", "Значение должно быть больше нуля"), ("-2", "Значение должно быть больше нуля"),
    ("0.000000001", "Допустимо не более 8 знаков после запятой"),
])
async def test_input_error_keeps_dialog_and_accepts_corrected_amount(scenario, value, error):
    await scenario.begin()
    calls = await scenario.send(value)
    assert scenario.current.state == AMOUNT
    assert error in rendered(calls).text and "Введите сумму в BTC" in rendered(calls).text
    assert len(scenario.requests) == 1
    retry = await scenario.send("0,001")
    assert scenario.current.state == RESULT
    assert "Результат: 100,00 USD" in rendered(retry).text


@pytest.mark.asyncio
async def test_expired_quote_error_allows_retry_and_uses_updated_quote(scenario):
    await scenario.begin()
    scenario.clock.value += timedelta(minutes=6)
    scenario.failure = True
    error = await scenario.send("0.001")
    assert scenario.current.state == AMOUNT
    assert "Криптовалютные данные временно недоступны" in rendered(error).text
    scenario.failure = False
    scenario.price = Decimal("110000")
    success = await scenario.send("0.001")
    assert "Результат: 110,00 USD" in rendered(success).text
    assert "03.12.2026 10:06 UTC" in rendered(success).text


@pytest.mark.asyncio
async def test_unavailable_rate_can_be_retried_from_quote_screen(scenario):
    scenario.failure = True
    error = await scenario.choose()
    assert "временно недоступны" in rendered(error).text
    assert "Рассчитать" in labels(error)
    scenario.failure = False
    retry = await scenario.click("r:refresh")
    assert "1 BTC = 100000 USD" in rendered(retry).text


@pytest.mark.asyncio
async def test_back_returns_through_result_amount_direction_rate_and_pair(scenario):
    await scenario.begin()
    await scenario.send("0.001")
    assert "Введите сумму в BTC" in rendered(await scenario.click("n:back")).text
    assert scenario.current.state == AMOUNT
    await scenario.click("n:back")
    assert scenario.current.state == DIRECTION
    back = await scenario.click("n:back")
    assert scenario.current.state == "crypto" and "1 BTC =" in rendered(back).text
    await scenario.click("n:back")
    assert scenario.current.state == "pair:quote"


@pytest.mark.asyncio
async def test_fiat_back_returns_to_quote_screen(scenario):
    await scenario.begin(kind="fiat")
    back = await scenario.click("n:back")
    assert scenario.current.state == "rate" and "1 USD = 95.5 RUB" in rendered(back).text


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", [DIRECTION, AMOUNT, RESULT])
async def test_home_clears_conversion_at_each_stage(scenario, stage):
    await scenario.choose()
    await scenario.click("c:start")
    if stage != DIRECTION:
        await scenario.click("c:to_quote")
    if stage == RESULT:
        await scenario.send("1")
    home = await scenario.click("n:home")
    assert scenario.current.state == MENU and scenario.current.payload == {}
    assert rendered(home).text == "Главное меню"


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/start", "/cancel"])
async def test_commands_reset_amount_dialog_and_old_buttons_are_rejected(scenario, command):
    await scenario.begin()
    version = scenario.current.version
    reset = await scenario.send(command)
    assert rendered(reset).text == "Главное меню" and scenario.current.payload == {}
    stale = await scenario.click("n:back", version=version)
    assert stale[0].text == STALE_BUTTON and scenario.current.state == MENU


@pytest.mark.asyncio
@pytest.mark.parametrize("route,actor,chat_id,chat_type", [
    ("c:to_base", 1, None, "private"), ("c:bogus", 1, None, "private"),
    ("c:start", 2, None, "private"), ("c:start", 2, 1, "private"),
    ("c:start", 1, -1, "group"),
])
async def test_forged_wrong_step_and_foreign_callbacks_do_not_change_session(scenario, route, actor, chat_id, chat_type):
    await scenario.choose()
    previous = scenario.current
    calls = await scenario.click(route, actor=actor, chat_id=chat_id, chat_type=chat_type)
    assert scenario.current == previous
    assert len(calls) == 1 and isinstance(calls[0], AnswerCallbackQuery) and calls[0].text == STALE_BUTTON


@pytest.mark.asyncio
async def test_old_conversion_buttons_are_rejected(scenario):
    await scenario.choose()
    version = scenario.current.version
    await scenario.click("c:start")
    previous = scenario.current
    stale = await scenario.click("c:start", version=version)
    assert stale[0].text == STALE_BUTTON and scenario.current == previous


@pytest.mark.asyncio
async def test_cancel_during_calculation_is_not_overwritten(scenario):
    await scenario.begin()
    original = scenario.market.conversion.convert
    entered, finish = asyncio.Event(), asyncio.Event()

    async def delayed(*args):
        entered.set()
        await finish.wait()
        return await original(*args)

    scenario.market.conversion.convert = delayed
    task = asyncio.create_task(scenario.send("0.001"))
    await entered.wait()
    await scenario.send("/cancel")
    finish.set()
    calls = await task
    assert scenario.current.state == MENU and scenario.current.payload == {}
    assert any(getattr(c, "text", None) == STALE_BUTTON for c in calls)
    assert not any("Результат:" in (getattr(c, "text", "") or "") for c in calls)


@pytest.mark.asyncio
async def test_rate_refresh_retains_unchanged_message_handling_with_conversion(scenario):
    await scenario.choose()

    async def unchanged(bot, method, timeout=None):
        if isinstance(method, EditMessageText):
            raise TelegramBadRequest(method=method, message="Bad Request: message is not modified")
        return True

    scenario.network.side_effect = unchanged
    calls = await scenario.click("r:refresh")
    assert any(isinstance(c, AnswerCallbackQuery) and c.text == "Данные не изменились" for c in calls)
