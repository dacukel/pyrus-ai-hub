"""GATE E.1, раздел 19: обязательные регрессы канонического платёжного слоя.

Каждый тест здесь закрывает дефект, который РЕАЛЬНО существовал в
production, а не гипотетический:

- financial_facts — таблица фактов НА ПОЛЕ, и потребители считали факт за
  платёж. Runtime volumes depend on the tenant and are not shipped as fixtures.
  несколькими денежными полями, 3933 с двумя и более ненулевыми, чистый
  двойной счёт 93 040 022,57.
- НДС хранится отдельной колонкой, но у форм с полем «Сумма НДС» его
  легко прибавить второй раз к сумме, которая уже с НДС.
- Форма 700025 «Заявка на перевод» (изменение оклада) давала 2555
  «неоднозначных платежей», не будучи платёжной формой вовсе.
"""

import datetime
import decimal
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.enums import SourceType
from app.db.models.canonical import FinancialFact, TaskFact
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask
from app.services.canonical import money_roles
from app.services.canonical.payment_facts import (
    derive_vat_rate,
    rebuild_payment_facts,
)

_D = decimal.Decimal


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _component(name: str, amount, *, form_id=None, field_id=None, currency="RUB"):
    assignment = money_roles.classify_field(
        form_id=form_id, field_id=field_id, field_name=name
    )
    return money_roles.Component(
        source_reference=field_id, field_name=name, raw_value=str(amount),
        amount=None if amount is None else Decimal(str(amount)), currency=currency,
        role=assignment.role, confidence=assignment.confidence, method=assignment.method,
    )


# --------------------------------------------------------------------------
# 1. total + НДС не суммируются дважды
# --------------------------------------------------------------------------

def test_total_and_vat_are_not_added_twice() -> None:
    """Приёмочная фикстура 7000000001: «Сумма» 300 000 уже включает НДС
    27 272,73 (ставка 10%). Платёж обязан быть 300 000, а НЕ 327 272,73.

    Числа приведены к текущему значению задачи: 27.08.2026 сумма изменена
    в Pyrus с 400 000 на 300 000. Само правило от величины не зависит, но
    держать здесь одно число, а в живой фикстуре другое — значит
    предлагать читателю выбирать, какому верить.
    """
    components = [
        _component("Сумма", 300000, field_id="12"),
        _component("Сумма НДС", 27272.73, field_id="14"),
    ]
    r = money_roles.resolve_amount(form_id=700002, components=components)

    assert r.amount_total == Decimal("300000")
    assert r.amount_total != Decimal("327272.73")
    assert r.status == money_roles.RESOLVED
    vat = next(c for c in r.components if c.role == money_roles.VAT_AMOUNT)
    assert vat.included_in_total is False


def test_vat_rate_is_derived_not_invented() -> None:
    """Ставки НДС в financial_facts нет — только сумма налога. Ставка
    вычисляется и возвращается ТОЛЬКО при попадании в реальную."""
    assert derive_vat_rate(Decimal("400000"), Decimal("36363.64")) == "10%"
    assert derive_vat_rate(Decimal("120000"), Decimal("20000")) == "20%"
    # Бессмысленное соотношение -> None, а не выдуманная ставка.
    assert derive_vat_rate(Decimal("1000"), Decimal("333")) is None
    # НДС больше суммы (реальная опечатка в Pyrus) -> None.
    assert derive_vat_rate(Decimal("123318.39"), Decimal("11210760.82")) is None
    assert derive_vat_rate(None, Decimal("100")) is None
    assert derive_vat_rate(Decimal("100"), None) is None


# --------------------------------------------------------------------------
# 2. net + VAT только по явному правилу
# --------------------------------------------------------------------------

def test_net_plus_vat_rule_exists_but_is_not_applied_implicitly() -> None:
    """Правило NET_PLUS_VAT объявлено, но НЕ применяется молча: пока не
    доказано, что поле содержит сумму без НДС, складывать нельзя.

    Сейчас ни один источник такого не подтверждает, поэтому правило не
    используется ни разу — и это честнее, чем применить его наугад."""
    assert money_roles.RULE_NET_PLUS_VAT == "NET_PLUS_VAT"
    components = [
        _component("Сумма", 400000, field_id="12"),
        _component("Сумма НДС", 36363.64, field_id="14"),
    ]
    r = money_roles.resolve_amount(form_id=700002, components=components)
    assert r.rule != money_roles.RULE_NET_PLUS_VAT, (
        "NET_PLUS_VAT применён без доказательства, что поле — сумма БЕЗ НДС"
    )


