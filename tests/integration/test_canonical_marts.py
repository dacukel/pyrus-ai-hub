"""Этап G5B, раздел 31: data marts / executive overview / compare_periods /
attention_required — на синтетических canonical-фактах (без реальной БД
объёма), проверяет структуру и корректность агрегации, не конкретные числа."""

import datetime
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.enums import SourceGovernanceStatus, SourceType
from app.db.models.canonical import (
    BusinessDomain,
    Counterparty,
    DataQualityFact,
    FinancialFact,
    TaskFact,
)
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask
from app.services.canonical.attention_required import get_attention_required
from app.services.canonical.compare_periods import compare_periods
from app.services.canonical.executive import get_executive_overview
from app.services.canonical.marts import get_domain_overview, get_payment_calendar
from app.services.canonical.payment_facts import rebuild_payment_facts


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _make_source(db: Session, domain: str) -> PyrusSource:
    source = PyrusSource(
        pyrus_source_id=str(uuid.uuid4().int % 90_000 + 1000), name=f"Источник {domain}",
        source_type=SourceType.FORM, business_domain=domain, enabled=True,
        # GATE D.3, раздел 8.6: get_attention_required по умолчанию
        # ограничен каноническими текущими источниками — обычный
        # операционный источник фикстуры должен быть именно таким.
        default_metrics_included=True, owner_access_enabled=True, raw_sync_enabled=True,
        # release candidate 2, раздел 6: владельческий отчёт внимания по умолчанию берёт
        # только подтверждённые источники. Статус по умолчанию —
        # DISCOVERED, и такой источник владельцу не показывается: смысл
        # фильтра в том, чтобы неразобранные формы не попадали в
        # операционный топ. Фикстура изображает обычный рабочий источник,
        # поэтому статус проставлен явно.
        governance_status=SourceGovernanceStatus.APPROVED_ACTIVE,
    )
    db.add(source)
    db.flush()
    return source


def _make_task_fact(
    db: Session, source: PyrusSource, domain_id: int, *, is_open: bool, is_overdue: bool,
    create_date: datetime.datetime, close_date: datetime.datetime | None = None,
) -> TaskFact:
    task_id = uuid.uuid4().int % 900_000_000 + 1_000_000_000
    task = PyrusTask(
        pyrus_task_id=task_id, form_id=1, create_date=create_date, last_modified_date=create_date,
        current_step=1, first_seen_at=create_date, last_seen_at=create_date, is_archived=not is_open,
        normalized_payload={"id": task_id, "fields": [], "comments": []},
    )
    db.add(task)
    db.flush()
    tf = TaskFact(
        task_id=task.id, source_id=source.id, business_domain_id=domain_id,
        create_date=create_date, close_date=close_date, is_open=is_open, is_overdue=is_overdue,
        business_status="overdue" if is_overdue else ("open" if is_open else "closed"),
        data_quality_score=50, completeness=0.5, freshness_status="fresh",
        computed_at=_now(),
    )
    db.add(tf)
    db.flush()
    return tf


def test_domain_overview_counts_open_closed_overdue(db_session: Session) -> None:
    domain = BusinessDomain(name=f"Тест-домен-{uuid.uuid4().hex[:6]}", source_count=1)
    db_session.add(domain)
    db_session.flush()
    source = _make_source(db_session, domain.name)
    now = _now()

    _make_task_fact(db_session, source, domain.id, is_open=True, is_overdue=False, create_date=now)
    _make_task_fact(db_session, source, domain.id, is_open=True, is_overdue=True, create_date=now)
    _make_task_fact(db_session, source, domain.id, is_open=False, is_overdue=False, create_date=now, close_date=now)

    result = get_domain_overview(db_session, [domain.name])
    assert result["task_count"] == 3
    assert result["open_count"] == 2
    assert result["closed_count"] == 1
    assert result["overdue_count"] == 1
    assert result["backlog"] == 2


def test_executive_overview_reports_real_source_count_not_whole_company(db_session: Session) -> None:
    result = get_executive_overview(db_session)
    assert "не по всей компании" in result["coverage_note"]
    assert isinstance(result["enabled_sources"], int)
    assert "limitations" in result and len(result["limitations"]) > 0


