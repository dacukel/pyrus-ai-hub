"""GATE E.4D, раздел 17: генерируемый набор доказательных проверок.

ЗАЧЕМ ГЕНЕРАЦИЯ, А НЕ СПИСОК ПРИМЕРОВ. Ложный дубль возник не из-за
экзотики, а из-за обычного совпадения: одинаковая сумма и дата при разном
основании. Такие совпадения встречаются в каждом домене — налоги, аренда,
подряд, закупки, ИТ, охрана. Набор ниже строит их систематически:
одинаковое делаем одинаковым намеренно, различающее меняем по одному
признаку и требуем, чтобы решение зависело именно от него.

ЧТО ПРОВЕРЯЕТСЯ. Прежде всего ОТСУТСТВИЕ ложных срабатываний: ни один
случай с доказанным различием основания не должен получить
CONFIRMED_DUPLICATE. Обратная ошибка тоже важна — настоящий дубль обязан
опознаваться, иначе осторожность превращается в слепоту.
"""

from __future__ import annotations

import datetime
import itertools

import pytest

from app.services.canonical import payment_duplicates as dup
from app.services.canonical.task_evidence import TaskEvidenceBundle

# Домены и характерные для них поля основания. Значения взяты
# правдоподобные, но синтетические: тест проверяет ПРАВИЛО, а не данные.
DOMAINS: dict[str, dict[str, str]] = {
    "налоги": {"Вид налога": "Test service", "Договор": "TEST-CONTRACT-001"},
    "аренда": {"Договор": "АР-2024/17"},
    "подряд": {"Договор": "СМР-88"},
    "закупки": {"Договор": "ЗК-2026-114"},
    "ИТ": {"Договор": "IT-SUP-9"},
    "техобслуживание": {"Договор": "ТО-45"},
    "юридические": {"Договор": "ЮР-7"},
    "недвижимость": {"Договор": "НД-3"},
    "охрана": {"Договор": "ЧОП-12"},
    "документы": {"Договор": "ДОК-1"},
}

PERIODS = ["1 квартал 2026", "2 квартал 2026", "3 квартал 2026", "август 2026"]
AMOUNTS = ["110036.14", "5000.00", "1250000.50", "99.99"]

_task_counter = itertools.count(900_000_000)


def _make(
    *, amount: str, period: str | None, contract: str | None,
    order: str | None, extra: dict[str, str] | None = None,
    inn: str = "7000000001", payment_date: datetime.date | None = None,
) -> TaskEvidenceBundle:
    payment = {
        "amount_total": amount,
        "currency": "RUB",
        "payment_date": payment_date or datetime.date(2026, 8, 21),
        "payment_order_number": order,
        "payer_legal_entity_name": "ооо test organization",
        "counterparty_name": "контрагент",
        "counterparty_inn": inn,
        "payment_purpose": None, "site_object": None, "contract_number": None,
        "due_date": None, "planned_payment_date": None,
    }
    raw = []
    if period:
        raw.append({"field_id": 4, "name": "Период", "type": "text", "value": period})
    if contract:
        raw.append({"field_id": 9, "name": "Договор", "type": "text", "value": contract})
    for name, value in (extra or {}).items():
        raw.append({"field_id": 99, "name": name, "type": "text", "value": value})

    task_id = next(_task_counter)
    bundle = TaskEvidenceBundle(task_id=task_id)
    bundle.identity = {"form_id": 700005, "pyrus_url": f"https://pyrus.com/t#id{task_id}"}
    bundle.canonical = {"payment": payment, "task_fact": None}
    bundle.raw_fields = raw
    return bundle