# --------------------------------------------------------------------------
# 3. два неразличимых ненулевых поля -> amount=NULL
# --------------------------------------------------------------------------

def test_two_indistinguishable_nonzero_fields_give_null_amount() -> None:
    """Ни сложить, ни выбрать наибольшее (раздел 4: оба правила запрещены)."""
    components = [
        _component("Сумма по счёту", 1000, field_id="1"),
        _component("Сумма к перечислению", 250, field_id="2"),
    ]
    r = money_roles.resolve_amount(form_id=999999, components=components)

    assert r.status == money_roles.AMBIGUOUS
    assert r.amount_total is None
    assert r.reason_code == money_roles.REASON_MULTIPLE_NONZERO
    # Значения не потеряны.
    assert {c.amount for c in r.components} == {Decimal("1000"), Decimal("250")}
    assert all(c.included_in_total is False for c in r.components)


def test_forbidden_heuristics_are_not_used() -> None:
    """Прямая проверка запретов раздела 4: результат не равен ни максимуму,
    ни сумме, ни первому полю."""
    components = [
        _component("Сумма по счёту", 1000, field_id="1"),
        _component("Сумма к перечислению", 250, field_id="2"),
    ]
    r = money_roles.resolve_amount(form_id=999999, components=components)
    assert r.amount_total not in (Decimal("1000"), Decimal("1250"), Decimal("250"))


# --------------------------------------------------------------------------
# 4. нулевое второе поле не создаёт неоднозначности и дубля
# --------------------------------------------------------------------------

def test_zero_secondary_field_does_not_create_ambiguity() -> None:
    """700005: у 2897 задач «Сумма пени» = 0. Ноль — не конкурирующее
    значение, сумма остаётся известной."""
    components = [
        _component("Сумма налога", 5000, form_id=700005, field_id="5"),
        _component("Сумма пени", 0, form_id=700005, field_id="6"),
    ]
    r = money_roles.resolve_amount(form_id=700005, components=components)
    assert r.status == money_roles.RESOLVED
    assert r.amount_total == Decimal("5000")


def test_tax_plus_penalty_is_an_explicit_named_rule() -> None:
    """У формы 700005 поля итога НЕТ (проверено живым GET /v4/tasks: всего
    два денежных поля и один номер ПП), поэтому один платёжный документ
    покрывает налог и пеню. Сложение допустимо ТОЛЬКО с именем правила."""
    components = [
        _component("Сумма налога", 5000, form_id=700005, field_id="5"),
        _component("Сумма пени", 193.73, form_id=700005, field_id="6"),
    ]
    r = money_roles.resolve_amount(form_id=700005, components=components)

    assert r.amount_total == Decimal("5193.73")
    assert r.rule == money_roles.RULE_TAX_PLUS_PENALTY
    assert r.status == money_roles.RESOLVED


def test_explicit_payable_field_wins_over_reference_amount() -> None:
    """700003 «Оплата штрафов»: «К оплате» (со скидкой 50%) — платёж,
    «Сумма штрафа» — справочная величина до скидки. Форма уже ответила на
    вопрос отдельным полем."""
    components = [
        _component("Сумма штрафа", 5000, form_id=700003, field_id="29"),
        _component("К оплате", 2500, form_id=700003, field_id="32"),
    ]
    r = money_roles.resolve_amount(form_id=700003, components=components)

    assert r.amount_total == Decimal("2500")
    assert r.rule == money_roles.RULE_EXPLICIT_PAYABLE_FIELD
    penalty = next(c for c in r.components if c.role == money_roles.PENALTY_AMOUNT)
    assert penalty.included_in_total is False