def test_compare_periods_flags_unequal_length_warning(db_session: Session) -> None:
    now = _now()
    result = compare_periods(
        db_session,
        period_a_start=now - datetime.timedelta(days=10), period_a_end=now,
        period_b_start=now - datetime.timedelta(days=40), period_b_end=now - datetime.timedelta(days=10),
    )
    # 10-дневный период A против 30-дневного периода B — разной длины
    assert result["period_a"]["days"] != result["period_b"]["days"]
    assert any("разной длины" in w for w in result["warnings"])


def test_compare_periods_computes_per_day_averages(db_session: Session) -> None:
    domain = BusinessDomain(name=f"Тест-домен-{uuid.uuid4().hex[:6]}", source_count=1)
    db_session.add(domain)
    db_session.flush()
    source = _make_source(db_session, domain.name)
    now = _now()
    for _ in range(4):
        _make_task_fact(db_session, source, domain.id, is_open=True, is_overdue=False, create_date=now)

    result = compare_periods(
        db_session,
        period_a_start=now - datetime.timedelta(days=2), period_a_end=now + datetime.timedelta(seconds=1),
        period_b_start=now - datetime.timedelta(days=4), period_b_end=now - datetime.timedelta(days=2),
    )
    # Реальная БД (боевые данные, живой sync в фоне) может содержать и другие
    # задачи, созданные в это же окно — проверяем, что наши 4 синтетические
    # учтены (>= 4), и что created_per_day самосогласовано с created/days,
    # а не завязываемся на точное абсолютное число.
    assert result["period_a"]["created"] >= 4
    assert result["period_a"]["created_per_day"] == result["period_a"]["created"] / result["period_a"]["days"]


def test_attention_required_flags_overdue_task(db_session: Session) -> None:
    domain = BusinessDomain(name=f"Тест-домен-{uuid.uuid4().hex[:6]}", source_count=1)
    db_session.add(domain)
    db_session.flush()
    source = _make_source(db_session, domain.name)
    now = _now()
    overdue_fact = _make_task_fact(db_session, source, domain.id, is_open=True, is_overdue=True, create_date=now)
    # ORDER BY due_date ASC — самая старая дата гарантированно попадёт в
    # limit_per_reason=1, независимо от объёма реальных данных в БД.
    overdue_fact.due_date = datetime.datetime(2000, 1, 1, tzinfo=datetime.UTC)
    db_session.flush()

    result = get_attention_required(db_session, limit_per_reason=1)
    # GATE D.3, раздел 8.5: item["task_id"] — теперь настоящий Pyrus
    # task_id; внутренний ключ доступен как internal_task_id.
    overdue_task_ids = {item["internal_task_id"] for item in result["items"] if item["reason_code"] == "overdue"}
    assert overdue_fact.task_id in overdue_task_ids


def test_attention_required_flags_financial_conflict(db_session: Session) -> None:
    domain = BusinessDomain(name=f"Тест-домен-{uuid.uuid4().hex[:6]}", source_count=1)
    db_session.add(domain)
    db_session.flush()
    source = _make_source(db_session, domain.name)
    now = _now()
    task_fact = _make_task_fact(db_session, source, domain.id, is_open=True, is_overdue=False, create_date=now)

    cp = Counterparty(
        inn="7000000001", kpp="7000000001", raw_name="Конфликт ООО", canonical_name="конфликт ооо",
        match_status="conflict", occurrences=2,
    )
    db_session.add(cp)
    db_session.flush()
    ff = FinancialFact(
        # ORDER BY amount_numeric DESC — заведомо крупная сумма гарантированно
        # попадёт в limit_per_reason=1, независимо от объёма реальных данных.
        task_id=task_fact.task_id, counterparty_id=cp.id, amount_numeric=10**14, source_type="pyrus_field",
        validation_status="valid", computed_at=now,
        # source_id обязателен для реалистичности: extraction.py всегда его
        # проставляет, а любой source-scope (в т.ч. канонический фильтр
        # GATE D.3) отбрасывает строки с NULL source_id — факт без
        # известного источника невозможно авторизовать.
        source_id=source.id,
    )
    db_session.add(ff)
    db_session.flush()
    # GATE E.1, раздел 16: attention считает финансовые сигналы по
    # payment_facts — по сырым фактам задача с двумя денежными полями
    # давала два одинаковых сигнала об одном конфликте.
    rebuild_payment_facts(db_session, task_pks=[task_fact.task_id])

    result = get_attention_required(db_session, limit_per_reason=1)
    conflict_task_ids = {
        item["internal_task_id"] for item in result["items"] if item["reason_code"] == "financial_conflict"
    }
    assert task_fact.task_id in conflict_task_ids


