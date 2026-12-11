"""Этап G5B/G5C/G6.4, раздел 20/1: API v2 — read-only управленческая/
финансовая аналитика поверх canonical-слоя. НЕ подключён к MCP v1.

Этап G6.4, раздел 1 ('ЕДИНАЯ АВТОРИЗАЦИЯ API V2 И MCP V2'): API v2
использует ТОТ ЖЕ AuthorizationContext/policy service, что и MCP v2
(app/services/auth/policy.py, app/services/auth/http_auth.py) —
X-Role/query/body/synthetic identity полностью убраны из production-пути.
Identity получается ТОЛЬКО из проверенного Auth0 Bearer access token
(тот же resolve_context_from_bearer_token, что использует MCP v2).
Без identity — 401. С identity без разрешения — 403 (единое safe-
сообщение, раздел 5 Этапа G6.3). Инструменты (tool_name) используют ТЕ ЖЕ
имена, что MCP v2 tools, — одно invite.allowed_tools работает на обоих
контурах."""

import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.dependencies import db_session_dependency
from app.core.config import Settings, get_settings
from app.services.auth import policy
from app.services.auth.auth0_validator import Auth0InsufficientScopeError
from app.services.auth.http_auth import resolve_context_from_bearer_token
from app.services.auth.policy import AuthorizationContext
from app.services.canonical.attention_required import get_attention_required
from app.services.canonical.compare_periods import compare_last_n_days, compare_periods
from app.services.canonical.dataset_builder import (
    DATASET_SCHEMAS,
    DatasetBuilderError,
    DatasetFilter,
    DatasetRequest,
    build_dataset,
    render_csv,
    render_xlsx,
)
from app.services.canonical.executive import get_executive_overview
from app.services.canonical.lineage import LineageError, get_fact_lineage
from app.services.canonical.marts import (
    NAMED_MART_DOMAINS,
    get_counterparties_overview,
    get_data_quality_overview,
    get_domain_overview,
    get_financial_overview,
    get_open_tasks,
    get_outstanding_payments,
    get_overdue_tasks,
)
from app.services.canonical.metric_lineage import (
    MetricLineageError,
    decode_metric_id,
    get_metric_lineage,
)

router = APIRouter(prefix="/api/v2", tags=["business-v2"])

_SENSITIVE_DATASET_DOMAINS = {"financial", "counterparties"}


def _error(status_code: int, message: str) -> HTTPException:
    """Раздел 20: unified error format — переиспользует общий обработчик
    app/main.py::_http_exception_handler (тот же {"error": {code, message,
    request_id}}, что и /api/v1/*), не изобретает отдельный формат."""
    return HTTPException(status_code=status_code, detail=message)


def get_v2_context(
    db: Annotated[Session, Depends(db_session_dependency)],
    settings: Annotated[Settings, Depends(get_settings)],
    authorization: Annotated[str | None, Header()] = None,
) -> AuthorizationContext:
    """Раздел 1 Этапа G6.4: единственный путь identity для API v2 —
    проверенный Auth0 Bearer access token (та же функция, что MCP v2
    использует для своего транспорта). Без токена/невалидный/
    auth_provider!=auth0 -> 401. Валидный токен без достаточного scope ->
    403 (раздел 11 Этапа G6.2)."""
    token = authorization.removeprefix("Bearer ").strip() if authorization and authorization.startswith("Bearer ") else None
    try:
        ctx = resolve_context_from_bearer_token(db, token, settings=settings)
    except Auth0InsufficientScopeError as exc:
        raise HTTPException(status_code=403, detail=policy.SAFE_DENIAL_MESSAGE) from exc
    if ctx.identity_id is None:
        raise HTTPException(status_code=401, detail="Требуется аутентификация (Auth0 access token)")
    return ctx


def _authorize(
    db: Session, ctx: AuthorizationContext, tool_name: str, *,
    domain: str | None = None, source_id: int | None = None,
    requires_financial: bool = False, requires_document: bool = False,
) -> None:
    try:
        policy.authorize_with_context(
            db, ctx, tool_name=tool_name, domain=domain, source_id=source_id,
            requires_financial=requires_financial, requires_document=requires_document,
        )
    except policy.AccessDenied as exc:
        raise _error(403, exc.message) from exc


