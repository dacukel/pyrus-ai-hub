"""GATE E.2, раздел 3: инварианты, нарушение которых обязано ронять деплой.

ЗАЧЕМ ИМЕННО ТЕСТОМ. Двойной учёт GATE E.1 существовал месяцами не из-за
сложности, а потому что никто не сравнивал витрины между собой: каждая
считала «правильно» по-своему. Пока согласованность не проверяется
автоматически, она держится на памяти автора и живёт до первого рефакторинга.

Инвариант: при ОДИНАКОВЫХ фильтрах (ось даты, окно, scope, статусы,
валюта) сумма строк регистра = итог сводки = итог календаря = итог
выгрузки, отдельно по каждой валюте.

Тесты идут по РЕАЛЬНЫМ данным, а не по фикстуре: расхождение витрин —
именно тот класс дефектов, который на синтетике из трёх строк не виден.
"""

from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.canonical import canonical_payment_view as cpv
from app.services.canonical.marts import (
    get_financial_overview,
    get_payment_calendar,
    get_payment_register,
)

# Окна выбраны так, чтобы покрыть и плотный период, и пустой.
_WINDOWS = [
    ("2026-07-01", "2026-07-31"),
    ("2026-08-01", "2026-08-26"),
    ("2020-01-01", "2020-12-31"),  # заведомо пусто — ноль тоже должен сходиться
]

# GATE E.4C, раздел 8: допуск на округление УБРАН, сравнение стало точным.
#
# Прежний _CENT = 0.011 существовал не потому, что суммы могут расходиться
# на копейку, а потому, что витрины отдавали float: Decimal("94040022.57")
# превращался в 94040022.5699997, и точное равенство было недостижимо.
# Теперь деньги возвращаются десятичными строками, поэтому равенство
# проверяется как равенство — допуск скрывал бы настоящее расхождение.


def _dec(value: object) -> Decimal:
    if value is None:
        return Decimal(0)
    return Decimal(str(value))


def _sum_rows_by_currency(items: list[dict]) -> dict[str, Decimal]:
    totals: dict[str, Decimal] = {}
    for item in items:
        if item.get("amount_ambiguous"):
            continue
        amount = item.get("amount")
        if amount is None:
            continue
        key = item.get("currency") or "UNKNOWN_CURRENCY"
        totals[key] = totals.get(key, Decimal(0)) + _dec(amount)
    return totals


def _compare(left: dict, right: dict, label: str) -> None:
    keys = set(left) | set(right)
    for key in keys:
        a, b = _dec(left.get(key)), _dec(right.get(key))
        assert a == b, f"{label}: валюта {key}: {a} != {b}"


@pytest.mark.parametrize(("date_from", "date_to"), _WINDOWS)
def test_register_rows_equal_register_totals(
    db_session: Session, date_from: str, date_to: str
) -> None:
    """Итог самого регистра обязан быть суммой его же строк.

    Проверяется первым: если витрина расходится сама с собой, сравнивать
    её с другими бессмысленно."""
    result = get_payment_register(
        db_session, date_field="payment_date",
        date_from=date_from, date_to=date_to, limit=100_000,
    )
    assert not result["truncated"], "окно слишком большое — итоги посчитаны не по всем строкам"
    _compare(
        _sum_rows_by_currency(result["items"]),
        result["totals_by_currency"],
        f"регистр сам с собой {date_from}..{date_to}",
    )


@pytest.mark.parametrize(("date_from", "date_to"), _WINDOWS)
def test_overview_equals_register(db_session: Session, date_from: str, date_to: str) -> None:
    register = get_payment_register(
        db_session, date_field="payment_date",
        date_from=date_from, date_to=date_to, limit=100_000,
    )
    overview = get_financial_overview(
        db_session, date_axis="payment_date", date_from=date_from, date_to=date_to
    )
    _compare(
        register["totals_by_currency"],
        overview["canonical_payment_total"],
        f"сводка vs регистр {date_from}..{date_to}",
    )
    assert overview["task_count"] == register["count"]


@pytest.mark.parametrize(("date_from", "date_to"), _WINDOWS)
def test_calendar_equals_register_on_same_axis(
    db_session: Session, date_from: str, date_to: str
) -> None:
    """Календарь и регистр расходятся ТОЛЬКО осью даты по умолчанию.
    На одной оси с одинаковым окном их итоги обязаны совпасть."""
    register = get_payment_register(
        db_session, date_field="payment_date",
        date_from=date_from, date_to=date_to, limit=100_000,
    )
    calendar = get_payment_calendar(
        db_session, date_field="payment_date",
        date_from=date_from, date_to=date_to, limit=100_000,
    )
    _compare(
        register["totals_by_currency"],
        calendar["totals_by_currency"],
        f"календарь vs регистр {date_from}..{date_to}",
    )


