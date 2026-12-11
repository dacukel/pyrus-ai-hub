"""Данные главной страницы. Никаких обращений к OpenAI/Pyrus API — только
локальное состояние PostgreSQL/Redis/Celery (см. раздел V Этапа E)."""

import dataclasses
from typing import Any

import httpx
import redis
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.enums import SyncStatus, SyncType
from app.db.models.audit import AuditLog
from app.db.models.source import PyrusSource
from app.db.models.sync import SyncRun
from app.db.models.task import PyrusTask
from app.services.analytics import get_summary
from app.services.search_query import SearchFilters


@dataclasses.dataclass
class ServiceStatus:
    name: str
    status: str  # "ok" | "error" | "unknown"
    detail: str = ""


def check_postgres(db: Session) -> ServiceStatus:
    try:
        db.execute(select(1))
        return ServiceStatus("PostgreSQL", "ok")
    except Exception as exc:  # noqa: BLE001 - статус для дашборда, не должен ронять страницу
        return ServiceStatus("PostgreSQL", "error", str(exc)[:200])


def check_redis(redis_client: redis.Redis) -> ServiceStatus:
    try:
        redis_client.ping()
        return ServiceStatus("Redis", "ok")
    except Exception as exc:  # noqa: BLE001
        return ServiceStatus("Redis", "error", str(exc)[:200])


def check_celery(component: str, queue_name: str) -> ServiceStatus:
    try:
        from app.celery_app import celery_app

        inspector = celery_app.control.inspect(timeout=1.0)
        pong = inspector.ping()
        if pong:
            return ServiceStatus(component, "ok")
        return ServiceStatus(component, "unknown", "нет ответа за 1с")
    except Exception as exc:  # noqa: BLE001
        return ServiceStatus(component, "unknown", str(exc)[:200])


def check_mcp_server() -> ServiceStatus:
    """Проверяет только доступность внутри docker-сети (backend) — не
    вызывает MCP tools, не тратит rate limit, не требует MCP_INTERNAL_TOKEN
    (используется /healthz, см. app/integrations/mcp/security.py)."""
    try:
        response = httpx.get("http://mcp:8090/healthz", timeout=2.0)
        if response.status_code == 200:
            return ServiceStatus("MCP-сервер", "ok")
        return ServiceStatus("MCP-сервер", "error", f"HTTP {response.status_code}")
    except httpx.HTTPError as exc:
        return ServiceStatus("MCP-сервер", "error", str(exc)[:200])


@dataclasses.dataclass
class ChatGptIntegrationStatus:
    mcp_server: ServiceStatus
    visible_source_count: int
    last_mcp_request_at: str | None
    configured: bool


def get_chatgpt_integration_status(db: Session) -> ChatGptIntegrationStatus:
    mcp_status = check_mcp_server()

    visible_source_count = int(
        db.execute(
            select(func.count()).select_from(PyrusSource).where(
                PyrusSource.enabled.is_(True), PyrusSource.chat_visible.is_(True)
            )
        ).scalar_one()
    )

    last_mcp_entry = db.execute(
        select(AuditLog)
        .where(AuditLog.actor == "mcp")
        .order_by(AuditLog.id.desc())
        .limit(1)
    ).scalar_one_or_none()

    return ChatGptIntegrationStatus(
        mcp_server=mcp_status,
        visible_source_count=visible_source_count,
        last_mcp_request_at=last_mcp_entry.created_at.isoformat() if last_mcp_entry else None,
        configured=(mcp_status.status == "ok" and visible_source_count > 0),
    )


def get_dashboard_data(db: Session, redis_client: redis.Redis) -> dict[str, Any]:
    sources_total = db.execute(select(PyrusSource)).scalars().all()
    tasks_total = db.execute(select(PyrusTask.id, PyrusTask.is_archived)).all()

    summary = get_summary(db, SearchFilters())

    last_historical = db.execute(
        select(SyncRun)
        .where(SyncRun.sync_type == SyncType.HISTORICAL, SyncRun.status == SyncStatus.SUCCESS)
        .order_by(SyncRun.finished_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    last_incremental = db.execute(
        select(SyncRun)
        .where(SyncRun.sync_type == SyncType.INCREMENTAL, SyncRun.status == SyncStatus.SUCCESS)
        .order_by(SyncRun.finished_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    last_error_run = db.execute(
        select(SyncRun)
        .where(SyncRun.status == SyncStatus.FAILED)
        .order_by(SyncRun.finished_at.desc().nulls_last())
        .limit(1)
    ).scalar_one_or_none()

    return {
        "services": [
            check_postgres(db),
            check_redis(redis_client),
            check_celery("Worker", "celery"),
            check_celery("Beat", "celery"),
        ],
        "sources_total": len(sources_total),
        "sources_enabled": sum(1 for s in sources_total if s.enabled),
        "tasks_total": len(tasks_total),
        "tasks_active": sum(1 for _id, archived in tasks_total if not archived),
        "tasks_archived": sum(1 for _id, archived in tasks_total if archived),
        "summary": summary,
        "last_historical_sync": last_historical,
        "last_incremental_sync": last_incremental,
        "last_error_run": last_error_run,
        "chatgpt_integration": get_chatgpt_integration_status(db),
    }
