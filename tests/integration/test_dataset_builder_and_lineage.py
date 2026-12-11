"""Этап G5, раздел 15/16/19/26: dataset builder + lineage на реальной БД
(синтетические canonical-факты — изолировано от объёма боевых данных)."""

import datetime
import uuid

import pytest
from sqlalchemy.orm import Session

from app.db.enums import SourceType
from app.db.models.canonical import Counterparty, FinancialFact, ProvenanceLink, TaskFact
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask, PyrusTaskSource
from app.services.canonical.dataset_builder import (
    DatasetBuilderError,
    DatasetFilter,
    DatasetRequest,
    build_dataset,
)
from app.services.canonical.lineage import LineageError, get_fact_lineage
from app.services.canonical.payment_facts import rebuild_payment_facts


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _make_task(db: Session) -> PyrusTask:
    task_id = uuid.uuid4().int % 900_000_000 + 1_000_000_000
    now = _now()
    task = PyrusTask(
        pyrus_task_id=task_id, form_id=1, create_date=now, last_modified_date=now,
        current_step=1, first_seen_at=now, last_seen_at=now, is_archived=False,
        normalized_payload={"id": task_id, "fields": [], "comments": []},
    )
    db.add(task)
    db.flush()
    return task


def test_build_dataset_rejects_unknown_domain(db_session: Session) -> None:
    with pytest.raises(DatasetBuilderError):
        build_dataset(db_session, DatasetRequest(domain="not_a_real_domain", fields=["task_id"]))


def test_build_dataset_rejects_unknown_field(db_session: Session) -> None:
    with pytest.raises(DatasetBuilderError):
        build_dataset(db_session, DatasetRequest(domain="tasks", fields=["secret_column"]))


def test_build_dataset_rejects_sum_on_non_numeric_field(db_session: Session) -> None:
    with pytest.raises(DatasetBuilderError):
        build_dataset(
            db_session,
            DatasetRequest(domain="financial", fields=[], group_by=["currency"], aggregations=[("sum", "currency")]),
        )


def test_build_dataset_filters_by_task_id(db_session: Session) -> None:
    task = _make_task(db_session)
    db_session.add(TaskFact(task_id=task.id, business_status="open", is_open=True, computed_at=_now()))
    db_session.flush()

    result = build_dataset(
        db_session,
        DatasetRequest(
            domain="tasks", fields=["task_id", "business_status"],
            filters=[DatasetFilter("task_id", "eq", task.id)],
        ),
    )
    assert result["row_count"] == 1
    assert result["rows"][0]["task_id"] == task.id


def test_build_dataset_group_by_and_sum(db_session: Session) -> None:
    cp = Counterparty(
        inn=str(uuid.uuid4().int % 9_000_000_000 + 1_000_000_000), kpp="7000000001",
        raw_name="Тест Сумм", canonical_name="тест сумм", match_status="exact", occurrences=2,
    )
    db_session.add(cp)
    db_session.flush()
    task_pks = []
    for amount in (100, 200):
        task = _make_task(db_session)
        task_pks.append(task.id)
        db_session.add(
            FinancialFact(
                task_id=task.id, counterparty_id=cp.id, amount_numeric=amount, currency="RUB",
                source_type="pyrus_field", validation_status="valid", computed_at=_now(),
            )
        )
    db_session.flush()
    # GATE E.1, раздел 17: домен "financial" выгружает payment_facts (одна
    # строка на задачу), а не financial_facts — иначе задача с суммой и НДС
    # давала в выгрузке две строки и Excel-сумма по колонке двоила деньги.
    rebuild_payment_facts(db_session, task_pks=task_pks)

    result = build_dataset(
        db_session,
        DatasetRequest(
            domain="financial", fields=[], group_by=["counterparty", "currency"],
            aggregations=[("sum", "amount"), ("count", "*")],
            filters=[DatasetFilter("counterparty", "eq", "тест сумм")],
        ),
    )
    assert result["row_count"] == 1
    row = result["rows"][0]
    assert row["sum_amount"] == 300
    assert row["count"] == 2


def test_build_dataset_limit_enforced(db_session: Session) -> None:
    with pytest.raises(DatasetBuilderError):
        build_dataset(db_session, DatasetRequest(domain="tasks", fields=["task_id"], limit=100000))


def test_lineage_unknown_entity_type_raises(db_session: Session) -> None:
    with pytest.raises(LineageError):
        get_fact_lineage(db_session, entity_type="not_a_type", entity_id=1)


def test_lineage_missing_fact_raises(db_session: Session) -> None:
    with pytest.raises(LineageError):
        get_fact_lineage(db_session, entity_type="financial_fact", entity_id=999_999_999)


def test_lineage_full_chain_for_financial_fact(db_session: Session) -> None:
    source = PyrusSource(
        pyrus_source_id=str(uuid.uuid4().int % 90_000 + 1000), name="Lineage Test",
        source_type=SourceType.FORM, business_domain="Тест", enabled=True,
    )
    db_session.add(source)
    db_session.flush()
    task = _make_task(db_session)
    db_session.add(PyrusTaskSource(task_id=task.id, source_id=source.id))
    db_session.flush()
    fact = FinancialFact(
        task_id=task.id, source_id=source.id, amount_numeric=500, currency="RUB",
        source_type="pyrus_field", validation_status="valid", computed_at=_now(),
    )
    db_session.add(fact)
    db_session.flush()
    db_session.add(
        ProvenanceLink(
            canonical_entity_type="financial_fact", canonical_entity_id=fact.id,
            source_type="task_field", task_id=task.id, pyrus_field_id=42,
        )
    )
    db_session.flush()

    lineage = get_fact_lineage(db_session, entity_type="financial_fact", entity_id=fact.id)
    assert lineage["provenance_status"] == "full"
    assert lineage["chain"][0]["source_name"] == "Lineage Test"
    assert lineage["chain"][0]["task_id"] == task.pyrus_task_id


def test_lineage_missing_provenance_status(db_session: Session) -> None:
    task = _make_task(db_session)
    fact = FinancialFact(
        task_id=task.id, amount_numeric=1, source_type="pyrus_field",
        validation_status="valid", computed_at=_now(),
    )
    db_session.add(fact)
    db_session.flush()

    lineage = get_fact_lineage(db_session, entity_type="financial_fact", entity_id=fact.id)
    assert lineage["provenance_status"] == "missing"
    assert lineage["chain"] == []