@pytest.mark.parametrize(("date_from", "date_to"), _WINDOWS)
def test_export_equals_register(db_session: Session, date_from: str, date_to: str) -> None:
    """Выгрузка обязана содержать ровно те же деньги, что показывает
    регистр: расхождение экрана и файла — самый дорогой вид расхождения,
    потому что обнаруживается уже после отправки."""
    from app.services.canonical import canonical_payment_view as cpv
    from app.services.canonical.dataset_builder import DatasetRequest, build_dataset

    register = get_payment_register(
        db_session, date_field="payment_date",
        date_from=date_from, date_to=date_to, limit=100_000,
    )
    # GATE E.4C, раздел 2: агрегат берёт условия у КАНОНИЧЕСКОГО сервиса,
    # а не собирает границы сам. Прежний вариант передавал period_end уже
    # с ручным «+1 день» — то есть тест обходил ровно тот дефект границ,
    # из-за которого живая выгрузка возвращала ноль строк, и потому его
    # не ловил.
    dataset = build_dataset(
        db_session,
        DatasetRequest(
            domain="financial",
            fields=[],
            group_by=["currency"],
            aggregations=[("sum", "amount_total")],
            canonical_query=cpv.PaymentQuery(
                date_axis="payment_date", date_from=date_from, date_to=date_to
            ),
            limit=1000,
        ),
    )
    export_totals = {
        (row["currency"] or "UNKNOWN_CURRENCY"): _dec(row["sum_amount_total"])
        for row in dataset["rows"]
    }
    _compare(
        register["totals_by_currency"], export_totals,
        f"выгрузка vs регистр {date_from}..{date_to}",
    )


def test_axes_are_not_interchangeable(db_session: Session) -> None:
    """Прямой регресс на дефект XLSM: «за июль» по дате платежа и по дате
    создания — РАЗНЫЕ множества. Если они совпали, фильтр не работает."""
    by_payment = get_payment_register(
        db_session, date_field="payment_date",
        date_from="2026-07-01", date_to="2026-07-31", limit=100_000,
    )
    by_created = get_payment_register(
        db_session, date_field="task_created",
        date_from="2026-07-01", date_to="2026-07-31", limit=100_000,
    )
    ids_payment = {i["task_id"] for i in by_payment["items"]}
    ids_created = {i["task_id"] for i in by_created["items"]}

    assert by_payment["date_axis_used"] == "payment_date"
    assert by_created["date_axis_used"] == "task_created"
    assert ids_payment != ids_created, "оси дат дают одинаковый набор — фильтр не применяется"
    assert ids_payment - ids_created, "нет платежей, оплаченных в июле но созданных раньше"


def test_every_response_names_its_date_axis(db_session: Session) -> None:
    """Раздел 8: ответ обязан назвать ось. Молчание об оси — это ровно то,
    из-за чего книга «на дату» вводила казначейство в заблуждение."""
    for axis in cpv.DATE_AXES:
        r = get_payment_register(db_session, date_field=axis, limit=1)
        assert r["date_axis_used"] == axis
        assert r["trust"]["date_axis_used"] == axis


def test_one_payment_fact_per_task_globally(db_session: Session) -> None:
    dupes = db_session.execute(
        text(
            "SELECT count(*) FROM (SELECT task_id FROM payment_facts "
            "GROUP BY task_id HAVING count(*) > 1) q"
        )
    ).scalar_one()
    assert dupes == 0


def test_legacy_headline_is_not_exposed_as_result(db_session: Session) -> None:
    """Раздел 1: владелец не должен получать field-level сумму как итог."""
    overview = get_financial_overview(db_session)

    assert "canonical_payment_total" in overview
    legacy = overview["legacy_diagnostic"]
    assert legacy["legacy_metric_deprecated"] is True
    assert legacy["legacy_metric_status"] == "UNRELIABLE"
    # Legacy-сумма живёт ТОЛЬКО внутри diagnostic-блока.
    assert "legacy_field_fact_sum" not in overview
    assert "legacy_fact_sum" not in overview
    top_level_numbers = {
        k for k, v in overview.items()
        if isinstance(v, int | float) and not isinstance(v, bool)
    }
    assert "legacy_double_count_amount" not in top_level_numbers


def test_deny_all_scope_returns_nothing_not_everything(db_session: Session) -> None:
    """Роль без доступа обязана получить ПУСТО, а не всё.

    source_scope_sql отдаёт «1=0» без параметров — ровно так же, как
    ALL_ALLOWED отдаёт «1=1» без параметров. В первой версии переноса
    scope в PaymentQuery это различие терялось, и запрет читался как
    «ограничений нет». Тест закрывает именно эту подмену."""
    query = cpv.PaymentQuery(deny_all=True)
    aggregates = cpv.aggregate(db_session, query)
    assert aggregates["row_count"] == 0
    assert aggregates["totals_by_currency"] == {}

    rows, _ = cpv.fetch_rows(db_session, query)
    assert rows == []
