"""Этап G6.6, разделы 3-4: инструменты каталога источников, отделённые от
бизнес-аналитики (get_company_overview больше не единственный источник
diagnostics-полей — раздел 3 явно требует отдельный get_connection_info).

get_connection_info — техническая идентификация backend'а (какая сборка,
какой toolset, сколько источников реально обнаружено/включено/доступно
ИМЕННО этому identity).

list_available_sources / get_source_details — раздел 4: показать все 28
approved_active источников поимённо (не только домены), а не прятать их
за агрегированной сводкой по 9 доменам."""

from datetime import datetime
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.db.enums import SourceGovernanceStatus, SourceType, SyncStatus
from app.db.models.canonical import TaskFact
from app.db.models.catalog import PyrusCatalog
from app.db.models.document import Document
from app.db.models.field_mapping import FieldMapping
from app.db.models.source import PyrusSource
from app.db.models.sync import SyncRun
from app.integrations.mcp_v2.business_tools import MCP_V2_DATA_SCOPE_VERSION, MCP_V2_TOOLSET_VERSION
from app.services.auth import policy

_AVAILABLE_STATUSES = (SourceGovernanceStatus.APPROVED_ACTIVE, SourceGovernanceStatus.APPROVED_LOW_ACTIVITY)

_EXCLUSION_REASONS: dict[SourceGovernanceStatus, str] = {
    SourceGovernanceStatus.DISCOVERED: "Источник обнаружен, ещё не прошёл первичный разбор.",
    SourceGovernanceStatus.PENDING_REVIEW: "Ожидает объективного триажа перед решением владельца.",
    SourceGovernanceStatus.PENDING_BUSINESS_REVIEW: "Объективный триаж завершён, ожидает решения владельца.",
    SourceGovernanceStatus.EXCLUDED_DEPRECATED: "Помечен как устаревшая/заменённая версия формы (\"НЕ ИСПОЛЬЗОВАТЬ\"/\"[Архив]\" в названии).",
    SourceGovernanceStatus.EXCLUDED_SENSITIVE: "Исключён по чувствительности данных — требует отдельного разрешения владельца.",
    SourceGovernanceStatus.EXCLUDED_DUPLICATE: "Дубликат другого approved_active источника.",
    SourceGovernanceStatus.EXCLUDED_EMPTY: "0 задач за всё время — синхронизировать нечего.",
    SourceGovernanceStatus.EXCLUDED_TEST: "Тестовая/техническая форма, не относится к реальным бизнес-процессам.",
    SourceGovernanceStatus.EXCLUDED_ARCHIVE: "Архивная форма без текущей деловой активности.",
    SourceGovernanceStatus.EXCLUDED_NO_ACCESS: "Нет технического доступа синхронизации (permission/scope Pyrus API).",
    SourceGovernanceStatus.REQUIRES_ROLE_ACCESS: "Требует отдельной роли доступа, не входит в стандартный owner scope.",
    SourceGovernanceStatus.BLOCKED: "Заблокирован администратором.",
    SourceGovernanceStatus.SYNCING: "Синхронизация в процессе.",
    SourceGovernanceStatus.ERROR: "Последняя синхронизация завершилась ошибкой.",
}


def _exclusion_reason(status: SourceGovernanceStatus) -> str | None:
    if status in _AVAILABLE_STATUSES:
        return None
    return _EXCLUSION_REASONS.get(status, f"governance_status={status.value}")


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _authentication_type(ctx: policy.AuthorizationContext) -> str:
    """GATE D.3, раздел 8.2. issuer="api_key" ставится в
    app/services/auth/api_keys.py; Auth0 кладёт туда URL издателя токена
    (app/services/auth/auth0_validator.py). Различаем по факту, а не по
    предположению о том, как клиент подключился."""
    if ctx.issuer == "api_key":
        return "api_key"
    if ctx.issuer:
        return "oauth"
    return "unauthenticated"


def _safe_schema_hash() -> str | None:
    """Хеш схем; None, если посчитать не удалось — молчаливая единица
    измерения хуже отсутствующей."""
    try:
        from app.integrations.mcp_v2.business_tools import compute_tool_schema_hash

        return compute_tool_schema_hash()
    except Exception:  # noqa: BLE001
        return None


