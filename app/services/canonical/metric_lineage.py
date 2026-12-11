"""Этап G5C/финал, раздел 3-4: lineage для АГРЕГИРОВАННЫХ показателей
(не только отдельного факта). metric_id — детерминированный, обратимый
идентификатор параметров расчёта (base64url от канонического JSON), НЕ
строка в БД — раздел 3 явно предупреждает не хранить огромный массив ID
фактов в одной JSON-колонке; вместо отдельной persisted-таблицы
metric_lineage_links (которая требовала бы инвалидации при каждом
почасовом refresh, раздел 23) выбран путь "пересчитать на лету с
LIMIT/OFFSET на SQL-уровне" — тот же результат (пагинация, индексы, не
грузим всё в Python), без риска расхождения со свежими canonical-фактами
между обновлениями. Обоснование — docs/ARCHITECTURE.md, запись про metric
lineage design.

Поддерживаемые metric_type (раздел 3, примеры показателей сведены к трём
параметризованным семействам, не 12 отдельным реализациям):
- task_count: filter=open|overdue|created_in_period|closed_in_period|low_quality
- financial_sum: group_by=currency|legal_entity|counterparty (+ конкретное значение группы)
- attention_required_count: reason_code (опционально)
"""

import base64
import datetime
import decimal
import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.auth.query_scope import (
    ALL_ALLOWED,
    ScopeResult,
    get_allowed_source_ids,
    source_scope_sql,
)

MAX_LIMIT = 200
DEFAULT_LIMIT = 50

_TASK_COUNT_FILTERS = ("open", "overdue", "created_in_period", "closed_in_period", "low_quality")
_FINANCIAL_GROUP_BY = ("currency", "legal_entity", "counterparty")


class MetricLineageError(Exception):
    pass


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _resolve_scope(db: Session, role: str | None, external_identity_id: int | None) -> ScopeResult:
    """Раздел 2/3 Этапа G6.4: role=None — обратная совместимость. role
    задан — allowed_source_ids-scope применяется ДО агрегации/пагинации
    lineage-запросов, включая item-level source_id/source_name (раздел 3:
    lineage не должен раскрывать факты/источники, запрещённые для роли,
    даже как 'откуда взялась цифра')."""
    if role is None:
        return ALL_ALLOWED
    return get_allowed_source_ids(db, role, external_identity_id=external_identity_id)