@router.get("/executive/overview", operation_id="getExecutiveOverview")
def executive_overview(
    db: Annotated[Session, Depends(db_session_dependency)],
    ctx: Annotated[AuthorizationContext, Depends(get_v2_context)],
    period_start: datetime.datetime | None = None,
    period_end: datetime.datetime | None = None,
) -> dict[str, Any]:
    _authorize(db, ctx, "get_company_overview")
    overview = get_executive_overview(
        db, period_start=period_start, period_end=period_end,
        role=ctx.role, external_identity_id=ctx.identity_id,
    )
    # Раздел 4 Этапа G6.5: те же диагностические поля, что MCP v2's
    # get_company_overview_tool (business_tools.MCP_V2_TOOLSET_VERSION) —
    # единый источник констант, не дублируется здесь заново.
    from app.integrations.mcp_v2.business_tools import _diagnostics_block

    overview["diagnostics"] = _diagnostics_block(db, role=ctx.role, external_identity_id=ctx.identity_id)
    return overview


@router.get("/domains", operation_id="listBusinessDomains")
def list_domains(
    db: Annotated[Session, Depends(db_session_dependency)],
    ctx: Annotated[AuthorizationContext, Depends(get_v2_context)],
) -> dict[str, Any]:
    _authorize(db, ctx, "get_domain_overview")
    # Раздел 2 Этапа G6.4: ctx.allowed_domains уже разрешён (policy.py,
    # хранит ИМЕНА доменов) — фильтруем по имени напрямую, БЕЗ повторного
    # похода в БД через role/identity_id (это дублировало бы резолвинг и
    # могло разойтись с уже принятым authorize-решением выше).
    domain_params: dict[str, Any]
    if ctx.allowed_domains == policy.ALL:
        domain_condition, domain_params = "1=1", {}
    elif not ctx.allowed_domains:
        domain_condition, domain_params = "1=0", {}
    else:
        domain_condition = "name = ANY(:_allowed_domain_names)"
        domain_params = {"_allowed_domain_names": sorted(ctx.allowed_domains)}
    rows = db.execute(
        text(f"SELECT name, source_count FROM business_domains WHERE {domain_condition} ORDER BY name"),
        domain_params,
    ).mappings().all()
    return {
        "domains": [dict(r) for r in rows],
        "named_marts": sorted(NAMED_MART_DOMAINS.keys()),
    }


@router.get("/open-tasks", operation_id="getOpenTasks")
def open_tasks(
    db: Annotated[Session, Depends(db_session_dependency)],
    ctx: Annotated[AuthorizationContext, Depends(get_v2_context)],
    domain: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
) -> dict[str, Any]:
    """Раздел 20: factual Pyrus status (task_facts.is_open), НЕ AI-статус.
    Раздел 2 Этапа G6.4: role/identity_id прокинуты в get_open_tasks для
    SQL-layer source filtering (та же query, что использует MCP v2)."""
    _authorize(db, ctx, "get_open_tasks", domain=domain)
    return get_open_tasks(db, domain=domain, limit=limit, role=ctx.role, external_identity_id=ctx.identity_id)


@router.get("/overdue-tasks", operation_id="getOverdueTasks")
def overdue_tasks(
    db: Annotated[Session, Depends(db_session_dependency)],
    ctx: Annotated[AuthorizationContext, Depends(get_v2_context)],
    domain: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
) -> dict[str, Any]:
    _authorize(db, ctx, "get_overdue_tasks", domain=domain)
    return get_overdue_tasks(db, domain=domain, limit=limit, role=ctx.role, external_identity_id=ctx.identity_id)


@router.get("/finance/outstanding", operation_id="getFinanceOutstanding")
def finance_outstanding(
    db: Annotated[Session, Depends(db_session_dependency)],
    ctx: Annotated[AuthorizationContext, Depends(get_v2_context)],
) -> dict[str, Any]:
    _authorize(db, ctx, "get_outstanding_payments", requires_financial=True)
    return get_outstanding_payments(db)


