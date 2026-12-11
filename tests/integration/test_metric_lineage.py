"""Этап G5-финал, раздел 3-4: metric lineage — агрегированные показатели
(не только отдельный факт). Синтетические данные, изолировано от объёма
боевых данных."""

import datetime
import uuid

import pytest
from sqlalchemy.orm import Session

from app.db.enums import SourceType
from app.db.models.canonical import FinancialFact, ProvenanceLink, TaskFact
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask, PyrusTaskSource
from app.services.canonical.metric_lineage import (
    MetricLineageError,
    decode_metric_id,
    encode_metric_id,
    get_metric_lineage,
)


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _make_task(db: Session, source: PyrusSource | None = None) -> PyrusTask:
    task_id = uuid.uuid4().int % 900_000_000 + 1_000_000_000
    now = _now()
    task = PyrusTask(
        pyrus_task_id=task_id, form_id=1, create_date=now, last_modified_date=now,
        current_step=1, first_seen_at=now, last_seen_at=now, is_archived=False,
        normalized_payload={"id": task_id, "fields": [], "comments": []},
    )
    db.add(task)
    db.flush()
    if source is not None:
        db.add(PyrusTaskSource(task_id=task.id, source_id=source.id))
        db.flush()
    return task


def _make_source(db: Session) -> PyrusSource:
    source = PyrusSource(
        pyrus_source_id=str(uuid.uuid4().int % 90_000 + 1000), name="Metric Lineage Test",
        source_type=SourceType.FORM, business_domain="Тест", enabled=True,
    )
    db.add(source)
    db.flush()
    return source


def test_encode_decode_roundtrip() -> None:
    mid = encode_metric_id("task_count", filter="open", domain="IT")
    decoded = decode_metric_id(mid)
    assert decoded["metric_type"] == "task_count"
    assert decoded["filter"] == "open"
    assert decoded["domain"] == "IT"


def test_encode_rejects_invalid_task_count_filter() -> None:
    with pytest.raises(MetricLineageError):
        encode_metric_id("task_count", filter="not_a_real_filter")


def test_encode_rejects_invalid_financial_group_by() -> None:
    with pytest.raises(MetricLineageError):
        encode_metric_id("financial_sum", group_by="not_a_real_group")


def test_decode_invalid_metric_id_raises() -> None:
    with pytest.raises(MetricLineageError):
        decode_metric_id("not-valid-base64!!!")


def test_task_count_lineage_with_full_provenance(db_session: Session) -> None:
    source = _make_source(db_session)
    task = _make_task(db_session, source)
    task_fact = TaskFact(task_id=task.id, source_id=source.id, is_open=True, business_status="open", computed_at=_now())
    db_session.add(task_fact)
    db_session.flush()
    db_session.add(
        ProvenanceLink(
            canonical_entity_type="department", canonical_entity_id=1,
            source_type="task_field", task_id=task.id, pyrus_field_id=7,
        )
    )
    db_session.flush()

    # source_id-фильтр — иначе на боевых данных (тысячи открытых задач с
    # меньшим task_id) наш синтетический item не попадёт в первые limit=50
    # по ORDER BY tf.task_id (та же проблема, что уже встречалась в этой
    # сессии с полнотекстовым поиском).
    mid = encode_metric_id("task_count", filter="open")
    result = get_metric_lineage(db_session, mid, limit=50, source_id=source.id)
    assert result["value"] >= 1
    matching = [i for i in result["items"] if i["task_id"] == task.id]
    assert len(matching) == 1
    assert result["metric"]["metric_type"] == "task_count"


def test_task_count_lineage_missing_provenance(db_session: Session) -> None:
    source = _make_source(db_session)
    task = _make_task(db_session, source)
    task_fact = TaskFact(task_id=task.id, source_id=source.id, is_overdue=True, business_status="overdue", computed_at=_now())
    db_session.add(task_fact)
    db_session.flush()
    # Намеренно НЕ создаём ProvenanceLink — задача без доказанного происхождения canonical-полей.

    mid = encode_metric_id("task_count", filter="overdue")
    result = get_metric_lineage(db_session, mid, limit=50)
    # Раздел 3-4: item-статус должен отражать РЕАЛЬНОЕ отсутствие provenance,
    # не путать с наличием source_id (это была реальная несогласованность,
    # найденная и исправленная в этой сессии).
    assert result["missing_provenance_count"] >= 1


