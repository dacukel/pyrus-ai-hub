"""GATE E.4C, раздел 8: денежные значения без артефактов float.

ПОЧЕМУ ЭТО НЕ КОСМЕТИКА. `float(Decimal("94040022.57"))` даёт
94040022.5699997 — двоичная дробь не представляет десятичные копейки
точно. В отчёте это выглядит как испорченные данные, а при сложении
тысяч строк ошибка накапливается и итог перестаёт сходиться с реестром.
Postgres numeric приходит в Python как Decimal — точным; терялась
точность именно на границе сериализации, где Decimal приводили к float
«чтобы попал в JSON».

ФОРМАТ ОТВЕТА. Деньги отдаются СТРОКОЙ с ровно двумя знаками
("94040022.57"). Строка выбрана осознанно: JSON-число снова стало бы
double у любого клиента, и артефакт вернулся бы уже на его стороне.
Правило округления задано явно — ROUND_HALF_UP, как в бухгалтерии, а не
банковское ROUND_HALF_EVEN по умолчанию у Decimal.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

#: Денежная точность — копейки. Не настраивается: разная точность в
#: разных витринах и есть способ получить расходящиеся итоги.
MONEY_EXPONENT = Decimal("0.01")
ROUNDING_RULE = "ROUND_HALF_UP"

UNIT_CURRENCY_AMOUNT = "currency_amount"
UNIT_COUNT = "count"
UNIT_PERCENT = "percent"


def to_decimal(value: Any) -> Decimal | None:
    """Приводит к Decimal без промежуточного float."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        # Через str, а не Decimal(float): Decimal(0.1) развернёт двоичный
        # хвост на 50 знаков, str(0.1) даёт "0.1".
        return Decimal(str(value))
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            return Decimal(raw)
        except InvalidOperation:
            return None
    return None


def quantize_money(value: Any) -> Decimal | None:
    """Decimal, округлённый до копеек по явному правилу."""
    dec = to_decimal(value)
    if dec is None:
        return None
    return dec.quantize(MONEY_EXPONENT, rounding=ROUND_HALF_UP)


def money_str(value: Any) -> str | None:
    """Каноническая строка денежной суммы: "94040022.57"."""
    dec = quantize_money(value)
    if dec is None:
        return None
    return f"{dec:f}"


def money_metric(value: Any, *, currency: str | None = None, **extra: Any) -> dict[str, Any]:
    """Метрика с единицей измерения — раздел 8 требует их вместе.

    Голое число не сообщает, рубли это или количество задач. Именно на
    этом раньше и разошлись legacy-метрики: счётчик задач и сумма денег
    стояли в отчёте рядом, оба без единиц.
    """
    metric: dict[str, Any] = {
        "value": money_str(value),
        "unit": UNIT_CURRENCY_AMOUNT,
    }
    if currency:
        metric["currency"] = currency
    metric.update(extra)
    return metric


def count_metric(value: int | None, **extra: Any) -> dict[str, Any]:
    metric: dict[str, Any] = {"value": value, "unit": UNIT_COUNT}
    metric.update(extra)
    return metric


def totals_by_currency(rows: list[dict[str, Any]], *, amount_key: str = "amount",
                       currency_key: str = "currency") -> dict[str, str]:
    """Итоги по валютам строками, сложение — в Decimal.

    Складывать float и округлять в конце нельзя: ошибка уже накоплена.
    """
    sums: dict[str, Decimal] = {}
    for row in rows:
        amount = to_decimal(row.get(amount_key))
        if amount is None:
            continue
        currency = row.get(currency_key) or "UNKNOWN_CURRENCY"
        sums[currency] = sums.get(currency, Decimal(0)) + amount
    return {cur: f"{val.quantize(MONEY_EXPONENT, rounding=ROUND_HALF_UP):f}"
            for cur, val in sorted(sums.items())}


def serialize_money_fields(row: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    """Переводит перечисленные поля строки в канонические денежные строки."""
    for name in fields:
        if name in row:
            row[name] = money_str(row[name])
    return row