def test_data_quality_fact_conflicts_field_populated(db_session: Session) -> None:
    """Раздел 12: DataQualityFact.conflicts отражает counterparty.match_status
    == 'conflict' (не просто has_counterparty)."""
    from app.services.canonical.data_quality import compute_data_quality

    domain = BusinessDomain(name=f"Тест-домен-{uuid.uuid4().hex[:6]}", source_count=1)
    db_session.add(domain)
    db_session.flush()
    source = _make_source(db_session, domain.name)
    now = _now()
    task_fact = _make_task_fact(db_session, source, domain.id, is_open=True, is_overdue=False, create_date=now)
    cp = Counterparty(
        inn="7000000001", kpp="7000000001", raw_name="X", canonical_name="x",
        match_status="conflict", occurrences=2,
    )
    db_session.add(cp)
    db_session.flush()
    db_session.add(
        FinancialFact(
            task_id=task_fact.task_id, counterparty_id=cp.id, amount_numeric=500, source_type="pyrus_field",
            validation_status="valid", computed_at=now,
        )
    )
    db_session.flush()

    dq = compute_data_quality(db_session, task_fact)
    assert "counterparty" in dq.conflicts

    stored = db_session.execute(select(DataQualityFact).where(DataQualityFact.task_id == task_fact.task_id)).scalar_one()
    assert "counterparty" in stored.conflicts


def test_payment_calendar_marks_open_task_with_due_date_as_probable(db_session: Session) -> None:
    """GATE E, раздел 14: due_date + задача открыта -> probable, НЕ confirmed
    (раздел 13: "не считать active=unpaid" — probable явно маркирует
    предположение, не факт неоплаты)."""
    now = _now()
    domain = BusinessDomain(name=f"Тест-домен-{uuid.uuid4().hex[:6]}", source_count=1)
    db_session.add(domain)
    db_session.flush()
    source = _make_source(db_session, "Финансы")
    task_fact = _make_task_fact(db_session, source, domain.id, is_open=True, is_overdue=False, create_date=now)
    db_session.add(
        FinancialFact(
            task_id=task_fact.task_id, source_id=source.id, amount_numeric=1000, source_type="pyrus_field",
            validation_status="valid", computed_at=now,
            payment_due_date=now + datetime.timedelta(days=5),
        )
    )
    db_session.flush()

    # db_session — реальная БД под SAVEPOINT (conftest.py): limit должен
    # покрывать весь реальный объём financial_facts (~30к), иначе строка
    # теста может не попасть в top-N при ORDER BY due_date среди реальных
    # production-строк — тот же урок, что monkeypatch sources_for_tier.
    # GATE E.1: календарь читает payment_facts, а не financial_facts.
    # Фикстура строит канонический слой ТЕМ ЖЕ кодом, что production —
    # иначе тест проверял бы путь, которого в проде больше нет.
    rebuild_payment_facts(db_session, task_pks=[task_fact.task_id])
    pyrus_task_id = db_session.get(PyrusTask, task_fact.task_id).pyrus_task_id
    result = get_payment_calendar(db_session, limit=50_000)
    items = [i for i in result["items"] if i["task_id"] == pyrus_task_id]
    assert len(items) == 1
    assert items[0]["payment_status"] == "probable"