def get_connection_info_tool(
    db: Session, ctx: policy.AuthorizationContext, *, total_tool_count: int
) -> dict[str, Any]:
    from app.core.config import get_settings
    from app.core.version import get_version_info

    version_info = get_version_info()
    settings = get_settings()
    # Раздел 7 Этапа G6.7: раньше здесь вызывался query_scope.py::
    # get_source_scope_diagnostics(role, identity_id) — он ПЕРЕСОБИРАЕТ
    # scope из БД по имени роли/invite, а НЕ использует уже построенный ctx.
    # Для API-ключей (role="owner_full", identity_id=None, реальный scope
    # уже лежит в ctx.allowed_sources) это давало available_source_count=0
    # даже при allowed_sources=ALL — найдено живым тестом реального ключа.
    # Считаем available НАПРЯМУЮ из ctx, тем же правилом, что task_tools.py
    # ::_authorized_source_ids (enabled + approved + sensitivity-гейт).
    discovered = db.execute(select(func.count()).select_from(PyrusSource)).scalar() or 0
    enabled = db.execute(select(func.count()).select_from(PyrusSource).where(PyrusSource.enabled.is_(True))).scalar() or 0
    approved_rows = db.execute(
        select(PyrusSource.id, PyrusSource.sensitivity).where(
            PyrusSource.enabled.is_(True), PyrusSource.governance_status.in_(_AVAILABLE_STATUSES)
        )
    ).all()
    if ctx.allowed_sources == policy.ALL:
        available = sum(1 for _id, sens in approved_rows if policy.check_sensitivity_allowed(ctx, sens.value))
    elif isinstance(ctx.allowed_sources, frozenset):
        allowed_ids = ctx.allowed_sources
        available = sum(
            1 for source_id, sens in approved_rows
            if source_id in allowed_ids and policy.check_sensitivity_allowed(ctx, sens.value)
        )
    else:
        available = 0
    scope_counts = {
        "discovered_source_count": discovered,
        "enabled_source_count": enabled,
        "available_source_count": available,
    }

    # GATE D.3, раздел 8.1: available_source_count считает
    # enabled+approved_governance — это область DEFAULT METRICS (51), а НЕ
    # то, что видит владелец. Раньше единственный счётчик источников в
    # ответе означал именно её, из-за чего ответ читался как "владельцу
    # доступен 51 источник", хотя owner_access_enabled=true стоит у всех
    # 107. Возвращаем четыре РАЗНЫХ вопроса раздельно, вместо одного
    # перегруженного числа.
    raw_sync_sources = db.execute(
        select(func.count()).select_from(PyrusSource).where(PyrusSource.raw_sync_enabled.is_(True))
    ).scalar() or 0
    owner_access_sources = db.execute(
        select(func.count()).select_from(PyrusSource).where(PyrusSource.owner_access_enabled.is_(True))
    ).scalar() or 0
    default_metrics_sources = db.execute(
        select(func.count()).select_from(PyrusSource).where(PyrusSource.default_metrics_included.is_(True))
    ).scalar() or 0
    # GATE E, раздел 10: owner_access_source_count складывал формы и списки
    # в одно число, и «156» невозможно было проверить, не залезая в БД.
    # Разбиваем по типам — считая из БД, а не подставляя константы.
    by_type = {
        str(row[0]): row[1]
        for row in db.execute(
            select(PyrusSource.source_type, func.count())
            .where(PyrusSource.owner_access_enabled.is_(True))
            .group_by(PyrusSource.source_type)
        ).all()
    }

    def _count_of(kind: str) -> int:
        for key, value in by_type.items():
            if key.upper().endswith(kind):
                return int(value)
        return 0

    form_source_count = _count_of("FORM")
    list_source_count = _count_of("LIST")
    other_source_count = sum(by_type.values()) - form_source_count - list_source_count
    default_metrics_form_count = db.execute(
        select(func.count())
        .select_from(PyrusSource)
        .where(
            PyrusSource.default_metrics_included.is_(True),
            PyrusSource.source_type == SourceType.FORM,
        )
    ).scalar() or 0
    blocked_source_count = db.execute(
        select(func.count())
        .select_from(PyrusSource)
        .where(PyrusSource.owner_access_enabled.is_(False))
    ).scalar() or 0
    catalog_source_count = db.execute(
        select(func.count()).select_from(PyrusCatalog)
    ).scalar() or 0
    excluded_from_default_metrics = db.execute(
        select(func.count()).select_from(PyrusSource).where(
            PyrusSource.owner_access_enabled.is_(True),
            PyrusSource.default_metrics_included.is_(False),
        )
    ).scalar() or 0

    available_domains = db.execute(
        select(func.count(func.distinct(PyrusSource.business_domain))).where(
            PyrusSource.enabled.is_(True),
            PyrusSource.governance_status.in_(_AVAILABLE_STATUSES),
            PyrusSource.business_domain.is_not(None),
        )
    ).scalar() or 0

    last_success = db.execute(select(func.max(SyncRun.finished_at)).where(SyncRun.status == SyncStatus.SUCCESS)).scalar()
    last_failed = db.execute(select(func.max(SyncRun.finished_at)).where(SyncRun.status == SyncStatus.FAILED)).scalar()

    available_tool_count = total_tool_count if ctx.allowed_tools == policy.ALL else (
        len(ctx.allowed_tools) if isinstance(ctx.allowed_tools, frozenset) else 0
    )

    return {
        "backend": "mcp-v2",
        "server_version": version_info["git_commit"],
        "toolset_version": MCP_V2_TOOLSET_VERSION,
        "data_scope_version": MCP_V2_DATA_SCOPE_VERSION,
        "deployment_id": version_info["app_version"] or version_info["git_commit"],
        "build_timestamp": version_info["build_timestamp"],
        "discovered_source_count": scope_counts["discovered_source_count"],
        "enabled_source_count": scope_counts["enabled_source_count"],
        "available_source_count": scope_counts["available_source_count"],
        # Раздел 8.1: четыре независимых вопроса вместо одного числа.
        "raw_sync_source_count": raw_sync_sources,
        "owner_access_source_count": owner_access_sources,
        "owner_access_source_count_total": owner_access_sources,
        "form_source_count": form_source_count,
        "list_source_count": list_source_count,
        "catalog_source_count": catalog_source_count,
        "knowledge_source_count": 0,
        "other_source_count": other_source_count,
        "default_metrics_source_count": default_metrics_sources,
        "default_metrics_form_count": default_metrics_form_count,
        "blocked_source_count": blocked_source_count,
        "excluded_from_default_metrics_count": excluded_from_default_metrics,
        "source_count_note": (
            "available_source_count/default_metrics_source_count — область KPI по умолчанию "
            "(канонические текущие источники). owner_access_source_count — сколько источников "
            "доступно владельцу для поиска, включая архивные/дублирующие/пустые. "
            "Эти числа НЕ обязаны совпадать. owner_access_source_count_total = "
            "form_source_count + list_source_count + other_source_count; "
            "catalog_source_count считается по справочникам Pyrus и в сумму "
            "источников не входит. knowledge_source_count = 0: публичного API "
            "Базы знаний Pyrus не обнаружено."
        ),
        "available_domain_count": available_domains,
        "available_tool_count": available_tool_count,
        # Раздел 11: build_commit отдавался только под именем
        # server_version, и понять, что это именно коммит образа, было
        # нельзя. Возвращаем явно, рядом с временем сборки.
        "build_commit": version_info.get("git_commit"),
        "tool_schema_hash": _safe_schema_hash(),
        "schema_contract_note": (
            "tool_schema_hash считается по фактическим сигнатурам инструментов. "
            "Если он отличается от того, что запомнил коннектор, снапшот tools/list "
            "устарел и приложение надо переподключить."
        ),
        # Раздел 8.3: available_tool_count — это то, что разрешено ЭТОЙ
        # identity на бэкенде. Сколько инструментов реально закэшировал
        # ChatGPT-коннектор при авторизации, бэкенд знать не может (снапшот
        # живёт на стороне коннектора) — возвращаем null, а не догадку.
        "backend_tool_count": total_tool_count,
        "connector_snapshot_tool_count": None,
        "tool_count_note": (
            "backend_tool_count — сколько инструментов реально отдаёт этот сервер сейчас. "
            "connector_snapshot_tool_count неизвестен серверу: ChatGPT кэширует список "
            "инструментов на своей стороне в момент авторизации. Если клиент видит меньше — "
            "его снапшот устарел, бэкенд при этом исправен."
        ),
        # Раздел 8.2: тип аутентификации не возвращался вообще.
        "authentication_type": _authentication_type(ctx),
        "role": ctx.role,
        "last_successful_sync_at": _iso(last_success),
        "last_failed_sync_at": _iso(last_failed),
        "writeback_enabled": settings.enable_writeback,
    }