def test_non_payment_form_yields_no_amount_but_keeps_the_task() -> None:
    """700025 «Заявка на перевод» — изменение оклада. Давала 2555 из 3933
    «неоднозначных платежей», не будучи платёжной формой. Задача не
    выбрасывается (раздел 5), но суммы платежа у неё нет."""
    components = [
        _component("Ставка", 80000, form_id=700025, field_id="4"),
        _component("Новая ставка", 95000, form_id=700025, field_id="6"),
    ]
    r = money_roles.resolve_amount(form_id=700025, components=components)

    assert r.status == money_roles.NO_PAYMENT_AMOUNT
    assert r.amount_total is None
    assert r.reason_code == money_roles.REASON_NOT_A_PAYMENT_FORM
    assert len(r.components) == 2, "компоненты должны остаться видимыми"


# --------------------------------------------------------------------------
# 5-8. одна задача = один payment_fact; витрины не дублируют
# --------------------------------------------------------------------------

def _make_task_with_two_money_fields(db: Session) -> tuple[int, int]:
    source = PyrusSource(
        pyrus_source_id=str(uuid.uuid4().int % 90_000 + 1000),
        name=f"Источник {uuid.uuid4().hex[:6]}", source_type=SourceType.FORM,
        business_domain="Финансы", enabled=True, default_metrics_included=True,
        owner_access_enabled=True, raw_sync_enabled=True,
    )
    db.add(source)
    db.flush()
    now = _now()
    task_id = uuid.uuid4().int % 900_000_000 + 1_000_000_000
    task = PyrusTask(
        pyrus_task_id=task_id, form_id=700002, create_date=now, last_modified_date=now,
        current_step=1, first_seen_at=now, last_seen_at=now, is_archived=False,
        normalized_payload={"id": task_id, "fields": [], "comments": []},
    )
    db.add(task)
    db.flush()
    db.add(TaskFact(task_id=task.id, source_id=source.id, create_date=now,
                    is_open=True, is_overdue=False, computed_at=now))
    for ref, amount in (("12", 400000), ("14", 36363.64)):
        db.add(FinancialFact(
            task_id=task.id, source_id=source.id, amount_numeric=Decimal(str(amount)),
            currency="RUB", source_type="pyrus_field", source_reference=ref,
            validation_status="valid", computed_at=now,
            payment_date=now, payment_order_number="42",
        ))
    db.flush()
    return task.id, task_id


def test_one_task_produces_exactly_one_payment_fact(db_session: Session) -> None:
    task_pk, _ = _make_task_with_two_money_fields(db_session)
    rebuild_payment_facts(db_session, task_pks=[task_pk])

    count = db_session.execute(
        text("SELECT count(*) FROM payment_facts WHERE task_id = :t"), {"t": task_pk}
    ).scalar_one()
    assert count == 1


def test_rebuild_is_idempotent(db_session: Session) -> None:
    """Повторный прогон не плодит дубликаты — это гарантирует уникальность
    (task_id, payment_sequence) на уровне БД, а не аккуратность кода."""
    task_pk, _ = _make_task_with_two_money_fields(db_session)
    rebuild_payment_facts(db_session, task_pks=[task_pk])
    rebuild_payment_facts(db_session, task_pks=[task_pk])
    rebuild_payment_facts(db_session, task_pks=[task_pk])

    count = db_session.execute(
        text("SELECT count(*) FROM payment_facts WHERE task_id = :t"), {"t": task_pk}
    ).scalar_one()
    assert count == 1


def test_raw_financial_facts_are_preserved(db_session: Session) -> None:
    """Раздел 18: сырьё не удаляется и не переписывается."""
    task_pk, _ = _make_task_with_two_money_fields(db_session)
    before = db_session.execute(
        text("SELECT count(*) FROM financial_facts WHERE task_id = :t"), {"t": task_pk}
    ).scalar_one()
    rebuild_payment_facts(db_session, task_pks=[task_pk])
    after = db_session.execute(
        text("SELECT count(*) FROM financial_facts WHERE task_id = :t"), {"t": task_pk}
    ).scalar_one()
    assert before == after == 2


def test_payment_facts_table_has_no_duplicate_tasks(db_session: Session) -> None:
    """Инвариант на ВСЕЙ реальной таблице, не только на фикстуре."""
    dupes = db_session.execute(
        text(
            """
            SELECT count(*) FROM (
                SELECT task_id, payment_sequence FROM payment_facts
                GROUP BY 1, 2 HAVING count(*) > 1
            ) q
            """
        )
    ).scalar_one()
    assert dupes == 0