def test_payment_calendar_marks_no_due_date_as_unknown(db_session: Session) -> None:
    now = _now()
    domain = BusinessDomain(name=f"Тест-домен-{uuid.uuid4().hex[:6]}", source_count=1)
    db_session.add(domain)
    db_session.flush()
    source = _make_source(db_session, "Финансы")
    task_fact = _make_task_fact(db_session, source, domain.id, is_open=True, is_overdue=False, create_date=now)
    db_session.add(
        FinancialFact(
            task_id=task_fact.task_id, source_id=source.id, amount_numeric=1000, source_type="pyrus_field",
            validation_status="valid", computed_at=now,
        )
    )
    db_session.flush()

    # db_session — реальная БД под SAVEPOINT (conftest.py): limit должен
    # покрывать весь реальный объём financial_facts (~30к), иначе строка
    # теста может не попасть в top-N при ORDER BY due_date среди реальных
    # production-строк — тот же урок, что monkeypatch sources_for_tier.
    # GATE E.1: календарь читает payment_facts, а не financial_facts.
    # Фикстура строит канонический слой ТЕМ ЖЕ кодом, что production —
    # иначе тест проверял бы путь, которого в проде больше нет.
    rebuild_payment_facts(db_session, task_pks=[task_fact.task_id])
    pyrus_task_id = db_session.get(PyrusTask, task_fact.task_id).pyrus_task_id
    result = get_payment_calendar(db_session, limit=50_000)
    items = [i for i in result["items"] if i["task_id"] == pyrus_task_id]
    assert len(items) == 1
    assert items[0]["payment_status"] == "unknown"


def test_payment_calendar_marks_payment_date_as_confirmed(db_session: Session) -> None:
    """GATE D.3, раздел 6: подтверждение опирается на реальные признаки
    проведения платежа. Раньше комментарий гласил «честный пробел, ни один
    источник не заполняет payment_date» — после маппинга блока «Данные
    оплаты» это уже не так (15 318 фактов с датой платежа, 15 330 с номером
    ПП), поэтому тест проверяет полноценный путь: валюта известна ->
    confirmed (иначе confirmed_with_warnings, см. отдельный тест ниже)."""
    now = _now()
    domain = BusinessDomain(name=f"Тест-домен-{uuid.uuid4().hex[:6]}", source_count=1)
    db_session.add(domain)
    db_session.flush()
    source = _make_source(db_session, "Финансы")
    task_fact = _make_task_fact(db_session, source, domain.id, is_open=False, is_overdue=False, create_date=now, close_date=now)
    db_session.add(
        FinancialFact(
            task_id=task_fact.task_id, source_id=source.id, amount_numeric=1000, source_type="pyrus_field",
            validation_status="valid", computed_at=now,
            payment_due_date=now - datetime.timedelta(days=1), payment_date=now,
            currency="RUB",
        )
    )
    db_session.flush()

    # db_session — реальная БД под SAVEPOINT (conftest.py): limit должен
    # покрывать весь реальный объём financial_facts (~30к), иначе строка
    # теста может не попасть в top-N при ORDER BY due_date среди реальных
    # production-строк — тот же урок, что monkeypatch sources_for_tier.
    # GATE E.1: календарь читает payment_facts, а не financial_facts.
    # Фикстура строит канонический слой ТЕМ ЖЕ кодом, что production —
    # иначе тест проверял бы путь, которого в проде больше нет.
    rebuild_payment_facts(db_session, task_pks=[task_fact.task_id])
    pyrus_task_id = db_session.get(PyrusTask, task_fact.task_id).pyrus_task_id
    result = get_payment_calendar(db_session, limit=50_000)
    items = [i for i in result["items"] if i["task_id"] == pyrus_task_id]
    assert len(items) == 1
    assert items[0]["payment_status"] == "confirmed"


