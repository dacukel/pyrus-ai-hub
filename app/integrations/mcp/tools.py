"""Реализация MCP tools. По умолчанию каждый инструмент открывает
собственную короткую DB-сессию (MCP-сервер — отдельный процесс без
FastAPI DI); тесты передают `db=` явно (SAVEPOINT-изолированная сессия),
чтобы не писать в реальную dev/production БД.

Все инструменты всегда работают в integration/chat_visible-режиме (см.
app.services.search_query — раздел 16 мастер-промпта Этапа F: источники с
chat_visible=false не попадают в выдачу ни при каких условиях, фильтр
применяется на уровне SQL-запроса, а не постфактум).

Никаких обращений к OpenAI Responses API — только SQL по уже
синхронизированным/провалидированным данным (раздел 22)."""

import datetime
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models.audit import AuditLog
from app.db.session import SessionLocal
from app.integrations.mcp.formatters import (
    coverage_completeness_note,
    plain_snippet,
    task_canonical_url,
)
from app.integrations.mcp.schemas import (
    BusinessOverview,
    ComparePeriodsOutput,
    CoverageInfo,
    DataQualityOutput,
    DistributionBucket,
    FetchMetadata,
    FetchOutput,
    PeriodStats,
    SearchOutput,
    SearchResultEntry,
    TaskAnalyticsSummary,
    TaskDistributions,
    TaskTimeseries,
    TimeseriesPoint,
)
from app.services import analytics as analytics_service
from app.services.dashboard import get_dashboard_data
from app.services.search_query import MAX_LIMIT, SearchFilters, search_tasks
from app.web.request_context import get_redis_sync

_GENERIC_SOURCE_LABEL = "разрешённые синхронизированные источники"

class McpToolError(Exception):
    """Понятная MCP-ошибка для клиента (rate limit, неизвестный ID, ...)."""


@contextmanager
def _session_scope(db: Session | None) -> Generator[Session, None, None]:
    if db is not None:
        yield db
        return
    owned = SessionLocal()
    try:
        yield owned
    finally:
        owned.close()


def _audit(action: str, details: dict[str, Any], db: Session | None = None) -> None:
    with _session_scope(db) as session:
        session.add(
            AuditLog(
                actor="mcp",
                action=action,
                entity_type="mcp_tool",
                entity_id=None,
                details_json=details,
                created_at=datetime.datetime.now(tz=datetime.UTC),
            )
        )
        session.commit()


def _with_audit[T](action: str, db: Session | None, fn: Callable[[], T], **details_extra: Any) -> T:
    started = datetime.datetime.now(tz=datetime.UTC)
    status = "ok"
    try:
        return fn()
    except Exception:
        status = "error"
        raise
    finally:
        duration_ms = int((datetime.datetime.now(tz=datetime.UTC) - started).total_seconds() * 1000)
        _audit(action, {"status": status, "duration_ms": duration_ms, **details_extra}, db)


def _parse_date(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=datetime.UTC)
    except ValueError as exc:
        raise McpToolError(f"Некорректная дата '{value}', ожидается формат YYYY-MM-DD") from exc


def _coverage_info(
    total: int,
    analyzed: int,
    *,
    period: str | None,
    last_sync_at: str | None,
) -> CoverageInfo:
    percent = round(analyzed / total * 100, 1) if total else 0.0
    return CoverageInfo(
        total_tasks=total,
        analyzed_tasks=analyzed,
        coverage_percent=percent,
        source_name=_GENERIC_SOURCE_LABEL,
        period=period,
        last_sync_at=last_sync_at,
        completeness_note=coverage_completeness_note(total, analyzed),
    )


def enforce_rate_limit_or_raise(scope: str, limit: int, db: Session | None = None) -> bool:
    from app.web.ratelimit import check_rate_limit

    redis_client = get_redis_sync()
    try:
        allowed, _ = check_rate_limit(
            redis_client, scope=f"mcp_{scope}", identifier="tunnel", limit=limit, window_seconds=60
        )
        if not allowed:
            _audit("mcp_rate_limited", {"tool": scope}, db)
        return allowed
    finally:
        redis_client.close()