@router.get("/metrics/{metric_id}/lineage", operation_id="getMetricLineage")
def metric_lineage(
    metric_id: str,
    db: Annotated[Session, Depends(db_session_dependency)],
    ctx: Annotated[AuthorizationContext, Depends(get_v2_context)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    source_id: int | None = None,
    fact_type: str | None = None,
    provenance_status: str | None = None,
) -> dict[str, Any]:
    """Раздел 4: lineage АГРЕГИРОВАННОГО показателя (metric → mart row →
    canonical/financial facts → task/document → source → field/cell)."""
    try:
        decoded = decode_metric_id(metric_id)
    except MetricLineageError as exc:
        raise _error(404, str(exc)) from exc
    _authorize(
        db, ctx, "get_metric_lineage",
        requires_financial=decoded.get("metric_type") == "financial_sum",
    )
    try:
        return get_metric_lineage(
            db, metric_id, limit=limit, offset=offset, source_id=source_id,
            fact_type=fact_type, provenance_status=provenance_status,
            role=ctx.role, external_identity_id=ctx.identity_id,
        )
    except MetricLineageError as exc:
        raise _error(404, str(exc)) from exc


@router.get("/domains/{domain}/overview", operation_id="getDomainOverview")
def domain_overview(
    domain: str,
    db: Annotated[Session, Depends(db_session_dependency)],
    ctx: Annotated[AuthorizationContext, Depends(get_v2_context)],
    period_start: datetime.datetime | None = None,
    period_end: datetime.datetime | None = None,
) -> dict[str, Any]:
    """domain — либо реальное имя business_domain, либо имя одной из 6
    именованных витрин (раздел 13) — они охватывают несколько доменов."""
    _authorize(db, ctx, "get_domain_overview", domain=domain)
    if domain in NAMED_MART_DOMAINS:
        domain_names = NAMED_MART_DOMAINS[domain]
    else:
        exists = db.execute(
            text("SELECT 1 FROM business_domains WHERE name = :name"), {"name": domain}
        ).first()
        if not exists:
            raise _error(404, f"домен или витрина '{domain}' не найдены")
        domain_names = [domain]
    return get_domain_overview(
        db, domain_names, period_start=period_start, period_end=period_end,
        role=ctx.role, external_identity_id=ctx.identity_id,
    )


@router.get("/attention-required", operation_id="getAttentionRequired")
def attention_required(
    db: Annotated[Session, Depends(db_session_dependency)],
    ctx: Annotated[AuthorizationContext, Depends(get_v2_context)],
    limit_per_reason: Annotated[int, Query(ge=1, le=200)] = 20,
) -> dict[str, Any]:
    _authorize(db, ctx, "get_attention_required")
    return get_attention_required(
        db, limit_per_reason=limit_per_reason, role=ctx.role, external_identity_id=ctx.identity_id,
    )


@router.get("/compare-periods", operation_id="comparePeriods")
def compare_periods_endpoint(
    db: Annotated[Session, Depends(db_session_dependency)],
    ctx: Annotated[AuthorizationContext, Depends(get_v2_context)],
    last_n_days: int | None = None,
    period_a_start: datetime.datetime | None = None,
    period_a_end: datetime.datetime | None = None,
    period_b_start: datetime.datetime | None = None,
    period_b_end: datetime.datetime | None = None,
) -> dict[str, Any]:
    _authorize(db, ctx, "compare_periods")
    if last_n_days is not None:
        return compare_last_n_days(db, n=last_n_days, role=ctx.role, external_identity_id=ctx.identity_id)
    if not all([period_a_start, period_a_end, period_b_start, period_b_end]):
        raise _error(
            400, "укажите last_n_days ИЛИ все четыре: period_a_start/period_a_end/period_b_start/period_b_end",
        )
    assert period_a_start and period_a_end and period_b_start and period_b_end
    return compare_periods(
        db, period_a_start=period_a_start, period_a_end=period_a_end,
        period_b_start=period_b_start, period_b_end=period_b_end,
        role=ctx.role, external_identity_id=ctx.identity_id,
    )


@router.get("/data-quality", operation_id="getDataQualityOverviewV2")
def data_quality(
    db: Annotated[Session, Depends(db_session_dependency)],
    ctx: Annotated[AuthorizationContext, Depends(get_v2_context)],
) -> dict[str, Any]:
    _authorize(db, ctx, "get_data_quality")
    return get_data_quality_overview(db, role=ctx.role, external_identity_id=ctx.identity_id)


@router.get("/finance/overview", operation_id="getFinanceOverview")
def finance_overview(
    db: Annotated[Session, Depends(db_session_dependency)],
    ctx: Annotated[AuthorizationContext, Depends(get_v2_context)],
) -> dict[str, Any]:
    """Раздел 20/22: ТОЛЬКО reconciled-факты (раздел 10 — сейчас
    reconciliation_status='not_applicable' для единственного реального
    источника pyrus_field, честно помечено, не 'reconciled'). Раздел 2
    Этапа G6.4: единая реализация с MCP v2 (marts.get_financial_overview),
    без дублирования SQL, source-level фильтрация ДО агрегации."""
    _authorize(db, ctx, "get_financial_overview", requires_financial=True)
    return get_financial_overview(db, role=ctx.role, external_identity_id=ctx.identity_id)


@router.get("/counterparties", operation_id="listCounterpartiesV2")
def counterparties(
    db: Annotated[Session, Depends(db_session_dependency)],
    ctx: Annotated[AuthorizationContext, Depends(get_v2_context)],
    match_status: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    _authorize(db, ctx, "get_counterparty_overview", requires_financial=True)
    conditions = ["1=1"]
    params: dict[str, object] = {"limit": limit, "offset": offset}
    if match_status:
        conditions.append("match_status = :match_status")
        params["match_status"] = match_status
    where = " AND ".join(conditions)
    rows = db.execute(
        text(
            f"""
            SELECT id, inn, kpp, raw_name, canonical_name, match_status, occurrences
            FROM counterparties WHERE {where}
            ORDER BY occurrences DESC LIMIT :limit OFFSET :offset
            """
        ),
        params,
    ).mappings().all()
    return {
        "summary": get_counterparties_overview(db),
        "items": [dict(r) for r in rows],
        "limit": limit,
        "offset": offset,
    }


@router.get("/lineage/{entity_type}/{entity_id}", operation_id="getFactLineage")
def lineage(
    entity_type: str,
    entity_id: int,
    db: Annotated[Session, Depends(db_session_dependency)],
    ctx: Annotated[AuthorizationContext, Depends(get_v2_context)],
) -> dict[str, Any]:
    """entity_type: financial_fact|legal_entity|department|counterparty
    (раздел 26 — честный пробел: lineage АГРЕГИРОВАННОГО показателя витрины
    не построен в этой волне, только для отдельного факта)."""
    _authorize(
        db, ctx, "get_fact_lineage",
        requires_financial=entity_type in ("financial_fact", "counterparty"),
    )
    try:
        return get_fact_lineage(db, entity_type=entity_type, entity_id=entity_id)
    except LineageError as exc:
        raise _error(404, str(exc)) from exc


class DatasetFilterIn(BaseModel):
    field: str
    operator: str
    value: Any


class DatasetBuildRequest(BaseModel):
    domain: str
    fields: list[str] = []
    filters: list[DatasetFilterIn] = []
    period_start: datetime.datetime | None = None
    period_end: datetime.datetime | None = None
    group_by: list[str] = []
    aggregations: list[list[str]] = []  # [[aggregation, field], ...] — JSON-friendly, не tuple
    sort_field: str | None = None
    sort_desc: bool = False
    limit: int = 100
    format: str = "json"


@router.post("/datasets/build", operation_id="buildDataset", response_model=None)
def datasets_build(
    body: DatasetBuildRequest,
    db: Annotated[Session, Depends(db_session_dependency)],
    ctx: Annotated[AuthorizationContext, Depends(get_v2_context)],
) -> dict[str, Any] | Response:
    """Раздел 15/19: безопасный dataset builder — только whitelisted поля
    (см. app/services/canonical/dataset_builder.py::DATASET_SCHEMAS), без
    сырого SQL.

    Раздел 2 Этапа G6.4 (исправление): domain= НЕ передаётся в _authorize —
    body.domain это ключ dataset SCHEMA ("tasks"/"financial"/...), НЕ имя
    business domain (ctx.allowed_domains хранит имена доменов вроде "IT
    support"). Раньше "tasks" сравнивался с именами доменов и НИКОГДА не
    совпадал бы ни для одного приглашённого пользователя (кроме owner,
    где allowed_domains=ALL маскировал баг) — build_dataset был бы
    structурально недоступен любому non-owner. Реальная domain/source
    изоляция — на уровне строк внутри build_dataset() (см.
    dataset_builder._DOMAIN_SOURCE_COLUMN), не на уровне имени схемы."""
    _authorize(
        db, ctx, "build_dataset",
        requires_financial=body.domain in _SENSITIVE_DATASET_DOMAINS,
    )
    try:
        aggregations = [(a[0], a[1]) for a in body.aggregations]
        request = DatasetRequest(
            domain=body.domain, fields=body.fields,
            filters=[DatasetFilter(f.field, f.operator, f.value) for f in body.filters],
            period_start=body.period_start, period_end=body.period_end,
            group_by=body.group_by, aggregations=aggregations,
            sort_field=body.sort_field, sort_desc=body.sort_desc,
            limit=body.limit, format=body.format,
        )
        dataset = build_dataset(db, request, role=ctx.role, external_identity_id=ctx.identity_id)
    except DatasetBuilderError as exc:
        raise _error(400, str(exc)) from exc

    if body.format == "csv":
        return Response(content=render_csv(dataset), media_type="text/csv")
    if body.format == "xlsx":
        return Response(
            content=render_xlsx(dataset),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    return dataset


@router.get("/datasets/schemas", operation_id="listDatasetSchemas")
def datasets_schemas(
    db: Annotated[Session, Depends(db_session_dependency)],
    ctx: Annotated[AuthorizationContext, Depends(get_v2_context)],
) -> dict[str, Any]:
    """Раздел 19: схема registry — какие домены/поля доступны dataset
    builder'у (для клиента, чтобы не угадывать имена полей). Не отдаёт
    данные — только метаданные, но всё равно требует identity (раздел 1)."""
    _authorize(db, ctx, "build_dataset")
    return {
        domain: {
            "description": schema["description"],
            "fields": sorted(schema["fields"]),
            "numeric_fields": sorted(schema["numeric_fields"]),
        }
        for domain, schema in DATASET_SCHEMAS.items()
    }