def _cases() -> list[tuple[str, str, TaskEvidenceBundle, TaskEvidenceBundle, str]]:
    """(id, класс ожидания, левый, правый, пояснение)."""
    out = []
    for domain, fields in DOMAINS.items():
        contract = fields.get("Договор")
        for amount in AMOUNTS:
            # 1. Разные периоды при одном договоре — повторяющийся платёж.
            out.append((
                f"{domain}-{amount}-recurring", dup.RECURRING_PAYMENT,
                _make(amount=amount, period=PERIODS[0], contract=contract, order="1", extra=fields),
                _make(amount=amount, period=PERIODS[1], contract=contract, order="2", extra=fields),
                "один договор, разные периоды",
            ))
            # 2. Разные договоры при одном периоде.
            out.append((
                f"{domain}-{amount}-other-contract", dup.DIFFERENT_CONTRACT,
                _make(amount=amount, period=PERIODS[0], contract=contract, order="1", extra=fields),
                _make(amount=amount, period=PERIODS[0], contract=f"{contract}-B", order="1", extra=fields),
                "разные договоры",
            ))
            # 3. Всё совпало, кроме номера ПП.
            out.append((
                f"{domain}-{amount}-other-order", dup.DIFFERENT_PAYMENT_ORDER,
                _make(amount=amount, period=PERIODS[0], contract=contract, order="10", extra=fields),
                _make(amount=amount, period=PERIODS[0], contract=contract, order="11", extra=fields),
                "разные платёжные поручения",
            ))
            # 4. Настоящий дубль: основание совпало полностью.
            out.append((
                f"{domain}-{amount}-true-duplicate", dup.CONFIRMED_DUPLICATE,
                _make(amount=amount, period=PERIODS[0], contract=contract, order="7", extra=fields),
                _make(amount=amount, period=PERIODS[0], contract=contract, order="7", extra=fields),
                "период, договор и ПП совпали",
            ))
            # 5. Основание неизвестно — вывод не делается.
            out.append((
                f"{domain}-{amount}-no-basis", dup.INSUFFICIENT_EVIDENCE,
                _make(amount=amount, period=None, contract=None, order=None),
                _make(amount=amount, period=None, contract=None, order=None),
                "нет периода, договора и ПП",
            ))
    return out


CASES = _cases()


def test_generated_case_count_is_meaningful() -> None:
    """Набор должен быть достаточно широким, чтобы что-то значить."""
    assert len(CASES) >= 200, f"сгенерировано лишь {len(CASES)} случаев"


@pytest.mark.parametrize(
    ("case_id", "expected", "left", "right", "why"),
    CASES,
    ids=[c[0] for c in CASES],
)
def test_generated_evidence_case(
    case_id: str, expected: str, left: TaskEvidenceBundle,
    right: TaskEvidenceBundle, why: str,
) -> None:
    result = dup.compare_payments(left, right)
    assert result.decision == expected, (
        f"{case_id}: ожидалось {expected}, получено {result.decision} "
        f"({why}); причина: {result.reason}"
    )


def test_no_false_positives_across_generated_set() -> None:
    """Главная метрика набора: доля ложных дублей должна быть нулевой."""
    false_positives = []
    for case_id, expected, left, right, _why in CASES:
        if expected == dup.CONFIRMED_DUPLICATE:
            continue
        decision = dup.compare_payments(left, right).decision
        if decision == dup.CONFIRMED_DUPLICATE:
            false_positives.append(case_id)
    assert not false_positives, f"ложные дубли: {false_positives[:5]}"


def test_no_false_negatives_on_true_duplicates() -> None:
    """Обратная ошибка: настоящий дубль обязан опознаваться."""
    missed = []
    for case_id, expected, left, right, _why in CASES:
        if expected != dup.CONFIRMED_DUPLICATE:
            continue
        if dup.compare_payments(left, right).decision != dup.CONFIRMED_DUPLICATE:
            missed.append(case_id)
    assert not missed, f"пропущенные дубли: {missed[:5]}"


def test_every_decision_names_distinguishing_evidence() -> None:
    """Раздел 6: решение обязано называть, ЧЕМ платежи различаются."""
    for case_id, expected, left, right, _why in CASES:
        if expected in (dup.CONFIRMED_DUPLICATE, dup.INSUFFICIENT_EVIDENCE):
            continue
        result = dup.compare_payments(left, right)
        assert result.distinguishing_fields, f"{case_id}: различия не перечислены"
        assert result.reason, f"{case_id}: решение без причины"
        assert result.evidence_links, f"{case_id}: нет ссылок на задачи"