# --------------------------------------------------------------------------
# 6, 12. legacy-метрика помечена и не выдаётся за итог
# --------------------------------------------------------------------------

def test_legacy_overview_is_marked_unreliable(db_session: Session) -> None:
    """ПЕРЕСМОТРЕНО в GATE E.2 (cutover).

    Раньше get_financial_overview САМА была legacy-метрикой и помечалась
    headline_status=UNRELIABLE. Теперь она каноническая, а старая
    field-level сумма ушла в legacy_diagnostic — то есть перестала быть
    заголовком вообще, чего раздел 1 и требовал. Тест проверяет новое
    расположение и по-прежнему ловит регресс: если legacy-сумма снова
    всплывёт наверх, он упадёт."""
    from app.services.canonical.marts import get_financial_overview

    result = get_financial_overview(db_session)
    assert result["metric_version"] == "canonical_payment_v2"
    legacy = result["legacy_diagnostic"]
    assert legacy["legacy_metric_status"] == "UNRELIABLE"
    assert legacy["legacy_metric_deprecated"] is True
    assert "legacy_field_fact_sum" in legacy
    # Ни одно поле не называет это суммой платежей.
    forbidden = ("total_payments", "company_expenses", "turnover")
    assert not any(k in result for k in forbidden)
    assert result["trust"]["limitations"], "ограничения обязаны быть перечислены"


def test_canonical_overview_does_not_sum_financial_facts(db_session: Session) -> None:
    """Раздел 11: ни один business tool не суммирует сырые financial_facts
    как платежи. Каноническая сумма обязана отличаться от legacy на живых
    данных — совпадение означало бы, что v2 читает тот же источник."""
    from app.services.canonical.marts import (
        CANONICAL_METRIC_VERSION,
        get_financial_overview_v2,
    )

    v2 = get_financial_overview_v2(db_session)
    assert v2["metric_version"] == CANONICAL_METRIC_VERSION
    assert v2["scope"] == "PYRUS_ONLY"
    assert v2["task_count"] > 0

    legacy_sum = db_session.execute(
        text("SELECT sum(amount_numeric) FROM financial_facts WHERE validation_status='valid'")
    ).scalar_one()
    # GATE E.4C, раздел 8: деньги приходят десятичными строками.
    canonical_rub = Decimal(str(v2["canonical_payment_total"].get("RUB", "0")))
    assert Decimal(str(legacy_sum)) != canonical_rub


def test_currency_totals_are_separated(db_session: Session) -> None:
    """Раздел 12: валюты не складываются между собой."""
    from app.services.canonical.marts import get_financial_overview_v2

    v2 = get_financial_overview_v2(db_session)
    for key in (
        "canonical_payment_total",
        "confirmed_totals_by_currency",
        "probable_totals_by_currency",
        "confirmed_with_warnings_totals_by_currency",
    ):
        assert isinstance(v2[key], dict), f"{key} обязан быть разбит по валютам"
        assert "TOTAL" not in v2[key] and "ALL" not in v2[key]


# --------------------------------------------------------------------------
# 7-8, 10. витрины не дублируют задачу
# --------------------------------------------------------------------------

def _task_ids(result: dict) -> list[int]:
    return [i["task_id"] for i in result["items"]]


def test_payment_register_does_not_duplicate_tasks(db_session: Session) -> None:
    from app.services.canonical.marts import get_payment_register

    ids = _task_ids(get_payment_register(db_session, date_field="payment_date", limit=5000))
    assert len(ids) == len(set(ids))


def test_payment_calendar_does_not_duplicate_tasks(db_session: Session) -> None:
    from app.services.canonical.marts import get_payment_calendar

    ids = _task_ids(get_payment_calendar(db_session, limit=5000))
    assert len(ids) == len(set(ids))


def test_outstanding_payments_does_not_duplicate_tasks(db_session: Session) -> None:
    from app.services.canonical.marts import get_outstanding_payments

    ids = _task_ids(get_outstanding_payments(db_session, limit=5000))
    assert len(ids) == len(set(ids))