def _task_stats_by_source(db: Session, source_ids: list[int]) -> dict[int, Any]:
    if not source_ids:
        return {}
    rows = db.execute(
        select(
            TaskFact.source_id,
            func.count().label("task_count"),
            func.sum(case((TaskFact.is_open.is_(True), 1), else_=0)).label("active_count"),
            func.sum(case((TaskFact.pyrus_is_archived.is_(True), 1), else_=0)).label("archived_count"),
            func.sum(case((TaskFact.is_overdue.is_(True), 1), else_=0)).label("overdue_count"),
            func.max(TaskFact.last_modified_date).label("last_activity_at"),
            func.mode().within_group(TaskFact.business_process).label("business_process"),
            func.avg(TaskFact.data_quality_score).label("avg_quality"),
        )
        .where(TaskFact.source_id.in_(source_ids))
        .group_by(TaskFact.source_id)
    ).all()
    return {r.source_id: r for r in rows}


def _doc_counts_by_source(db: Session, source_ids: list[int]) -> dict[int, int]:
    if not source_ids:
        return {}
    rows = db.execute(
        select(Document.source_id, func.count().label("n"))
        .where(Document.source_id.in_(source_ids))
        .group_by(Document.source_id)
    ).all()
    return {r.source_id: r.n for r in rows}


