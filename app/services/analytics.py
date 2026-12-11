"""Аналитика поверх task_search_documents — только SQL-агрегации, без новых
обращений к OpenAI (см. раздел S мастер-промпта Этапа E).

Важно: distributions строятся только по задачам с has_analysis=True и
analysis_is_stale=False (валидированные актуальные результаты) —
validation_failed/failed/blocked_by_redaction/stale/not_analyzed считаются
и показываются ОТДЕЛЬНО, не подмешиваются в проценты (раздел U)."""

import dataclasses
import datetime

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from app.db.models.analysis import AnalysisResult
from app.db.models.search_document import TaskSearchDocument
from app.services.search_query import SearchFilters, apply_base_filters


@dataclasses.dataclass
class AnalyticsSummary:
    total_tasks: int
    analyzed_tasks: int  # has_analysis=True, not stale
    coverage_percent: float
    validation_failed: int
    failed: int
    blocked_by_redaction: int
    stale: int
    not_analyzed: int
    average_confidence: float | None


def _valid_query(filters: SearchFilters) -> Select:
    doc = TaskSearchDocument
    return apply_base_filters(select(doc), filters).where(
        doc.has_analysis.is_(True), doc.analysis_is_stale.is_(False)
    )


def get_summary(db: Session, filters: SearchFilters) -> AnalyticsSummary:
    doc = TaskSearchDocument
    base = apply_base_filters(select(doc.id, doc.analysis_job_status, doc.has_analysis, doc.analysis_is_stale), filters)
    rows = db.execute(base).all()

    total = len(rows)
    analyzed = sum(1 for r in rows if r.has_analysis and not r.analysis_is_stale)
    validation_failed = sum(1 for r in rows if r.analysis_job_status == "validation_failed")
    failed = sum(1 for r in rows if r.analysis_job_status == "failed")
    blocked = sum(1 for r in rows if r.analysis_job_status == "blocked_by_redaction")
    stale = sum(1 for r in rows if r.has_analysis and r.analysis_is_stale)
    not_analyzed = sum(1 for r in rows if r.analysis_job_status is None)

    valid_subq = _valid_query(filters).subquery()
    avg_confidence = db.execute(select(func.avg(valid_subq.c.confidence))).scalar_one()

    return AnalyticsSummary(
        total_tasks=total,
        analyzed_tasks=analyzed,
        coverage_percent=round(analyzed / total * 100, 1) if total else 0.0,
        validation_failed=validation_failed,
        failed=failed,
        blocked_by_redaction=blocked,
        stale=stale,
        not_analyzed=not_analyzed,
        average_confidence=round(float(avg_confidence), 3) if avg_confidence is not None else None,
    )


def get_distributions(db: Session, filters: SearchFilters) -> dict[str, list[dict]]:
    valid = _valid_query(filters).subquery()

    def _dist(column_name: str) -> list[dict]:
        column = valid.c[column_name]
        rows = db.execute(
            select(column, func.count()).group_by(column).order_by(func.count().desc())
        ).all()
        return [{"value": value, "count": count} for value, count in rows]

    data_sufficient_rows = db.execute(
        select(valid.c.data_sufficient, func.count()).group_by(valid.c.data_sufficient)
    ).all()

    return {
        "request_type": _dist("request_type"),
        "category": _dist("category"),
        "priority": _dist("priority"),
        "status": _dist("status"),
        "data_sufficient": [
            {"value": value, "count": count} for value, count in data_sufficient_rows
        ],
    }


def get_timeseries(db: Session, filters: SearchFilters) -> list[dict]:
    """Количество задач по дате last_modified_date (не требует анализа —
    показывает активность вообще, coverage считается отдельно)."""
    doc = TaskSearchDocument
    base = apply_base_filters(select(doc), filters).subquery()
    day_col = func.date_trunc("day", base.c.last_modified_date)
    rows = db.execute(
        select(day_col.label("day"), func.count())
        .where(base.c.last_modified_date.is_not(None))
        .group_by(day_col)
        .order_by(day_col)
    ).all()
    return [{"date": day.date().isoformat() if isinstance(day, datetime.datetime) else str(day), "count": count} for day, count in rows]


def get_data_quality_report(db: Session, filters: SearchFilters) -> dict:
    valid = _valid_query(filters).subquery()
    total = db.execute(select(func.count()).select_from(valid)).scalar_one()
    sufficient = db.execute(
        select(func.count()).select_from(valid).where(valid.c.data_sufficient.is_(True))
    ).scalar_one()
    insufficient = db.execute(
        select(func.count()).select_from(valid).where(valid.c.data_sufficient.is_(False))
    ).scalar_one()
    unknown = total - sufficient - insufficient
    return {
        "total_validated": total,
        "sufficient": sufficient,
        "insufficient": insufficient,
        "unknown": unknown,
    }


def get_sample_missing_reasons(db: Session, filters: SearchFilters, limit: int = 5) -> list[str]:
    """data_quality.missing — свободный текст от модели (не категориальное
    значение), поэтому осмысленной частотной агрегации по нему нет —
    возвращается выборка уникальных формулировок, а не "топ причин"."""
    insufficient = _valid_query(filters).where(TaskSearchDocument.data_sufficient.is_(False)).subquery()
    rows = db.execute(
        select(AnalysisResult.result_json)
        .join(insufficient, insufficient.c.task_id == AnalysisResult.task_id)
        .where(AnalysisResult.is_stale.is_(False))
        .limit(limit * 4)
    ).all()

    reasons: list[str] = []
    seen: set[str] = set()
    for (result_json,) in rows:
        data_quality = (result_json or {}).get("data_quality") or {}
        for reason in data_quality.get("missing") or []:
            if reason not in seen:
                seen.add(reason)
                reasons.append(reason)
            if len(reasons) >= limit:
                return reasons
    return reasons