def _filters_from_args(date_from: str | None, date_to: str | None) -> SearchFilters:
    return SearchFilters(
        chat_visible_only=True,
        modified_from=_parse_date(date_from),
        modified_to=_parse_date(date_to),
    )


def _period_label(date_from: str | None, date_to: str | None) -> str | None:
    return f"{date_from or '…'} — {date_to or '…'}" if (date_from or date_to) else None


def run_search(query: str, limit: int | None = None, db: Session | None = None) -> SearchOutput:
    settings = get_settings()

    def _do() -> SearchOutput:
        if not enforce_rate_limit_or_raise("search", settings.mcp_search_rate_limit_per_minute, db):
            raise McpToolError("Превышен лимит запросов search. Повторите через минуту.")
        effective_limit = min(
            limit or settings.mcp_search_default_limit, settings.mcp_search_max_limit, MAX_LIMIT
        )
        with _session_scope(db) as session:
            filters = SearchFilters(q=query, chat_visible_only=True, limit=effective_limit, sort="relevance")
            page = search_tasks(session, filters)

        results = [
            SearchResultEntry(
                id=str(item.pyrus_task_id),
                title=item.title or f"Задача {item.pyrus_task_id}",
                url=task_canonical_url(settings, item.pyrus_task_id),
                snippet=plain_snippet(str(item.snippet_html) if item.snippet_html else None),
                source=item.source_name,
                last_modified_date=item.last_modified_date.isoformat() if item.last_modified_date else None,
                analysis_status=item.analysis_job_status,
                has_analysis=item.has_analysis,
            )
            for item in page.items
        ]
        return SearchOutput(results=results, total_matched=page.total, coverage_percent=page.coverage.percent)

    return _with_audit("mcp_search", db, _do, query_length=len(query or ""))


def run_fetch(id: str, db: Session | None = None) -> FetchOutput:  # noqa: A002 - имя параметра фиксировано контрактом ChatGPT fetch
    settings = get_settings()

    def _do() -> FetchOutput:
        if not enforce_rate_limit_or_raise("fetch", settings.mcp_fetch_rate_limit_per_minute, db):
            raise McpToolError("Превышен лимит запросов fetch. Повторите через минуту.")
        if not id.strip().isdigit():
            raise McpToolError(f"Некорректный ID задачи: '{id}'")
        pyrus_task_id = int(id)

        with _session_scope(db) as session:
            page = search_tasks(session, SearchFilters(q=str(pyrus_task_id), chat_visible_only=True, limit=1))

        if not page.items:
            raise McpToolError(
                f"Задача {pyrus_task_id} не найдена или недоступна (источник не открыт для ChatGPT)."
            )
        item = page.items[0]

        text_parts = [item.title or ""]
        if item.snippet_html:
            text_parts.append(plain_snippet(str(item.snippet_html), max_len=4000))
        text = "\n\n".join(p for p in text_parts if p)

        return FetchOutput(
            id=str(item.pyrus_task_id),
            title=item.title or f"Задача {item.pyrus_task_id}",
            text=text or "(текст задачи недоступен без allowlist поля формы)",
            url=task_canonical_url(settings, item.pyrus_task_id),
            metadata=FetchMetadata(
                source=item.source_name,
                pyrus_step=item.current_step,
                create_date=item.create_date.isoformat() if item.create_date else None,
                last_modified_date=item.last_modified_date.isoformat() if item.last_modified_date else None,
                is_archived=item.is_archived,
                has_analysis=item.has_analysis,
                analysis_status=item.analysis_job_status,
                is_stale=item.analysis_is_stale,
                confidence=item.confidence,
                data_sufficient=item.data_sufficient,
                request_type=item.request_type,
                category=item.category,
                priority=item.priority,
                status=item.status,
            ),
        )

    return _with_audit("mcp_fetch", db, _do, task_id=id)