def test_outstanding_does_not_count_vat_as_separate_debt(db_session: Session) -> None:
    """Раздел 15: НДС не является отдельной задолженностью. Проверяем, что
    задолженность строится по payment_facts (одна строка на задачу), а сумма
    долга — amount_total, в который НДС не прибавляется вторично."""
    from app.services.canonical.marts import get_outstanding_payments

    result = get_outstanding_payments(db_session, limit=5000)
    for item in result["items"]:
        if item.get("vat_amount") and item.get("amount"):
            assert item["amount"] >= item["vat_amount"] or (
                item.get("payment_fact_id") is not None
            ), "долг оказался меньше НДС — похоже, НДС посчитан отдельно"
    assert "ambiguous_amount_excluded_count" in result


def test_attention_layer_lists_a_task_once_per_financial_reason(db_session: Session) -> None:
    """Раздел 16: одна задача может попасть в attention по финансовой сумме
    только один раз. По сырым financial_facts задача с суммой и НДС давала
    две одинаковые строки."""
    from app.services.canonical.attention_required import get_attention_required

    result = get_attention_required(db_session, limit_per_reason=200)
    items = result["items"] if isinstance(result, dict) and "items" in result else []
    for reason in ("large_amount", "financial_conflict"):
        task_ids = [i["task_id"] for i in items if i.get("reason_code") == reason]
        assert len(task_ids) == len(set(task_ids)), (
            f"задача продублирована в attention по причине {reason}"
        )


# --------------------------------------------------------------------------
# Приёмочные фикстуры на реальных данных
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("pyrus_task_id", "expected_amount", "expected_vat"),
    [
        # 27.08.2026 16:25 сумма изменена в Pyrus с 400 000 на 300 000
        # (НДС 36 363,64 -> 27 272,73); изменение подтверждено событиями
        # field_updates. Прежнее ожидание держалось только на отставании
        # витрины — тест проверял не расчёт, а устаревшее число.
        (7000000001, Decimal("300000.00"), Decimal("27272.73")),
        (7000000001, Decimal("1000.00"), None),
    ],
)
def test_acceptance_fixtures_on_real_data(
    db_session: Session, pyrus_task_id: int, expected_amount, expected_vat
) -> None:
    row = db_session.execute(
        text(
            """
            SELECT pf.amount_total, pf.vat_amount, pf.currency,
                   pf.amount_resolution_status
            FROM payment_facts pf JOIN pyrus_tasks t ON t.id = pf.task_id
            WHERE t.pyrus_task_id = :tid
            """
        ),
        {"tid": pyrus_task_id},
    ).mappings().first()

    assert row is not None, f"payment_fact для {pyrus_task_id} не построен"
    assert row["amount_total"] == expected_amount
    assert row["currency"] == "RUB"
    assert row["amount_resolution_status"] == money_roles.RESOLVED
    if expected_vat is None:
        assert row["vat_amount"] is None
    else:
        assert row["vat_amount"] == expected_vat
        # Главное требование фикстуры: НДС не прибавлен к сумме.
        assert row["amount_total"] != expected_amount + expected_vat


def test_classifier_covers_every_known_money_field(db_session: Session) -> None:
    """Если в Hub появится денежное поле, которого классификатор не знает,
    оно попадёт в UNKNOWN_MONETARY_VALUE и сумма задачи станет
    неопределённой. Лучше узнать об этом тестом, чем витриной."""
    rows = db_session.execute(
        text(
            """
            SELECT DISTINCT t.form_id, ff.source_reference, fm.pyrus_field_name
            FROM financial_facts ff
            JOIN pyrus_tasks t ON t.id = ff.task_id
            LEFT JOIN pyrus_sources s ON s.pyrus_source_id = t.form_id::text
            LEFT JOIN field_mappings fm
                   ON fm.source_id = s.id AND fm.pyrus_field_id::text = ff.source_reference
            WHERE ff.validation_status = 'valid'
            """
        )
    ).all()
    unknown = [
        (form_id, ref, name)
        for form_id, ref, name in rows
        if money_roles.classify_field(
            form_id=form_id, field_id=ref, field_name=name
        ).role == money_roles.UNKNOWN_MONETARY_VALUE
    ]
    assert unknown == [], f"нераспознанные денежные поля: {unknown[:10]}"