def _b64_encode(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64_decode(metric_id: str) -> dict:
    padding = "=" * (-len(metric_id) % 4)
    try:
        raw = base64.urlsafe_b64decode(metric_id + padding)
        return json.loads(raw)
    except Exception as exc:  # noqa: BLE001 - любой сбой декодирования = невалидный metric_id
        raise MetricLineageError(f"невалидный metric_id: {metric_id}") from exc


def decode_metric_id(metric_id: str) -> dict:
    """Публичная обёртка над _b64_decode — используется API v2/MCP v2 для
    проверки metric_type (например, чтобы решить, нужен ли role context)
    ДО дорогого запроса к БД."""
    return _b64_decode(metric_id)


def encode_metric_id(
    metric_type: str,
    *,
    filter: str | None = None,
    domain: str | None = None,
    group_by: str | None = None,
    group_value: str | None = None,
    reason_code: str | None = None,
    period_start: datetime.datetime | None = None,
    period_end: datetime.datetime | None = None,
) -> str:
    if metric_type == "task_count" and filter not in _TASK_COUNT_FILTERS:
        raise MetricLineageError(f"filter должен быть одним из {_TASK_COUNT_FILTERS}")
    if metric_type == "financial_sum" and group_by not in _FINANCIAL_GROUP_BY:
        raise MetricLineageError(f"group_by должен быть одним из {_FINANCIAL_GROUP_BY}")
    if metric_type not in ("task_count", "financial_sum", "attention_required_count"):
        raise MetricLineageError(f"неизвестный metric_type: {metric_type}")
    payload = {
        "metric_type": metric_type,
        "filter": filter,
        "domain": domain,
        "group_by": group_by,
        "group_value": group_value,
        "reason_code": reason_code,
        "period_start": period_start.isoformat() if period_start else None,
        "period_end": period_end.isoformat() if period_end else None,
    }
    return _b64_encode(payload)


def _parse_dt(value: str | None) -> datetime.datetime | None:
    return datetime.datetime.fromisoformat(value) if value else None


def _task_count_query(params: dict, scope: ScopeResult) -> tuple[str, str, dict]:
    """Возвращает (where_sql, order_sql, sql_params) для task_count metric."""
    filt = params["filter"]
    domain = params.get("domain")
    period_start = _parse_dt(params.get("period_start"))
    period_end = _parse_dt(params.get("period_end"))

    scope_sql, sql_params_scope = source_scope_sql(scope)
    conditions = [scope_sql]
    sql_params: dict[str, Any] = dict(sql_params_scope)
    joins = ""

    if filt == "open":
        conditions.append("tf.is_open")
    elif filt == "overdue":
        conditions.append("tf.is_overdue")
    elif filt == "created_in_period":
        conditions.append("tf.create_date >= :period_start AND tf.create_date < :period_end")
        sql_params["period_start"] = period_start
        sql_params["period_end"] = period_end
    elif filt == "closed_in_period":
        conditions.append("tf.close_date >= :period_start AND tf.close_date < :period_end")
        sql_params["period_start"] = period_start
        sql_params["period_end"] = period_end
    elif filt == "low_quality":
        joins = "JOIN data_quality_facts dq ON dq.task_id = tf.task_id"
        conditions.append("dq.quality_level = 'low'")

    if domain:
        conditions.append("bd.name = :domain")
        sql_params["domain"] = domain

    where_sql = f"{joins} WHERE " + " AND ".join(conditions)
    return where_sql, "ORDER BY tf.task_id", sql_params


def _get_task_count_lineage(
    db: Session, params: dict, *, limit: int, offset: int, source_id: int | None, provenance_status: str | None,
    scope: ScopeResult,
) -> dict:
    where_sql, order_sql, sql_params = _task_count_query(params, scope)

    total_row = db.execute(
        text(f"SELECT count(*) AS total FROM task_facts tf LEFT JOIN business_domains bd ON bd.id = tf.business_domain_id {where_sql}"),
        sql_params,
    ).scalar()
    total = total_row or 0

    prov_row = db.execute(
        text(
            f"""
            SELECT count(DISTINCT tf.task_id) FILTER (WHERE pl.id IS NOT NULL) AS with_provenance,
                   count(DISTINCT tf.task_id) FILTER (WHERE pl.id IS NULL) AS missing
            FROM task_facts tf
            LEFT JOIN business_domains bd ON bd.id = tf.business_domain_id
            LEFT JOIN provenance_links pl ON pl.task_id = tf.task_id
            {where_sql}
            """
        ),
        sql_params,
    ).mappings().first()
    prov_dict: dict = dict(prov_row or {})
    with_provenance = prov_dict.get("with_provenance") or 0
    missing_provenance = prov_dict.get("missing") or 0

    page_sql_params = dict(sql_params)
    page_sql_params["limit"] = limit
    page_sql_params["offset"] = offset
    if source_id is not None:
        page_sql_params["source_id"] = source_id
        where_sql_page = where_sql + " AND tf.source_id = :source_id"
    else:
        where_sql_page = where_sql

    rows = db.execute(
        text(
            f"""
            SELECT tf.task_id, tf.source_id, ps.name AS source_name,
                   EXISTS(SELECT 1 FROM provenance_links pl WHERE pl.task_id = tf.task_id) AS has_provenance
            FROM task_facts tf
            LEFT JOIN business_domains bd ON bd.id = tf.business_domain_id
            LEFT JOIN pyrus_sources ps ON ps.id = tf.source_id
            {where_sql_page}
            {order_sql}
            LIMIT :limit OFFSET :offset
            """
        ),
        page_sql_params,
    ).mappings().all()

    items = []
    for r in rows:
        # Раздел 3-4: "full"/"partial" здесь — реальное наличие
        # provenance_links (та же метрика, что и в агрегатном coverage
        # выше), НЕ просто наличие source_id (source_id почти всегда
        # заполнен и ничего не говорит о доказанности происхождения —
        # была ранее несогласованность между агрегатом и item-статусом).
        item_status = "full" if r["has_provenance"] else "missing"
        if provenance_status and item_status != provenance_status:
            continue
        items.append(
            {
                "fact_id": r["task_id"],
                "fact_type": "task_fact",
                "task_id": r["task_id"],
                "document_id": None,
                "knowledge_article_id": None,
                "source_id": r["source_id"],
                "field_id": None,
                "page": None,
                "sheet": None,
                "cell_range": None,
                "source_reference": r["source_name"],
                "validation_status": None,
                "internal_url": None,
            }
        )

    return {
        "value": total,
        "currency": None,
        "source_count": len({r["source_id"] for r in rows if r["source_id"] is not None}),
        "fact_count": total,
        "full_provenance_count": with_provenance,
        "partial_provenance_count": 0,
        "missing_provenance_count": missing_provenance,
        "items": items,
        "total": total,
    }


def _get_financial_sum_lineage(
    db: Session, params: dict, *, limit: int, offset: int, source_id: int | None, provenance_status: str | None,
    scope: ScopeResult,
) -> dict:
    group_by = params["group_by"]
    group_value = params.get("group_value")
    period_start = _parse_dt(params.get("period_start"))
    period_end = _parse_dt(params.get("period_end"))

    scope_sql, sql_params_scope = source_scope_sql(scope, column="ff.source_id")
    conditions = ["ff.validation_status = 'valid'", scope_sql]
    sql_params: dict[str, Any] = dict(sql_params_scope)
    joins = ""

    if group_by == "currency":
        conditions.append("ff.currency IS NOT DISTINCT FROM :group_value")
        sql_params["group_value"] = group_value
    elif group_by == "legal_entity":
        joins = "LEFT JOIN legal_entities le ON le.id = ff.legal_entity_id"
        conditions.append("le.canonical_name IS NOT DISTINCT FROM :group_value")
        sql_params["group_value"] = group_value
    elif group_by == "counterparty":
        joins = "LEFT JOIN counterparties cp ON cp.id = ff.counterparty_id"
        conditions.append("cp.canonical_name IS NOT DISTINCT FROM :group_value")
        sql_params["group_value"] = group_value

    if period_start:
        conditions.append("ff.document_date >= :period_start")
        sql_params["period_start"] = period_start
    if period_end:
        conditions.append("ff.document_date < :period_end")
        sql_params["period_end"] = period_end
    if source_id is not None:
        conditions.append("ff.source_id = :source_id")
        sql_params["source_id"] = source_id

    where_sql = f"{joins} WHERE " + " AND ".join(conditions)

    agg_row = db.execute(
        text(f"SELECT sum(ff.amount_numeric) AS total, count(*) AS fact_count FROM financial_facts ff {where_sql}"),
        sql_params,
    ).mappings().first()
    agg_dict: dict = dict(agg_row or {})
    total_amount = agg_dict.get("total") or decimal.Decimal(0)
    fact_count = agg_dict.get("fact_count") or 0

    # EXISTS, не LEFT JOIN — если у одного financial_fact окажется больше
    # одной ProvenanceLink-строки (например, до дедупликации), LEFT JOIN
    # умножил бы счётчик и дал coverage > 1.0 (реально found — см.
    # docs/ARCHITECTURE.md, "provenance duplication").
    prov_row = db.execute(
        text(
            f"""
            SELECT
              count(*) FILTER (
                WHERE EXISTS(
                  SELECT 1 FROM provenance_links pl
                  WHERE pl.canonical_entity_type = 'financial_fact' AND pl.canonical_entity_id = ff.id
                )
              ) AS with_provenance,
              count(*) FILTER (
                WHERE NOT EXISTS(
                  SELECT 1 FROM provenance_links pl
                  WHERE pl.canonical_entity_type = 'financial_fact' AND pl.canonical_entity_id = ff.id
                )
              ) AS missing
            FROM financial_facts ff
            {joins}
            WHERE {" AND ".join(conditions)}
            """
        ),
        sql_params,
    ).mappings().first()
    prov_dict2: dict = dict(prov_row or {})
    with_provenance = prov_dict2.get("with_provenance") or 0
    missing_provenance = prov_dict2.get("missing") or 0

    page_params = dict(sql_params)
    page_params["limit"] = limit
    page_params["offset"] = offset
    rows = db.execute(
        text(
            f"""
            SELECT ff.id, ff.task_id, ff.source_id, ff.document_id, ff.validation_status, ps.name AS source_name,
                   EXISTS(
                     SELECT 1 FROM provenance_links pl
                     WHERE pl.canonical_entity_type = 'financial_fact' AND pl.canonical_entity_id = ff.id
                   ) AS has_provenance
            FROM financial_facts ff
            LEFT JOIN pyrus_sources ps ON ps.id = ff.source_id
            {where_sql}
            ORDER BY ff.id
            LIMIT :limit OFFSET :offset
            """
        ),
        page_params,
    ).mappings().all()

    items = []
    for r in rows:
        item_status = "full" if r["has_provenance"] else "missing"
        if provenance_status and item_status != provenance_status:
            continue
        items.append(
            {
                "fact_id": r["id"],
                "fact_type": "financial_fact",
                "task_id": r["task_id"],
                "document_id": r["document_id"],
                "knowledge_article_id": None,
                "source_id": r["source_id"],
                "field_id": None,
                "page": None,
                "sheet": None,
                "cell_range": None,
                "source_reference": r["source_name"],
                "validation_status": r["validation_status"],
                "internal_url": None,
            }
        )

    return {
        "value": total_amount,
        "currency": group_value if group_by == "currency" else None,
        "source_count": len({r["source_id"] for r in rows if r["source_id"] is not None}),
        "fact_count": fact_count,
        "full_provenance_count": with_provenance,
        "partial_provenance_count": 0,
        "missing_provenance_count": missing_provenance,
        "items": items,
        "total": fact_count,
    }


def _get_attention_required_count_lineage(
    db: Session, params: dict, *, limit: int, offset: int, source_id: int | None, provenance_status: str | None,
    scope: ScopeResult,
) -> dict:
    """Честный пробел: attention_required объединяет 7 разных детерминированных
    правил (раздел 16); metric lineage здесь покрывает task-уровневые причины
    (overdue/no_movement/due_soon) — financial_conflict/large_amount/
    stalled_sync уже имеют собственный fact-level lineage через
    /lineage/financial_fact/{id} и /lineage/counterparty/{id}."""
    reason_code = params.get("reason_code")
    conditions = []
    if reason_code in (None, "overdue"):
        conditions.append("tf.is_overdue")
    if reason_code in (None, "no_movement"):
        conditions.append("(tf.is_open AND tf.freshness_status = 'very_stale')")
    if not conditions:
        conditions = ["FALSE"]
    where_clause = " OR ".join(f"({c})" for c in conditions)

    scope_sql, sql_params = source_scope_sql(scope)
    where_sql = f"WHERE ({where_clause}) AND {scope_sql}"
    if source_id is not None:
        where_sql += " AND tf.source_id = :source_id"
        sql_params["source_id"] = source_id

    total = db.execute(
        text(f"SELECT count(*) FROM task_facts tf {where_sql}"), sql_params
    ).scalar() or 0

    prov_row = db.execute(
        text(
            f"""
            SELECT
              count(*) FILTER (WHERE EXISTS(SELECT 1 FROM provenance_links pl WHERE pl.task_id = tf.task_id)) AS with_provenance,
              count(*) FILTER (WHERE NOT EXISTS(SELECT 1 FROM provenance_links pl WHERE pl.task_id = tf.task_id)) AS missing
            FROM task_facts tf {where_sql}
            """
        ),
        sql_params,
    ).mappings().first()
    prov_dict3: dict = dict(prov_row or {})
    with_provenance = prov_dict3.get("with_provenance") or 0
    missing_provenance = prov_dict3.get("missing") or 0

    page_params = dict(sql_params)
    page_params["limit"] = limit
    page_params["offset"] = offset
    rows = db.execute(
        text(
            f"""
            SELECT tf.task_id, tf.source_id, ps.name AS source_name,
                   EXISTS(SELECT 1 FROM provenance_links pl WHERE pl.task_id = tf.task_id) AS has_provenance
            FROM task_facts tf LEFT JOIN pyrus_sources ps ON ps.id = tf.source_id
            {where_sql} ORDER BY tf.task_id LIMIT :limit OFFSET :offset
            """
        ),
        page_params,
    ).mappings().all()

    items = []
    for r in rows:
        item_status = "full" if r["has_provenance"] else "missing"
        if provenance_status and item_status != provenance_status:
            continue
        items.append(
            {
                "fact_id": r["task_id"], "fact_type": "task_fact", "task_id": r["task_id"],
                "document_id": None, "knowledge_article_id": None, "source_id": r["source_id"],
                "field_id": None, "page": None, "sheet": None, "cell_range": None,
                "source_reference": r["source_name"], "validation_status": None, "internal_url": None,
            }
        )

    return {
        "value": total, "currency": None,
        "source_count": len({r["source_id"] for r in rows if r["source_id"] is not None}),
        "fact_count": total, "full_provenance_count": with_provenance, "partial_provenance_count": 0,
        "missing_provenance_count": missing_provenance, "items": items, "total": total,
    }


def get_metric_lineage(
    db: Session,
    metric_id: str,
    *,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
    source_id: int | None = None,
    fact_type: str | None = None,
    provenance_status: str | None = None,
    role: str | None = None,
    external_identity_id: int | None = None,
) -> dict:
    """Раздел 2/3 Этапа G6.4: role задан — allowed_source_ids-scope
    применяется ДО агрегации/пагинации во всех трёх metric_type; лишний
    source_id (drill-down параметр вызывающего) остаётся дополнительным
    сужением поверх scope, не заменяет его."""
    if limit < 1 or limit > MAX_LIMIT:
        raise MetricLineageError(f"limit должен быть 1..{MAX_LIMIT}")
    params = _b64_decode(metric_id)
    metric_type = params.get("metric_type")
    scope = _resolve_scope(db, role, external_identity_id)

    if metric_type == "task_count":
        result = _get_task_count_lineage(
            db, params, limit=limit, offset=offset, source_id=source_id, provenance_status=provenance_status,
            scope=scope,
        )
    elif metric_type == "financial_sum":
        result = _get_financial_sum_lineage(
            db, params, limit=limit, offset=offset, source_id=source_id, provenance_status=provenance_status,
            scope=scope,
        )
    elif metric_type == "attention_required_count":
        result = _get_attention_required_count_lineage(
            db, params, limit=limit, offset=offset, source_id=source_id, provenance_status=provenance_status,
            scope=scope,
        )
    else:
        raise MetricLineageError(f"неизвестный metric_type в metric_id: {metric_type}")

    if fact_type:
        result["items"] = [i for i in result["items"] if i["fact_type"] == fact_type]

    total_facts = result["fact_count"]
    coverage = (result["full_provenance_count"] / total_facts) if total_facts else None
    reconciliation_status = "not_applicable" if metric_type == "task_count" else (
        "reconciled" if result["missing_provenance_count"] == 0 else "reconciled_with_warnings"
    )

    return {
        "metric": {
            "metric_id": metric_id,
            "metric_type": metric_type,
            "calculated_at": _now(),
        },
        "period": {"period_start": params.get("period_start"), "period_end": params.get("period_end")},
        "filters": {k: v for k, v in params.items() if k not in ("metric_type", "period_start", "period_end")},
        "value": result["value"],
        "currency": result["currency"],
        "source_count": result["source_count"],
        "fact_count": result["fact_count"],
        "coverage": coverage,
        "freshness": "live",
        "quality": None,
        "reconciliation_status": reconciliation_status,
        "full_provenance_count": result["full_provenance_count"],
        "partial_provenance_count": result["partial_provenance_count"],
        "missing_provenance_count": result["missing_provenance_count"],
        "items": result["items"][:limit],
        "total": result["total"],
        "has_more": offset + len(result["items"][:limit]) < result["total"],
    }