def test_payment_calendar_excludes_invalid_facts(db_session: Session) -> None:
    now = _now()
    domain = BusinessDomain(name=f"Тест-домен-{uuid.uuid4().hex[:6]}", source_count=1)
    db_session.add(domain)
    db_session.flush()
    source = _make_source(db_session, "Финансы")
    task_fact = _make_task_fact(db_session, source, domain.id, is_open=True, is_overdue=False, create_date=now)
    db_session.add(
        FinancialFact(
            task_id=task_fact.task_id, source_id=source.id, amount_numeric=None, source_type="pyrus_field",
            validation_status="invalid_amount", computed_at=now,
        )
    )
    db_session.flush()

    # db_session — реальная БД под SAVEPOINT (conftest.py): limit должен
    # покрывать весь реальный объём financial_facts (~30к), иначе строка
    # теста может не попасть в top-N при ORDER BY due_date среди реальных
    # production-строк — тот же урок, что monkeypatch sources_for_tier.
    # GATE E.1: календарь читает payment_facts, а не financial_facts.
    # Фикстура строит канонический слой ТЕМ ЖЕ кодом, что production —
    # иначе тест проверял бы путь, которого в проде больше нет.
    rebuild_payment_facts(db_session, task_pks=[task_fact.task_id])
    pyrus_task_id = db_session.get(PyrusTask, task_fact.task_id).pyrus_task_id
    result = get_payment_calendar(db_session, limit=50_000)
    items = [i for i in result["items"] if i["task_id"] == pyrus_task_id]
    assert items == []


def test_payment_order_number_alone_confirms_payment(db_session: Session) -> None:
    """GATE D.3, бизнес-правило 14: номер платёжного поручения — сам по себе
    надёжный признак, потому что появляется только после того, как казначей
    сформировал платёж. Дата платежа при этом может отсутствовать."""
    now = _now()
    domain = BusinessDomain(name=f"Тест-домен-{uuid.uuid4().hex[:6]}", source_count=1)
    db_session.add(domain)
    db_session.flush()
    source = _make_source(db_session, "Финансы")
    task_fact = _make_task_fact(
        db_session, source, domain.id, is_open=True, is_overdue=False, create_date=now
    )
    db_session.add(
        FinancialFact(
            task_id=task_fact.task_id, source_id=source.id, amount_numeric=5000,
            source_type="pyrus_field", validation_status="valid", computed_at=now,
            currency="RUB", payment_order_number="ПП-4242",
        )
    )
    db_session.flush()

    # GATE E.1: календарь читает payment_facts, а не financial_facts.
    # Фикстура строит канонический слой ТЕМ ЖЕ кодом, что production —
    # иначе тест проверял бы путь, которого в проде больше нет.
    rebuild_payment_facts(db_session, task_pks=[task_fact.task_id])
    pyrus_task_id = db_session.get(PyrusTask, task_fact.task_id).pyrus_task_id
    result = get_payment_calendar(db_session, limit=50_000)
    item = next(i for i in result["items"] if i["task_id"] == pyrus_task_id)
    # Задача ОТКРЫТА, но платёж подтверждён — правило 10 («open != не
    # оплачено») соблюдено: статус задачи не понижает подтверждение.
    assert item["payment_status"] == "confirmed"
    assert item["payment_order_number"] == "ПП-4242"


def test_confirmed_payment_without_currency_is_flagged_with_warnings(db_session: Session) -> None:
    """Раздел 6: платёж подтверждён, но валюта неизвестна — сумму нельзя
    складывать с другими, поэтому это отдельный уровень, а не молчаливый
    confirmed."""
    now = _now()
    domain = BusinessDomain(name=f"Тест-домен-{uuid.uuid4().hex[:6]}", source_count=1)
    db_session.add(domain)
    db_session.flush()
    source = _make_source(db_session, "Финансы")
    task_fact = _make_task_fact(
        db_session, source, domain.id, is_open=False, is_overdue=False,
        create_date=now, close_date=now,
    )
    db_session.add(
        FinancialFact(
            task_id=task_fact.task_id, source_id=source.id, amount_numeric=7000,
            source_type="pyrus_field", validation_status="valid", computed_at=now,
            payment_order_number="ПП-7777",
        )
    )
    db_session.flush()

    # GATE E.1: календарь читает payment_facts, а не financial_facts.
    # Фикстура строит канонический слой ТЕМ ЖЕ кодом, что production —
    # иначе тест проверял бы путь, которого в проде больше нет.
    rebuild_payment_facts(db_session, task_pks=[task_fact.task_id])
    pyrus_task_id = db_session.get(PyrusTask, task_fact.task_id).pyrus_task_id
    result = get_payment_calendar(db_session, limit=50_000)
    item = next(i for i in result["items"] if i["task_id"] == pyrus_task_id)
    assert item["payment_status"] == "confirmed_with_warnings"