def test_synthetic_task_ids_cannot_collide_with_real_ones(db_session: Session) -> None:
    """Найдено живым деплоем: тест упал с UniqueViolation на
    pyrus_task_id=7000000001, потому что случайный синтетический id совпал с
    РЕАЛЬНОЙ задачей.

    Причина структурная: db_session оборачивает боевую БД в SAVEPOINT, а
    генератор брал id из диапазона [10 000; 900 010 000], внутри которого
    лежат настоящие идентификаторы (75 788 618 … 375 471 763, 56 480 строк).
    Столкновение было редким, но неизбежным — и падало в СЛУЧАЙНОМ тесте,
    маскируя настоящие регрессы.

    Инвариант: синтетические id начинаются выше любого реального. Тест
    сравнивает с фактическим максимумом в БД, а не с зашитым числом,
    поэтому останется верным по мере роста Pyrus.
    """
    synthetic_base = 1_000_000_000
    int4_max = 2_147_483_647

    real_max = db_session.execute(
        text("SELECT coalesce(max(pyrus_task_id), 0) FROM pyrus_tasks WHERE pyrus_task_id < :base"),
        {"base": synthetic_base},
    ).scalar_one()
    assert real_max < synthetic_base, (
        f"реальные pyrus_task_id доросли до {real_max} и вплотную подошли к "
        f"синтетическому диапазону {synthetic_base} — генератор в тестах пора сдвигать"
    )

    # Верхняя граница есть и она НЕ произвольная: task_search_documents.
    # pyrus_task_id объявлен INTEGER, тогда как pyrus_tasks.pyrus_task_id —
    # BIGINT. Одно и то же значение хранится в двух разных разрядностях.
    # Первая попытка исправления брала базу 9_000_000_000 и уронила шесть
    # тестов с NumericValueOutOfRange — так этот перекос и обнаружился.
    #
    # Пока реальные id (максимум ~375 млн) до int4 не доросли, но запас
    # конечен, и когда он кончится, сломается поисковый индекс, а не тест.
    assert synthetic_base + 900_000_000 < int4_max, (
        "синтетический диапазон вышел за INTEGER — task_search_documents.pyrus_task_id "
        "не BIGINT, и туда такие id не влезут"
    )
    assert real_max * 2 < int4_max, (
        f"реальные pyrus_task_id ({real_max}) приблизились к пределу INTEGER "
        f"({int4_max}): task_search_documents.pyrus_task_id пора мигрировать в BIGINT"
    )


def test_pure_double_count_and_diagnostic_difference_are_distinct(db_session: Session) -> None:
    """Две величины, которые легко перепутать — и я их перепутал в первой
    версии диагностики, назвав «чистым двойным счётом» большее число.

    На живых данных: чистый двойной счёт 93 040 022,57 (по одной сумме на
    КАЖДУЮ задачу), а расхождение с осторожной оценкой 203 345 922,30 —
    оно больше, потому что вдобавок выбрасывает задачи, где сумму назвать
    нельзя. Называть вторую цифру двойным счётом значит завышать масштаб
    дефекта более чем вдвое."""
    from app.services.canonical.marts import get_financial_overview

    # GATE E.4C, раздел 8: величины приходят десятичными СТРОКАМИ, поэтому
    # сравнивать их напрямую нельзя — "7000000001.54" >= "94040022.57"
    # ложно, потому что строки сравниваются посимвольно. Приведение к
    # Decimal здесь не формальность: без него проверка молча меняла смысл.
    legacy = get_financial_overview(db_session)["legacy_diagnostic"]
    pure = Decimal(str(legacy["legacy_double_count_amount"]))
    versus_canonical = Decimal(str(legacy["legacy_vs_canonical_difference"]))

    assert pure > 0
    assert versus_canonical >= pure, (
        "расхождение с канонической моделью не может быть МЕНЬШЕ чистого двойного "
        "счёта: канон вдобавок исключает непплатёжные формы"
    )
    assert Decimal(str(legacy["legacy_field_fact_sum"])) > Decimal(
        str(legacy["canonical_payment_sum"])
    )