def run_business_overview(db: Session | None = None) -> BusinessOverview:
    settings = get_settings()

    def _do() -> BusinessOverview:
        if not enforce_rate_limit_or_raise("analytics", settings.mcp_analytics_rate_limit_per_minute, db):
            raise McpToolError("Превышен лимит запросов аналитики. Повторите через минуту.")
        redis_client = get_redis_sync()
        try:
            with _session_scope(db) as session:
                data = get_dashboard_data(session, redis_client)
        finally:
            redis_client.close()

        summary = data["summary"]
        last_sync = data["last_incremental_sync"] or data["last_historical_sync"]
        return BusinessOverview(
            total_tasks=data["tasks_total"],
            active_tasks=data["tasks_active"],
            archived_tasks=data["tasks_archived"],
            analyzed_tasks=summary.analyzed_tasks,
            coverage_percent=summary.coverage_percent,
            validated_results=summary.analyzed_tasks,
            last_sync_at=last_sync.finished_at.isoformat() if last_sync and last_sync.finished_at else None,
            source_name=_GENERIC_SOURCE_LABEL,
            limitation_note=coverage_completeness_note(data["tasks_total"], summary.analyzed_tasks),
        )

    return _with_audit("mcp_analytics", db, _do, tool="get_business_overview")


def run_task_analytics(
    date_from: str | None = None, date_to: str | None = None, db: Session | None = None
) -> TaskAnalyticsSummary:
    settings = get_settings()

    def _do() -> TaskAnalyticsSummary:
        if not enforce_rate_limit_or_raise("analytics", settings.mcp_analytics_rate_limit_per_minute, db):
            raise McpToolError("Превышен лимит запросов аналитики. Повторите через минуту.")
        filters = _filters_from_args(date_from, date_to)
        with _session_scope(db) as session:
            summary = analytics_service.get_summary(session, filters)
        return TaskAnalyticsSummary(
            total_tasks=summary.total_tasks,
            analyzed_tasks=summary.analyzed_tasks,
            coverage_percent=summary.coverage_percent,
            validation_failed=summary.validation_failed,
            failed=summary.failed,
            blocked_by_redaction=summary.blocked_by_redaction,
            stale=summary.stale,
            not_analyzed=summary.not_analyzed,
            average_confidence=summary.average_confidence,
            coverage=_coverage_info(
                summary.total_tasks, summary.analyzed_tasks,
                period=_period_label(date_from, date_to), last_sync_at=None,
            ),
        )

    return _with_audit("mcp_analytics", db, _do, tool="get_task_analytics")


def run_task_distributions(
    date_from: str | None = None, date_to: str | None = None, db: Session | None = None
) -> TaskDistributions:
    settings = get_settings()

    def _do() -> TaskDistributions:
        if not enforce_rate_limit_or_raise("analytics", settings.mcp_analytics_rate_limit_per_minute, db):
            raise McpToolError("Превышен лимит запросов аналитики. Повторите через минуту.")
        filters = _filters_from_args(date_from, date_to)
        with _session_scope(db) as session:
            distributions = analytics_service.get_distributions(session, filters)
            summary = analytics_service.get_summary(session, filters)

        def _buckets(key: str) -> list[DistributionBucket]:
            return [
                DistributionBucket(value=str(row["value"]) if row["value"] is not None else None, count=row["count"])
                for row in distributions[key]
            ]

        return TaskDistributions(
            request_type=_buckets("request_type"),
            category=_buckets("category"),
            priority=_buckets("priority"),
            status=_buckets("status"),
            data_sufficient=_buckets("data_sufficient"),
            coverage=_coverage_info(
                summary.total_tasks, summary.analyzed_tasks,
                period=_period_label(date_from, date_to), last_sync_at=None,
            ),
        )

    return _with_audit("mcp_analytics", db, _do, tool="get_task_distributions")


