"""Денежные расчёты по актуальной котировке."""

import re
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext
from uuid import UUID, uuid4

from contracts import AppError, AssetPair, ConversionDirection, ConversionResult, ErrorCode
from ports import OpenUnitOfWork
from services import RateService


DECIMAL_INPUT = re.compile(r"[+-]?(?:[0-9]+(?:[.,][0-9]*)?|[.,][0-9]+)")
FIAT_UNIT = Decimal("0.01")
CRYPTO_UNIT = Decimal("0.00000001")


def _error(code: ErrorCode, message: str) -> AppError:
    return AppError(code, message, retryable=False, correlation_id=uuid4())


def parse_amount(value: str | Decimal) -> Decimal:
    """Разбирает пользовательский ввод и проверяет, что сумма положительна."""
    if isinstance(value, str):
        value = value.strip()
        if DECIMAL_INPUT.fullmatch(value):
            value = Decimal(value.replace(",", "."))
    if not isinstance(value, Decimal) or not value.is_finite():
        raise _error(ErrorCode.INVALID_NUMBER, "Введите числовое значение")
    if value <= 0:
        raise _error(ErrorCode.NON_POSITIVE_VALUE, "Значение должно быть больше нуля")
    return value


def _validate_pair_amount(
    pair: AssetPair, direction: ConversionDirection, amount: Decimal
) -> None:
    if pair.kind == "crypto" and direction == "to_quote" and amount.as_tuple().exponent < -8:
        raise _error(
            ErrorCode.PRECISION_EXCEEDED, "Допустимо не более 8 знаков после запятой"
        )


class DecimalConversionService:
    def __init__(self, rates: RateService, open_uow: OpenUnitOfWork) -> None:
        self._rates = rates
        self._open_uow = open_uow

    async def convert(
        self, pair_id: UUID, direction: ConversionDirection, amount: str | Decimal
    ) -> ConversionResult:
        value = parse_amount(amount)
        if direction not in ("to_quote", "to_base"):
            raise _error(ErrorCode.INVALID_PAIR, "Некорректное направление конвертации")

        async with self._open_uow() as uow:
            pair = await uow.quotes.get_pair(pair_id)
        if pair is None:
            raise _error(ErrorCode.INVALID_PAIR, "Валютная пара недоступна")

        _validate_pair_amount(pair, direction, value)
        quote = await self._rates.get_current(pair_id)
        price = quote.price
        to_base = direction == "to_base"
        crypto_output = to_base and pair.kind == "crypto"
        unit = CRYPTO_UNIT if crypto_output else FIAT_UNIT
        code = pair.base_code if to_base else pair.quote_code

        # Учитываем разрядность операндов и результата, чтобы сохранить цифры
        # по обе стороны от границы округления.
        price_magnitude = -price.adjusted() if to_base else price.adjusted()
        integer_digits = max(0, value.adjusted() + price_magnitude + 2)
        operand_digits = len(value.as_tuple().digits) + len(price.as_tuple().digits)
        precision = max(50, integer_digits + operand_digits + 10)
        with localcontext(Context(prec=precision)):
            output = value / price if to_base else value * price
            if crypto_output and value < price * CRYPTO_UNIT:
                display = f"Менее 0,00000001 {code}"
            else:
                rounded = output.quantize(unit, rounding=ROUND_HALF_UP)
                display = f"{format(rounded, 'f').replace('.', ',')} {code}"

        return ConversionResult(pair_id, direction, value, output, quote, display)