def test_closed_task_without_payment_evidence_is_not_confirmed(db_session: Session) -> None:
    """Бизнес-правило 11: closed/archived НЕ означает paid. Закрытая задача
    без номера ПП и без даты платежа не должна выглядеть оплаченной."""
    now = _now()
    domain = BusinessDomain(name=f"Тест-домен-{uuid.uuid4().hex[:6]}", source_count=1)
    db_session.add(domain)
    db_session.flush()
    source = _make_source(db_session, "Финансы")
    task_fact = _make_task_fact(
        db_session, source, domain.id, is_open=False, is_overdue=False,
        create_date=now, close_date=now,
    )
    db_session.add(
        FinancialFact(
            task_id=task_fact.task_id, source_id=source.id, amount_numeric=9000,
            source_type="pyrus_field", validation_status="valid", computed_at=now,
            currency="RUB", payment_due_date=now - datetime.timedelta(days=3),
        )
    )
    db_session.flush()

    # GATE E.1: календарь читает payment_facts, а не financial_facts.
    # Фикстура строит канонический слой ТЕМ ЖЕ кодом, что production —
    # иначе тест проверял бы путь, которого в проде больше нет.
    rebuild_payment_facts(db_session, task_pks=[task_fact.task_id])
    pyrus_task_id = db_session.get(PyrusTask, task_fact.task_id).pyrus_task_id
    result = get_payment_calendar(db_session, limit=50_000)
    item = next(i for i in result["items"] if i["task_id"] == pyrus_task_id)
    assert item["payment_status"] == "probable"


def test_outstanding_payments_excludes_confirmed_and_keeps_unpaid(db_session: Session) -> None:
    """Раздел 18: «неоплачено» определяется отсутствием признака платежа, а
    НЕ открытостью задачи (правило 10). Подтверждённый платёж не должен
    попадать в задолженность даже по открытой задаче."""
    from app.services.canonical.marts import get_outstanding_payments

    now = _now()
    domain = BusinessDomain(name=f"Тест-домен-{uuid.uuid4().hex[:6]}", source_count=1)
    db_session.add(domain)
    db_session.flush()
    source = _make_source(db_session, "Финансы")

    paid_fact = _make_task_fact(
        db_session, source, domain.id, is_open=True, is_overdue=False, create_date=now
    )
    unpaid_fact = _make_task_fact(
        db_session, source, domain.id, is_open=True, is_overdue=True, create_date=now
    )
    db_session.add(
        FinancialFact(
            task_id=paid_fact.task_id, source_id=source.id, amount_numeric=1111,
            source_type="pyrus_field", validation_status="valid", computed_at=now,
            currency="RUB", payment_order_number="ПП-0001",
        )
    )
    db_session.add(
        FinancialFact(
            task_id=unpaid_fact.task_id, source_id=source.id, amount_numeric=2222,
            source_type="pyrus_field", validation_status="valid", computed_at=now,
            currency="RUB", payment_due_date=now - datetime.timedelta(days=2),
        )
    )
    db_session.flush()

    # GATE E.1, раздел 15: задолженность считается по payment_facts —
    # одна строка на задачу, НДС не становится отдельным долгом.
    rebuild_payment_facts(db_session, task_pks=[paid_fact.task_id, unpaid_fact.task_id])

    paid_id = db_session.get(PyrusTask, paid_fact.task_id).pyrus_task_id
    unpaid_id = db_session.get(PyrusTask, unpaid_fact.task_id).pyrus_task_id
    result = get_outstanding_payments(db_session, limit=50_000)
    ids = {i["task_id"] for i in result["items"]}
    assert unpaid_id in ids
    assert paid_id not in ids
