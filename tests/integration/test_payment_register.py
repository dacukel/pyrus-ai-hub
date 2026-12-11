"""GATE E.1: платёжный регистр.

Тесты написаны от дефектов, найденных статическим аудитом прежней
XLSM-выгрузки (docs/XLSM_PAYMENT_EXPORT_AUDIT.md). Каждый из них — класс
ошибки, который уже реально стоил данных, а не гипотеза:

- §5 книги: фильтр назывался «на дату», а применялся к дате СОЗДАНИЯ
  задачи; по дате платежа отрабатывал только автофильтр Excel. Отсюда
  требование: ось даты выбирается явно, называется в ответе и реально
  меняет выборку.
- §8 книги: колонки «Банк» и «Подписант» существовали заголовками и не
  заполнялись ни разу (0 из 1096). Отсюда: недоступные понятия
  объявляются явно, а не возвращаются пустыми колонками.
- §10 книги: одна колонка «В бюджете?..» несла два несовместимых словаря
  из двух форм. Отсюда: регистр не склеивает разные сущности в одно поле.
- payment_status.py: единственное определение подтверждённости на весь
  Hub. Отсюда: регистр обязан совпадать с календарём, а не заводить своё
  условие — расхождение витрин уже случалось.
"""

import datetime
import uuid
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from app.db.enums import SourceType
from app.db.models.canonical import FinancialFact, TaskFact
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask
from app.services.canonical import payment_status
from app.services.canonical.marts import (
    PAYMENT_DATE_FIELDS,
    UNAVAILABLE_REGISTER_CONCEPTS,
    get_payment_calendar,
    get_payment_register,
)
from app.services.canonical.payment_facts import rebuild_payment_facts

# db_session — РЕАЛЬНАЯ БД под SAVEPOINT (conftest.py), поэтому выборки
# видят production-строки. Лимит должен покрывать весь объём, иначе строка
# фикстуры может не попасть в top-N — тот же урок, что в test_canonical_marts.
_ALL = 200_000


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _make_source(db: Session) -> PyrusSource:
    source = PyrusSource(
        pyrus_source_id=str(uuid.uuid4().int % 90_000 + 1000),
        name=f"Источник регистра {uuid.uuid4().hex[:6]}",
        source_type=SourceType.FORM, business_domain="Финансы", enabled=True,
        default_metrics_included=True, owner_access_enabled=True, raw_sync_enabled=True,
    )
    db.add(source)
    db.flush()
    return source


def _make_payment(
    db: Session,
    source: PyrusSource,
    *,
    created: datetime.datetime,
    payment_date: datetime.datetime | None = None,
    payment_order_number: str | None = None,
    due_date: datetime.datetime | None = None,
    amount: int | None = 1000,
    currency: str | None = "RUB",
) -> int:
    """Возвращает pyrus_task_id созданной задачи."""
    task_id = uuid.uuid4().int % 900_000_000 + 1_000_000_000
    task = PyrusTask(
        pyrus_task_id=task_id, form_id=1, create_date=created, last_modified_date=created,
        current_step=1, first_seen_at=created, last_seen_at=created, is_archived=False,
        normalized_payload={"id": task_id, "fields": [], "comments": []},
    )
    db.add(task)
    db.flush()
    db.add(
        TaskFact(
            task_id=task.id, source_id=source.id, create_date=created,
            is_open=True, is_overdue=False, computed_at=created,
        )
    )
    db.add(
        FinancialFact(
            task_id=task.id, source_id=source.id, amount_numeric=amount,
            currency=currency, source_type="pyrus_field", validation_status="valid",
            computed_at=created, payment_date=payment_date,
            payment_order_number=payment_order_number, payment_due_date=due_date,
        )
    )
    db.flush()
    # GATE E.1: витрины читают payment_facts, а не financial_facts, поэтому
    # фикстура обязана построить канонический слой ТЕМ ЖЕ кодом, что и
    # production. Раньше тест создавал только сырые факты и проверял
    # витрину — теперь это проверяло бы несуществующий путь.
    rebuild_payment_facts(db, task_pks=[task.id])
    return task_id