def run_task_timeseries(
    date_from: str | None = None, date_to: str | None = None, db: Session | None = None
) -> TaskTimeseries:
    settings = get_settings()

    def _do() -> TaskTimeseries:
        if not enforce_rate_limit_or_raise("analytics", settings.mcp_analytics_rate_limit_per_minute, db):
            raise McpToolError("Превышен лимит запросов аналитики. Повторите через минуту.")
        filters = _filters_from_args(date_from, date_to)
        with _session_scope(db) as session:
            points = analytics_service.get_timeseries(session, filters)
            summary = analytics_service.get_summary(session, filters)
        return TaskTimeseries(
            points=[TimeseriesPoint(date=p["date"], count=p["count"]) for p in points],
            coverage=_coverage_info(
                summary.total_tasks, summary.analyzed_tasks,
                period=_period_label(date_from, date_to), last_sync_at=None,
            ),
        )

    return _with_audit("mcp_analytics", db, _do, tool="get_task_timeseries")


def run_compare_periods(
    period_a_from: str,
    period_a_to: str,
    period_b_from: str,
    period_b_to: str,
    label_a: str = "Период A",
    label_b: str = "Период B",
    db: Session | None = None,
) -> ComparePeriodsOutput:
    settings = get_settings()

    def _do() -> ComparePeriodsOutput:
        if not enforce_rate_limit_or_raise("analytics", settings.mcp_analytics_rate_limit_per_minute, db):
            raise McpToolError("Превышен лимит запросов аналитики. Повторите через минуту.")
        with _session_scope(db) as session:
            summary_a = analytics_service.get_summary(session, _filters_from_args(period_a_from, period_a_to))
            summary_b = analytics_service.get_summary(session, _filters_from_args(period_b_from, period_b_to))

        stats_a = PeriodStats(
            label=label_a, date_from=period_a_from, date_to=period_a_to,
            total_tasks=summary_a.total_tasks, analyzed_tasks=summary_a.analyzed_tasks,
            coverage_percent=summary_a.coverage_percent, average_confidence=summary_a.average_confidence,
        )
        stats_b = PeriodStats(
            label=label_b, date_from=period_b_from, date_to=period_b_to,
            total_tasks=summary_b.total_tasks, analyzed_tasks=summary_b.analyzed_tasks,
            coverage_percent=summary_b.coverage_percent, average_confidence=summary_b.average_confidence,
        )
        return ComparePeriodsOutput(
            period_a=stats_a,
            period_b=stats_b,
            delta_total_tasks=stats_b.total_tasks - stats_a.total_tasks,
            delta_analyzed_tasks=stats_b.analyzed_tasks - stats_a.analyzed_tasks,
            note=coverage_completeness_note(
                stats_a.total_tasks + stats_b.total_tasks, stats_a.analyzed_tasks + stats_b.analyzed_tasks
            ),
        )

    return _with_audit("mcp_analytics", db, _do, tool="compare_periods")


def run_data_quality(
    date_from: str | None = None, date_to: str | None = None, db: Session | None = None
) -> DataQualityOutput:
    settings = get_settings()

    def _do() -> DataQualityOutput:
        if not enforce_rate_limit_or_raise("analytics", settings.mcp_analytics_rate_limit_per_minute, db):
            raise McpToolError("Превышен лимит запросов аналитики. Повторите через минуту.")
        filters = _filters_from_args(date_from, date_to)
        with _session_scope(db) as session:
            report = analytics_service.get_data_quality_report(session, filters)
            summary = analytics_service.get_summary(session, filters)
            sample_reasons = analytics_service.get_sample_missing_reasons(session, filters, limit=5)
        return DataQualityOutput(
            total_validated=report["total_validated"],
            sufficient=report["sufficient"],
            insufficient=report["insufficient"],
            unknown=report["unknown"],
            validation_failed=summary.validation_failed,
            sample_missing_reasons=sample_reasons,
            coverage=_coverage_info(
                summary.total_tasks, summary.analyzed_tasks,
                period=_period_label(date_from, date_to), last_sync_at=None,
            ),
        )

    return _with_audit("mcp_analytics", db, _do, tool="get_data_quality")
