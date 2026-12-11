"""Этап G5B, раздел 14: executive overview — управленческий, не технический
срез. Раздел 14 явно запрещает "по всей компании", если система не
покрывает все процессы — используется реальное число синхронизированных
источников (раздел 5, PyrusSource.enabled), не общая фраза."""

import datetime

from sqlalchemy import func, select
from sqlalchemy import text as _text
from sqlalchemy.orm import Session

from app.db.models.source import PyrusSource
from app.services.auth.query_scope import (
    ALL_ALLOWED,
    ScopeResult,
    domain_scope_sql,
    get_allowed_domain_ids,
    get_allowed_source_ids,
    source_scope_sql,
)
from app.services.canonical.marts import get_domain_overview, get_operations_overview


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def get_executive_overview(
    db: Session,
    *,
    period_start: datetime.datetime | None = None,
    period_end: datetime.datetime | None = None,
    role: str | None = None,
    external_identity_id: int | None = None,
) -> dict:
    """Раздел 2/3 Этапа G6.4: role=None — обратная совместимость. role
    задан — enabled_sources/connected_processes/processes_without_data/
    financial_by_currency ВСЕ фильтруются по allowed_source_ids/
    allowed_domain_ids ДО агрегации — запрещённые источники и домены не
    влияют даже на счётчики company overview (раздел 3: safe company
    overview никогда не раскрывает count/имена запрещённых источников/
    доменов, даже в агрегате)."""
    now = _now()
    period_start = period_start or (now - datetime.timedelta(days=30))
    period_end = period_end or now

    source_scope: ScopeResult = ALL_ALLOWED if role is None else get_allowed_source_ids(
        db, role, external_identity_id=external_identity_id
    )
    domain_scope: ScopeResult = ALL_ALLOWED if role is None else get_allowed_domain_ids(
        db, role, external_identity_id=external_identity_id
    )

    source_scope_condition, source_scope_params = source_scope_sql(source_scope, column="id")
    enabled_sources = db.execute(
        select(func.count()).select_from(PyrusSource).where(
            PyrusSource.enabled.is_(True), _text(source_scope_condition)
        ),
        source_scope_params,
    ).scalar() or 0

    overall = get_operations_overview(
        db, period_start=period_start, period_end=period_end, role=role, external_identity_id=external_identity_id
    )

    domain_scope_condition, domain_scope_params = domain_scope_sql(domain_scope, column="id")
    domains = db.execute(
        _text(f"SELECT DISTINCT name FROM business_domains WHERE {domain_scope_condition} ORDER BY name"),
        domain_scope_params,
    ).scalars().all()
    per_domain = []
    for domain_name in domains:
        m = get_domain_overview(
            db, [domain_name], period_start=period_start, period_end=period_end,
            role=role, external_identity_id=external_identity_id,
        )
        per_domain.append(
            {
                "domain": domain_name,
                "task_count": m["task_count"],
                "open_count": m["open_count"],
                "overdue_count": m["overdue_count"],
                "backlog": m["backlog"],
                "created_in_period": m["created_in_period"],
                "avg_quality_score": m["avg_quality_score"],
                "very_stale_count": m["freshness"]["very_stale"],
            }
        )

    connected_processes = [d["domain"] for d in per_domain if d["task_count"] > 0]
    processes_without_data = [d["domain"] for d in per_domain if d["task_count"] == 0]
    top_backlog = sorted(per_domain, key=lambda d: d["backlog"], reverse=True)[:5]
    top_growth = sorted(per_domain, key=lambda d: d["created_in_period"], reverse=True)[:5]
    low_freshness = sorted(per_domain, key=lambda d: d["very_stale_count"], reverse=True)[:5]
    low_quality = sorted(
        [d for d in per_domain if d["avg_quality_score"] is not None],
        key=lambda d: d["avg_quality_score"],
    )[:5]

    # GATE E.1, раздел 11: сумма считается по payment_facts (одна задача =
    # один платёж), а НЕ по financial_facts. По сырым фактам задача с
    # суммой и НДС попадала в total_amount дважды — на живых данных это
    # давало 93 040 022,57 чистого двойного счёта.
    #
    # amount_total берётся только у RESOLVED: задачи, где сумму определить
    # нельзя, не притворяются нулём и не искажают итог — их видно в
    # get_financial_overview_v2.ambiguous_count.
    ff_scope_condition, ff_scope_params = source_scope_sql(source_scope, column="source_id")
    financial = db.execute(
        _text(
            f"""
            SELECT currency,
                   count(*) AS fact_count,
                   sum(amount_total) FILTER (
                       WHERE amount_resolution_status = 'RESOLVED'
                   ) AS total_amount,
                   count(*) FILTER (WHERE validation_status = 'invalid_amount') AS invalid_count,
                   count(*) FILTER (
                       WHERE amount_resolution_status = 'AMBIGUOUS'
                   ) AS ambiguous_count
            FROM payment_facts
            WHERE {ff_scope_condition}
            GROUP BY currency
            ORDER BY currency NULLS FIRST
            """
        ),
        ff_scope_params,
    ).mappings().all()
    financial_by_currency = [dict(r) for r in financial]

    ff_conflict_condition, ff_conflict_params = source_scope_sql(source_scope, column="ff.source_id")
    conflicted_amount_row = db.execute(
        _text(
            f"""
            SELECT count(*) AS conflicted_facts
            FROM financial_facts ff
            JOIN counterparties cp ON cp.id = ff.counterparty_id
            WHERE cp.match_status = 'conflict' AND {ff_conflict_condition}
            """
        ),
        ff_conflict_params,
    ).mappings().first()

    return {
        "calculated_at": now,
        "period_start": period_start,
        "period_end": period_end,
        "coverage_note": f"по {enabled_sources} синхронизированным источникам (не по всей компании)",
        "enabled_sources": enabled_sources,
        "connected_processes": connected_processes,
        "processes_without_data": processes_without_data,
        "open_count": overall["open_count"],
        "overdue_count": overall["overdue_count"],
        "created_in_period": overall["created_in_period"],
        "closed_in_period": overall["closed_in_period"],
        "top_backlog_processes": top_backlog,
        "top_growth_processes": top_growth,
        "low_freshness_processes": low_freshness,
        "low_quality_processes": low_quality,
        "financial_by_currency": financial_by_currency,
        "financial_facts_with_counterparty_conflict": dict(conflicted_amount_row or {}).get("conflicted_facts", 0),
        "limitations": [
            "currency=NULL означает валюта не подтверждена в источнике — такие суммы не включены ни в один агрегат по конкретной валюте",
            "legal_entity нормализованы по названию каталога (без ИНН) — match_status='ambiguous' для всех, это ожидаемо (честный пробел, см. docs/ARCHITECTURE.md), не ошибка",
            "суммы с конфликтующим контрагентом (match_status=conflict) показаны раздельно и требуют ручной проверки на /counterparties/review",
            "показатели вычисляются напрямую по task_facts/financial_facts на момент запроса, не по историческому снепшоту",
        ],
    }