def _find(result: dict, task_id: int) -> dict | None:
    for item in result["items"]:
        if item["task_id"] == task_id:
            return item
    return None


# --------------------------------------------------------------------------
# Ось даты — прямой регресс на дефект §5 XLSM-выгрузки
# --------------------------------------------------------------------------

def test_date_field_is_reported_back(db_session: Session) -> None:
    """Ответ обязан называть ось. Книга этого не делала, и «на дату»
    означало «создано после»."""
    for field in PAYMENT_DATE_FIELDS:
        result = get_payment_register(db_session, date_field=field, limit=1)
        assert result["date_field"] == field


def test_unknown_date_field_is_rejected_loudly(db_session: Session) -> None:
    """Молча подставить умолчание нельзя: вызывающий будет уверен, что
    выборка сделана по запрошенной оси."""
    # GATE E.2: ось валидируется в общем слое, поэтому сообщение говорит
    # «date_axis». Проверяем ФАКТ отказа и наличие подсказки, а не точную
    # формулировку — иначе тест ломается от переименования, а не от дефекта.
    with pytest.raises(ValueError) as exc:
        get_payment_register(db_session, date_field="дата_платежки")
    assert "date_axis" in str(exc.value) or "date_field" in str(exc.value)


def test_payment_date_axis_is_not_the_creation_date_axis(db_session: Session) -> None:
    """ГЛАВНЫЙ тест этого файла.

    Задача создана в январе, оплачена в июле. Окно «июль» по дате платежа
    обязано её содержать; окно «июль» по дате создания — нет. Ровно на этом
    различии прежняя выгрузка вводила казначейство в заблуждение: файл
    назывался «на дату», а реестр запрашивался по created_after."""
    source = _make_source(db_session)
    created = datetime.datetime(2026, 1, 15, tzinfo=datetime.UTC)
    paid = datetime.datetime(2026, 7, 20, tzinfo=datetime.UTC)
    task_id = _make_payment(
        db_session, source, created=created, payment_date=paid, payment_order_number="1234"
    )

    by_payment = get_payment_register(
        db_session, date_field="payment_date",
        date_from="2026-07-01", date_to="2026-07-31", limit=_ALL,
    )
    by_created = get_payment_register(
        db_session, date_field="task_created",
        date_from="2026-07-01", date_to="2026-07-31", limit=_ALL,
    )

    assert _find(by_payment, task_id) is not None, (
        "платёж, проведённый в июле, не попал в июльский регистр по дате платежа"
    )
    assert _find(by_created, task_id) is None, (
        "задача, созданная в январе, попала в июльское окно по дате создания — "
        "оси даты перепутаны"
    )


def test_creation_axis_finds_what_payment_axis_misses(db_session: Session) -> None:
    """Обратная сторона того же различия: заявка создана в июле, но ещё не
    оплачена. По оси создания видна, по оси платежа — нет, и это верно."""
    source = _make_source(db_session)
    created = datetime.datetime(2026, 7, 10, tzinfo=datetime.UTC)
    task_id = _make_payment(db_session, source, created=created, payment_date=None)

    by_payment = get_payment_register(
        db_session, date_field="payment_date",
        date_from="2026-07-01", date_to="2026-07-31", limit=_ALL,
    )
    by_created = get_payment_register(
        db_session, date_field="task_created",
        date_from="2026-07-01", date_to="2026-07-31", limit=_ALL,
    )

    assert _find(by_payment, task_id) is None
    assert _find(by_created, task_id) is not None


# --------------------------------------------------------------------------
# Правило 14 и единство определения с календарём
# --------------------------------------------------------------------------