def _last_sync_by_source(db: Session, source_ids: list[int]) -> dict[int, Any]:
    if not source_ids:
        return {}
    rows = db.execute(
        select(
            SyncRun.source_id,
            func.max(SyncRun.finished_at).label("last_sync_at"),
        )
        .where(SyncRun.source_id.in_(source_ids), SyncRun.status == SyncStatus.SUCCESS)
        .group_by(SyncRun.source_id)
    ).all()
    return {r.source_id: r.last_sync_at for r in rows}


def list_available_sources_tool(
    db: Session,
    ctx: policy.AuthorizationContext,
    *,
    domain: str | None = None,
    status: str | None = None,
    enabled: bool | None = None,
    search: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    q = select(PyrusSource)
    if domain:
        q = q.where(PyrusSource.business_domain == domain)
    if status:
        try:
            q = q.where(PyrusSource.governance_status == SourceGovernanceStatus(status))
        except ValueError:
            return {"error": "unknown_status", "detail": f"Неизвестный governance_status: {status}", "items": [], "total": 0}
    if enabled is not None:
        q = q.where(PyrusSource.enabled.is_(enabled))
    if search:
        q = q.where(PyrusSource.name.ilike(f"%{search}%"))

    total = db.execute(select(func.count()).select_from(q.subquery())).scalar() or 0
    rows = db.execute(q.order_by(PyrusSource.id).limit(min(limit, 200)).offset(max(offset, 0))).scalars().all()

    ids = [r.id for r in rows]
    task_stats = _task_stats_by_source(db, ids)
    doc_counts = _doc_counts_by_source(db, ids)
    last_sync = _last_sync_by_source(db, ids)

    items = []
    for r in rows:
        t = task_stats.get(r.id)
        available_to_user = (
            policy.check_source_allowed(ctx, r.id)
            and r.enabled
            and r.governance_status in _AVAILABLE_STATUSES
            and policy.check_sensitivity_allowed(ctx, r.sensitivity.value)
        )
        items.append({
            "source_id": r.id,
            "pyrus_form_or_list_id": r.pyrus_source_id,
            "source_name": r.name,
            "source_type": r.source_type.value,
            "business_domain": r.business_domain,
            "business_process": t.business_process if t else None,
            "governance_status": r.governance_status.value,
            "enabled": r.enabled,
            "available_to_user": available_to_user,
            "sensitivity": r.sensitivity.value,
            "task_count": t.task_count if t else 0,
            "active_count": t.active_count if t else 0,
            "archived_count": t.archived_count if t else 0,
            "overdue_count": t.overdue_count if t else 0,
            "last_activity_at": _iso(t.last_activity_at) if t else None,
            "last_sync_at": _iso(last_sync.get(r.id)),
            "sync_completeness": None,  # не вычислено на этом этапе — честный пробел, не догадка
            "field_mapping_completeness": None,  # не вычислено на этом этапе — честный пробел, не догадка
            "document_count": doc_counts.get(r.id, 0),
            "exclusion_reason": _exclusion_reason(r.governance_status),
        })

    return {"items": items, "total": total, "limit": limit, "offset": offset}


def get_source_details_tool(db: Session, ctx: policy.AuthorizationContext, *, source_id: int) -> dict[str, Any] | None:
    source = db.get(PyrusSource, source_id)
    if source is None:
        return None

    fields = db.execute(
        select(FieldMapping).where(FieldMapping.source_id == source_id).order_by(FieldMapping.pyrus_field_id)
    ).scalars().all()

    stats = _task_stats_by_source(db, [source_id]).get(source_id)
    recent_syncs = db.execute(
        select(SyncRun)
        .where(SyncRun.source_id == source_id)
        .order_by(SyncRun.started_at.desc())
        .limit(5)
    ).scalars().all()

    limitations: list[str] = []
    if not fields:
        limitations.append("Нет ни одного field_mapping — поля формы не сопоставлены с canonical-схемой.")
    unreviewed = sum(1 for f in fields if f.review_status == "auto_detected")
    if unreviewed:
        limitations.append(f"{unreviewed} из {len(fields)} field mappings — auto_detected, не подтверждены вручную.")
    if stats is None:
        limitations.append("Нет ни одной задачи в task_facts для этого источника.")
    reason = _exclusion_reason(source.governance_status)
    if reason:
        limitations.append(reason)

    return {
        "source_id": source.id,
        "pyrus_form_or_list_id": source.pyrus_source_id,
        "source_name": source.name,
        "source_type": source.source_type.value,
        "business_domain": source.business_domain,
        "business_process": stats.business_process if stats else None,
        "governance_status": source.governance_status.value,
        "enabled": source.enabled,
        "available_to_user": (
            policy.check_source_allowed(ctx, source.id)
            and source.enabled
            and source.governance_status in _AVAILABLE_STATUSES
            and policy.check_sensitivity_allowed(ctx, source.sensitivity.value)
        ),
        "sensitivity": source.sensitivity.value,
        "chat_visible_legacy": source.chat_visible,
        "task_count": stats.task_count if stats else 0,
        "active_count": stats.active_count if stats else 0,
        "archived_count": stats.archived_count if stats else 0,
        "overdue_count": stats.overdue_count if stats else 0,
        "last_activity_at": _iso(stats.last_activity_at) if stats else None,
        "avg_data_quality_score": float(stats.avg_quality) if stats and stats.avg_quality is not None else None,
        "document_count": _doc_counts_by_source(db, [source_id]).get(source_id, 0),
        "field_mappings": [
            {
                "pyrus_field_id": f.pyrus_field_id,
                "pyrus_field_name": f.pyrus_field_name,
                "pyrus_field_type": f.pyrus_field_type,
                "canonical_field": f.canonical_field,
                "review_status": f.review_status,
                "mapping_version": f.mapping_version,
            }
            for f in fields
        ],
        "recent_syncs": [
            {
                "sync_type": s.sync_type.value if s.sync_type else None,
                "status": s.status.value if s.status else None,
                "started_at": _iso(s.started_at),
                "finished_at": _iso(s.finished_at),
                "received_count": s.received_count,
                "created_count": s.created_count,
                "updated_count": s.updated_count,
                "error_count": s.error_count,
                "error": s.error,
            }
            for s in recent_syncs
        ],
        "last_discovered_at": _iso(source.last_discovered_at),
        "exclusion_reason": reason,
        "limitations": limitations,
    }