def test_financial_sum_lineage_by_legal_entity(db_session: Session) -> None:
    from app.db.models.canonical import LegalEntity

    source = _make_source(db_session)
    task = _make_task(db_session, source)
    entity = LegalEntity(
        inn=str(uuid.uuid4().int % 9_000_000_000 + 1_000_000_000), kpp="7000000001",
        raw_name="Тест ЮЛ", canonical_name="тест юл", match_status="exact",
    )
    db_session.add(entity)
    db_session.flush()
    fact = FinancialFact(
        task_id=task.id, source_id=source.id, legal_entity_id=entity.id, amount_numeric=1500,
        currency="RUB", source_type="pyrus_field", validation_status="valid", computed_at=_now(),
    )
    db_session.add(fact)
    db_session.flush()
    db_session.add(
        ProvenanceLink(
            canonical_entity_type="financial_fact", canonical_entity_id=fact.id,
            source_type="task_field", task_id=task.id, pyrus_field_id=15,
        )
    )
    db_session.flush()

    mid = encode_metric_id("financial_sum", group_by="legal_entity", group_value="тест юл")
    result = get_metric_lineage(db_session, mid, limit=50)
    assert result["value"] == 1500
    assert result["coverage"] == 1.0  # раньше был реальный баг: coverage могло быть > 1.0
    assert len(result["items"]) == 1
    assert result["items"][0]["fact_type"] == "financial_fact"


def test_financial_sum_coverage_never_exceeds_one(db_session: Session) -> None:
    """Регрессия на реальный баг: LEFT JOIN на provenance_links мог
    задвоить счётчик при дублирующихся связях (найдено и исправлено при
    отладке в этой сессии) — coverage строго в [0, 1]."""
    source = _make_source(db_session)
    task = _make_task(db_session, source)
    fact = FinancialFact(
        task_id=task.id, source_id=source.id, amount_numeric=500, currency="USD",
        source_type="pyrus_field", validation_status="valid", computed_at=_now(),
    )
    db_session.add(fact)
    db_session.flush()
    # Намеренно создаём ДВЕ ProvenanceLink-строки на один и тот же факт —
    # именно так, как случалось при повторных backfill до фикса.
    for field_id in (10, 11):
        db_session.add(
            ProvenanceLink(
                canonical_entity_type="financial_fact", canonical_entity_id=fact.id,
                source_type="task_field", task_id=task.id, pyrus_field_id=field_id,
            )
        )
    db_session.flush()

    mid = encode_metric_id("financial_sum", group_by="currency", group_value="USD")
    result = get_metric_lineage(db_session, mid, limit=50)
    assert result["coverage"] is None or result["coverage"] <= 1.0


def test_pagination_has_more(db_session: Session) -> None:
    source = _make_source(db_session)
    for _ in range(5):
        task = _make_task(db_session, source)
        db_session.add(TaskFact(task_id=task.id, source_id=source.id, is_open=True, computed_at=_now()))
    db_session.flush()

    mid = encode_metric_id("task_count", filter="open")
    page1 = get_metric_lineage(db_session, mid, limit=2, offset=0)
    assert page1["has_more"] is True or page1["total"] <= 2


def test_limit_exceeds_max_raises(db_session: Session) -> None:
    mid = encode_metric_id("task_count", filter="open")
    with pytest.raises(MetricLineageError):
        get_metric_lineage(db_session, mid, limit=99999)


def test_attention_required_count_metric(db_session: Session) -> None:
    source = _make_source(db_session)
    task = _make_task(db_session, source)
    db_session.add(TaskFact(task_id=task.id, source_id=source.id, is_overdue=True, computed_at=_now()))
    db_session.flush()

    mid = encode_metric_id("attention_required_count", reason_code="overdue")
    result = get_metric_lineage(db_session, mid, limit=50, source_id=source.id)
    assert any(i["task_id"] == task.id for i in result["items"])