def test_confirmed_requires_rule_14_evidence(db_session: Session) -> None:
    """Правила 10-12: ни открытость, ни закрытость, ни согласование не
    делают платёж подтверждённым. Подтверждает только номер ПП или дата ПП."""
    source = _make_source(db_session)
    created = _now() - datetime.timedelta(days=30)

    no_evidence = _make_payment(
        db_session, source, created=created,
        payment_date=None, payment_order_number=None,
        due_date=created + datetime.timedelta(days=5),
    )
    with_number = _make_payment(
        db_session, source, created=created,
        payment_date=None, payment_order_number="777",
    )

    result = get_payment_register(db_session, date_field="task_created", limit=_ALL)
    assert _find(result, no_evidence)["payment_status"] != payment_status.CONFIRMED
    assert _find(result, with_number)["payment_status"] == payment_status.CONFIRMED


def test_confirmed_only_filters_by_the_shared_definition(db_session: Session) -> None:
    source = _make_source(db_session)
    created = _now() - datetime.timedelta(days=30)
    unpaid = _make_payment(db_session, source, created=created, payment_order_number=None)
    paid = _make_payment(db_session, source, created=created, payment_order_number="555")

    result = get_payment_register(
        db_session, date_field="task_created", confirmed_only=True, limit=_ALL
    )
    assert _find(result, paid) is not None
    assert _find(result, unpaid) is None

    confirming = {payment_status.CONFIRMED, payment_status.CONFIRMED_WITH_WARNINGS}
    assert set(result["by_payment_status"]) <= confirming, (
        f"confirmed_only пропустил неподтверждённые статусы: {result['by_payment_status']}"
    )


def test_register_and_calendar_agree_on_status(db_session: Session) -> None:
    """Расхождение витрин уже случалось (см. payment_status.py). Регистр не
    имеет права заводить своё условие подтверждённости."""
    source = _make_source(db_session)
    created = _now() - datetime.timedelta(days=10)
    due = _now() + datetime.timedelta(days=5)
    task_id = _make_payment(
        db_session, source, created=created, due_date=due, payment_order_number="999"
    )

    register = _find(get_payment_register(db_session, date_field="task_created", limit=_ALL), task_id)
    calendar = _find(get_payment_calendar(db_session, limit=_ALL), task_id)

    assert register is not None and calendar is not None
    assert register["payment_status"] == calendar["payment_status"]


# --------------------------------------------------------------------------
# Отсутствующие понятия и смешение сущностей
# --------------------------------------------------------------------------

def test_unavailable_concepts_are_declared_not_returned_empty(db_session: Session) -> None:
    """§8 XLSM: «Банк» и «Подписант» были заголовками без данных — 0 из 1096.
    Пустая колонка неотличима от «данные не доехали», поэтому таких колонок
    в регистре нет вовсе, а их отсутствие объяснено явно."""
    result = get_payment_register(db_session, limit=5)

    assert set(UNAVAILABLE_REGISTER_CONCEPTS) == {"bank", "signatory"}
    assert result["unavailable_concepts"] == UNAVAILABLE_REGISTER_CONCEPTS
    for item in result["items"]:
        assert "bank" not in item
        assert "signatory" not in item


def test_step_is_a_number_not_glued_to_a_person(db_session: Session) -> None:
    """§10 XLSM: колонка «Этап» была строкой «4 Бухгалтер по платежам» —
    номер шага и человек в одной ячейке, по ней нельзя ни отфильтровать шаг,
    ни сгруппировать людей."""
    source = _make_source(db_session)
    task_id = _make_payment(db_session, source, created=_now() - datetime.timedelta(days=1))
    item = _find(get_payment_register(db_session, date_field="task_created", limit=_ALL), task_id)

    assert item is not None
    assert item["current_step"] is None or isinstance(item["current_step"], int), (
        f"current_step должен быть числом, получено {item['current_step']!r}"
    )


def test_unknown_currency_is_not_summed_into_a_named_currency(db_session: Session) -> None:
    """Сумма без подтверждённой валюты не складывается с валютной."""
    source = _make_source(db_session)
    created = _now() - datetime.timedelta(days=2)
    _make_payment(db_session, source, created=created, currency=None, amount=500)

    result = get_payment_register(db_session, date_field="task_created", limit=_ALL)
    assert "UNKNOWN_CURRENCY" in result["totals_by_currency"]


# --------------------------------------------------------------------------
# Одна строка — одна задача, не одно денежное поле
#
# Дефект найден на ЖИВЫХ данных уже после первого деплоя регистра: выдача
# шла строкой на financial_fact, а financial_facts — таблица фактов НА ПОЛЕ
# (source_reference = id поля Pyrus). Форма 700005 имеет два денежных поля,
# и окно регистра дало 1151 строку на 1076 задач: 75 лишних строк и
# завышение суммы на 8 257,91. По всей БД 723 задачи с датой платежа имеют
# ДВА НЕНУЛЕВЫХ денежных факта — там завышение было бы кратным.
# --------------------------------------------------------------------------

def _add_second_money_fact(
    db: Session, source: PyrusSource, pyrus_task_id: int, amount: int, *, ref: str
) -> None:
    task = db.query(PyrusTask).filter(PyrusTask.pyrus_task_id == pyrus_task_id).one()
    db.add(
        FinancialFact(
            task_id=task.id, source_id=source.id, amount_numeric=amount,
            currency="RUB", source_type="pyrus_field", source_reference=ref,
            validation_status="valid", computed_at=_now(),
            payment_date=_now() - datetime.timedelta(days=1),
            payment_order_number="42",
        )
    )
    db.flush()
    rebuild_payment_facts(db, task_pks=[task.id])


def test_task_with_two_money_fields_yields_one_row(db_session: Session) -> None:
    source = _make_source(db_session)
    created = _now() - datetime.timedelta(days=3)
    task_id = _make_payment(
        db_session, source, created=created,
        payment_date=_now() - datetime.timedelta(days=1),
        payment_order_number="42", amount=1_199_880,
    )
    _add_second_money_fact(db_session, source, task_id, 0, ref="6")

    result = get_payment_register(db_session, date_field="payment_date", limit=_ALL)
    matching = [i for i in result["items"] if i["task_id"] == task_id]
    assert len(matching) == 1, f"задача продублирована на {len(matching)} строк"
    assert matching[0]["money_field_count"] == 2


def test_zero_second_field_does_not_make_amount_ambiguous(db_session: Session) -> None:
    """Ноль — не конкурирующее значение. Если ненулевое поле одно, сумма
    известна, и прятать её за «неоднозначно» было бы потерей факта."""
    source = _make_source(db_session)
    task_id = _make_payment(
        db_session, source, created=_now() - datetime.timedelta(days=3),
        payment_date=_now() - datetime.timedelta(days=1),
        payment_order_number="42", amount=1_199_880,
    )
    _add_second_money_fact(db_session, source, task_id, 0, ref="6")

    item = _find(get_payment_register(db_session, date_field="payment_date", limit=_ALL), task_id)
    assert item["amount_ambiguous"] is False
    # GATE E.4C, раздел 8: сумма возвращается десятичной строкой с копейками.
    assert item["amount"] == "1199880.00"


def test_two_nonzero_money_fields_are_not_silently_collapsed(db_session: Session) -> None:
    """Два ненулевых денежных поля — неизвестно, какое из них платёж.
    Ни сложить, ни выбрать наибольшее: и то и другое выдало бы догадку за
    факт. Значения обязаны остаться видимыми в amount_components."""
    source = _make_source(db_session)
    task_id = _make_payment(
        db_session, source, created=_now() - datetime.timedelta(days=3),
        payment_date=_now() - datetime.timedelta(days=1),
        payment_order_number="42", amount=1000,
    )
    _add_second_money_fact(db_session, source, task_id, 250, ref="6")

    result = get_payment_register(db_session, date_field="payment_date", limit=_ALL)
    item = _find(result, task_id)

    assert item["amount_ambiguous"] is True
    assert item["amount"] is None, "неоднозначная сумма не должна выдаваться как факт"
    assert item["money_field_count"] == 2

    amounts = {float(c["amount"]) for c in item["amount_components"]}
    assert amounts == {1000.0, 250.0}, f"варианты потеряны: {item['amount_components']}"

    assert result["amount_ambiguous_count"] >= 1
    assert result["totals_exclude_ambiguous"] is True


def test_ambiguous_amounts_are_excluded_from_totals(db_session: Session) -> None:
    """Именно здесь возникало завышение: обе строки попадали в сумму."""
    source = _make_source(db_session)
    task_id = _make_payment(
        db_session, source, created=_now() - datetime.timedelta(days=3),
        payment_date=_now() - datetime.timedelta(days=1),
        payment_order_number="42", amount=1000,
    )
    # GATE E.4C, раздел 8: итоги приходят десятичными строками, поэтому
    # сравнение стало ТОЧНЫМ. pytest.approx здесь больше не нужен — он
    # был нужен только из-за перевода Decimal в float.
    before = get_payment_register(db_session, date_field="payment_date", limit=_ALL)
    total_before = Decimal(before["totals_by_currency"].get("RUB", "0"))

    _add_second_money_fact(db_session, source, task_id, 250, ref="6")

    after = get_payment_register(db_session, date_field="payment_date", limit=_ALL)
    total_after = Decimal(after["totals_by_currency"].get("RUB", "0"))

    # Задача стала неоднозначной -> её 1000 уходит из суммы целиком.
    # Ни 1250 (сложили), ни 2000 (продублировали) не допускаются.
    assert total_after == total_before - Decimal(1000), (
        f"было {total_before}, стало {total_after}: неоднозначная сумма просочилась в итог"
    )


def test_truncation_is_reported(db_session: Session) -> None:
    """Молчаливое усечение — та же болезнь, что отсутствие пагинации в
    XLSM-макросе: получить неполный набор и не узнать об этом."""
    result = get_payment_register(db_session, limit=1)
    if result["count"] == 1:
        assert result["truncated"] is True


# --------------------------------------------------------------------------
# Двойной счёт в get_financial_overview — тот же дефект, другая витрина
# --------------------------------------------------------------------------

def test_financial_overview_exposes_double_counting(db_session: Session) -> None:
    """Живые данные на 2026-08-26, сумма по фактам = 9 100 514 979,33 при
    41 146 задачах. Две РАЗНЫЕ величины, их нельзя путать:

    - чистый двойной счёт (одна задача посчитана дважды, если брать по
      одной сумме на задачу): 92 740 022,57 — 6924 задачи с несколькими
      денежными полями;
    - расхождение, которое отдаёт диагностика (202 745 922,30): сверх
      двойного счёта она ещё и полностью исключает 3932 задачи, где
      ненулевых денежных полей больше одного и неизвестно, какое из них
      платёж.

    Вторая величина больше первой намеренно: диагностика предпочитает не
    показать сумму, чем показать угаданную.

    Заголовочная цифра by_currency_and_reconciliation намеренно не
    менялась — её уже цитировали, — но масштаб расхождения обязан быть
    виден, иначе он снова уйдёт в тень."""
    from app.services.canonical.marts import get_financial_overview

    source = _make_source(db_session)
    task_id = _make_payment(
        db_session, source, created=_now() - datetime.timedelta(days=3),
        payment_date=_now() - datetime.timedelta(days=1),
        payment_order_number="42", amount=1000,
    )
    _add_second_money_fact(db_session, source, task_id, 250, ref="6")

    # GATE E.2: диагностика переехала в legacy_diagnostic, потому что сама
    # сводка стала канонической. Смысл проверки не изменился.
    diag = get_financial_overview(db_session)["legacy_diagnostic"]

    assert diag["multi_money_task_count"] >= 1
    assert diag["raw_ambiguous_task_count"] >= 1
    assert Decimal(str(diag["legacy_vs_canonical_difference"])) > 0, (
        "расхождение legacy и канонической суммы не обнаружено, хотя фикстура "
        "заведомо содержит задачу с двумя денежными полями"
    )
    assert diag["legacy_field_fact_sum"] > diag["canonical_payment_sum"]
