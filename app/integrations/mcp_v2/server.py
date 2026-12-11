"""MCP v2-сервер — раздел G4H/G5C/G6.1/G6.2/G6.3. Отдельный сервис `mcp_v2`
в docker-compose.yml, loopback-only, по умолчанию ВЫКЛЮЧЕН
(`ENABLE_MCP_V2=false`) и НЕ подключён к существующему Secure MCP Tunnel
v1.

Документные инструменты (G4H): search_documents, fetch_document,
get_document_fragments, get_document_table, search_knowledge_base,
fetch_knowledge_article — см. app/integrations/mcp_v2/tools.py про правило
видимости (access_policy / document_chat_visible).

Бизнес-инструменты (G5C, раздел 19): get_company_overview,
get_domain_overview, get_attention_required, compare_periods,
get_open_tasks, get_overdue_tasks, get_repeated_problems, get_workload,
get_financial_overview, get_outstanding_payments, get_counterparty_overview,
get_data_quality, build_dataset, get_metric_lineage — см. app/integrations/
mcp_v2/business_tools.py.

Инструменты каталога источников (G6.6, раздел 3-4): get_connection_info,
list_available_sources, get_source_details — см. app/integrations/mcp_v2/
catalog_tools.py. get_connection_info — единственный tool, гарантированно
несущий backend/version/scope fingerprint (раздел 1 Этапа G6.5 показал,
что полагаться на get_company_overview как единственный diagnostic tool
недостаточно).

Раздел 12/16 Этапа G6.1: role-gated инструменты НЕ принимают `role` как
tool input. Роль/identity читаются ТОЛЬКО из
app.integrations.mcp_v2.context (ContextVar, устанавливаемый OAuth-aware
middleware — app/integrations/mcp_v2/security_v2.py).

Этап G6.3, раздел 3: КАЖДЫЙ из 20 tools вызывает
app.services.auth.policy.authorize_tool(...) ДО любого SQL-запроса за
данными — единая точка входа: tool allowed → domain allowed → source
allowed → financial/document access allowed. AccessDenied → единое safe
denial сообщение (раздел 5), НЕ раскрывающее причину/существование
скрытых данных."""

from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from sqlalchemy.orm import Session

from app.db.session import SessionLocal
from app.integrations.mcp_v2 import business_tools, catalog_tools, task_tools, tools
from app.integrations.mcp_v2.context import (
    get_current_api_key_context,
    get_current_identity_id,
    get_current_role,
)
from app.integrations.mcp_v2.schemas import (
    FetchDocumentOutput,
    FetchKnowledgeArticleOutput,
    GetDocumentFragmentsOutput,
    GetDocumentTableOutput,
    SearchDocumentsOutput,
    SearchKnowledgeBaseOutput,
)
from app.services import participants as participants_service
from app.services import sweeps as sweeps_service
from app.services.auth import policy

mcp = FastMCP(
    name="Pyrus AI Hub v2 — Business Control",
    instructions=(
        "Read-only управленческий доступ к синхронизированным данным Pyrus. "
        "Всегда вызывай get_connection_info первым при любом техническом "
        "вопросе о версии/охвате/источниках — не полагайся на diagnostics-поля "
        "внутри get_company_overview как на единственный источник. "
        "Документные инструменты работают только с документами, которым "
        "владелец явно назначил access_policy, и статьями Базы знаний с "
        "document_chat_visible=true — по умолчанию оба условия ложны. "
        "Бизнес-инструменты читают уже посчитанный canonical-слой (Этап G5), "
        "не запускают новый OpenAI-анализ и не изменяют данные."
    ),
    streamable_http_path="/mcp",
    stateless_http=True,
)

_READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
_DENIAL: dict[str, Any] = {"error": "access_denied", "detail": policy.SAFE_DENIAL_MESSAGE}


def _authorize(
    db: Session, tool_name: str, *, domain: str | None = None, source_id: int | None = None,
    requires_financial: bool = False, requires_document: bool = False,
) -> policy.AuthorizationContext:
    # Этап G6.7, раздел 7: MCP_V2_AUTH_MODE=api_key/hybrid уже построил
    # полный AuthorizationContext в middleware (security_v2.py) — здесь
    # используем его напрямую (authorize_with_context), НЕ пересобираем
    # из role/identity_id заново (у api_key нет identity_id/invite-записи,
    # build_context() дал бы default-deny). OAuth-путь не меняется.
    # GATE E.4C, раздел 13: отказ обязан попасть в журнал КАК отказ.
    # Без этого запись о запрещённом вызове выглядела как разрешённая
    # (allowed=true, status=ok) — журнал сообщал бы обратное тому, что
    # произошло, и был бы хуже, чем его отсутствие.
    from app.integrations.mcp_v2 import tool_audit

    try:
        api_key_ctx = get_current_api_key_context()
        if api_key_ctx is not None:
            return policy.authorize_with_context(
                db, api_key_ctx, tool_name=tool_name, domain=domain, source_id=source_id,
                requires_financial=requires_financial, requires_document=requires_document,
            )
        return policy.authorize_tool(
            db,
            role=get_current_role(),
            identity_id=get_current_identity_id(),
            tool_name=tool_name,
            domain=domain,
            source_id=source_id,
            requires_financial=requires_financial,
            requires_document=requires_document,
        )
    except policy.AccessDenied as exc:
        tool_audit.record_tool_metrics(allowed=False, denial_reason=type(exc).__name__)
        tool_audit.write_denial_audit(
            tool_name=tool_name, capability=tool_name, reason=type(exc).__name__
        )
        raise


# Раздел 3 Этапа G6.6: полный список зарегистрированных tool-имён для
# available_tool_count в get_connection_info (не вычисляется через
# reflection FastMCP-реестра — тот наполняется декораторами ниже по файлу,
# т.е. ещё не существует в момент объявления _authorize/TOOL_NAMES).
TOOL_NAMES = frozenset({
    "search_documents", "fetch_document", "fetch_document_file",
    "search_participant_activity", "get_sync_coverage",
    "get_document_fragments", "get_document_table",
    "search_knowledge_base", "fetch_knowledge_article",
    "get_company_overview", "get_domain_overview", "get_attention_required", "compare_periods",
    "get_open_tasks", "get_overdue_tasks", "get_repeated_problems", "get_workload",
    "get_financial_overview", "get_outstanding_payments", "get_counterparty_overview",
    "get_data_quality", "build_dataset", "get_metric_lineage",
    "get_connection_info", "list_available_sources", "get_source_details",
    "search_tasks", "get_task_details", "get_task_timeline", "get_payment_calendar",
    "get_pipeline_status", "get_payment_register", "get_financial_overview_v2",
    "resolve_counterparty", "get_coverage_manifest", "export_dataset",
    # GATE E.4D: доказательные инструменты.
    "compare_payment_tasks", "find_similar_payments", "get_task_evidence",
    "get_hr_funnel", "get_headcount", "get_payroll_coverage",
    # GATE E.4D.1C.3: универсальный доступ к сырым полям и схеме формы.
    "query_raw_fields", "describe_form_schema",
    "get_employee_register", "get_headcount_truth",
    "get_source_access_report", "get_pipeline_state",
    "export_source_access_report",
    # GATE E.4D.1D: единственный вход управленческого анализа.
    "analyze_owner_question",
    # Sprint 1, раздел 7: что было, что стало, кто и когда.
    "get_task_audit_trail",
    # release candidate 2: массовые изменения после согласования и сверка слоёв.
    "get_material_changes",
    "get_raw_canonical_consistency",
})


@mcp.tool(
    name="get_pipeline_status",
    description=(
        "Состояние обработки документов: сколько всего вложений, сколько дошло до "
        "терминального статуса, сколько осталось, скорость за 1/6/24 часа, ETA, доля "
        "ошибок, чекпойнт D0/D10/D50/D100. Используй при вопросах 'как идёт обработка', "
        "'сколько ещё осталось', 'когда закончится', 'почему документов не видно'. "
        "Стадии vision/embeddings/summarization пока не построены — у них "
        "stages_implemented=false, и ноль там означает отсутствие стадии, а не простой."
    ),
    annotations=_READ_ONLY,
)
def get_pipeline_status() -> dict[str, Any]:
    from app.services.documents.pipeline_status import get_pipeline_status as _status

    db = SessionLocal()
    try:
        _authorize(db, "get_pipeline_status")
        return _status(db)
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_connection_info",
    description=(
        "Техническая идентификация подключения: backend, версия сборки, toolset_version, "
        "discovered/enabled/available источники, домены, инструменты, последняя успешная/неудачная синхронизация. "
        "Используй ПЕРВЫМ при любом вопросе 'какая версия', 'какой backend', 'сколько источников подключено'."
    ),
    annotations=_READ_ONLY,
)
def get_connection_info() -> dict[str, Any]:
    db = SessionLocal()
    try:
        ctx = _authorize(db, "get_connection_info")
        return catalog_tools.get_connection_info_tool(db, ctx, total_tool_count=len(TOOL_NAMES))
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="list_available_sources",
    description=(
        "Список всех источников Pyrus (не агрегировано по доменам) с governance_status, task/document count, "
        "причиной исключения. Используй при 'покажи источники', 'какие источники подключены/исключены'."
    ),
    annotations=_READ_ONLY,
)
def list_available_sources(
    domain: str | None = None,
    status: str | None = None,
    enabled: bool | None = None,
    search: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    db = SessionLocal()
    try:
        ctx = _authorize(db, "list_available_sources", domain=domain)
        return catalog_tools.list_available_sources_tool(
            db, ctx, domain=domain, status=status, enabled=enabled, search=search, limit=limit, offset=offset,
        )
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_source_details",
    description=(
        "Детали одного источника: структура полей формы, реальные field mappings, статистика задач, "
        "последние синхронизации, известные ограничения. Используй при уточнении по конкретному источнику."
    ),
    annotations=_READ_ONLY,
)
def get_source_details(source_id: int) -> dict[str, Any] | None:
    db = SessionLocal()
    try:
        ctx = _authorize(db, "get_source_details", source_id=source_id)
        return catalog_tools.get_source_details_tool(db, ctx, source_id=source_id)
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="search_tasks",
    description=(
        "Универсальный поиск задач: по тексту (процесс/сервис/категория/инициатор/ответственный), домену, "
        "источнику, статусу (open/overdue/archived), датам, контрагенту/ИНН, юрлицу, сумме, валюте. "
        "ВАЖНО: query ищет ТОЛЬКО по содержимому задачи (business_process/service/...), НЕ по названию "
        "источника/формы — для 'покажи задачи процесса X' сначала используй list_available_sources или "
        "get_source_details, чтобы найти source_id/имя, затем передай его через source_ids/source_names. "
        "Если query случайно совпадёт с именем источника и текстовый поиск даст 0 — tool сам попробует "
        "интерпретировать query как имя источника и сообщит об этом в resolved_via_source_name. "
        "Архивные задачи НЕ исключаются по умолчанию — is_archived=true/false фильтрует явно, "
        "не задан — показываются оба статуса. Пустой результат всегда содержит active_count/archived_count/"
        "exclusion_reason, а не просто пустой список. "
        "Используй при 'найди задачу/задачи', НЕ используй title-only поиск через build_dataset."
    ),
    annotations=_READ_ONLY,
)
def search_tasks(
    query: str | None = None,
    task_id: int | None = None,
    source_ids: list[int] | None = None,
    source_names: list[str] | None = None,
    domains: list[str] | None = None,
    status: str | None = None,
    is_open: bool | None = None,
    is_overdue: bool | None = None,
    is_archived: bool | None = None,
    create_date_from: str | None = None,
    create_date_to: str | None = None,
    due_date_from: str | None = None,
    due_date_to: str | None = None,
    close_date_from: str | None = None,
    close_date_to: str | None = None,
    initiator: str | None = None,
    responsible: str | None = None,
    counterparty: str | None = None,
    counterparty_inn: str | None = None,
    legal_entity: str | None = None,
    amount_min: float | None = None,
    amount_max: float | None = None,
    currency: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    db = SessionLocal()
    try:
        ctx = _authorize(db, "search_tasks")
        return task_tools.search_tasks_tool(
            db, ctx,
            query=query, task_id=task_id, source_ids=source_ids, source_names=source_names, domains=domains,
            status=status, is_open=is_open, is_overdue=is_overdue, is_archived=is_archived,
            create_date_from=create_date_from, create_date_to=create_date_to,
            due_date_from=due_date_from, due_date_to=due_date_to,
            close_date_from=close_date_from, close_date_to=close_date_to,
            initiator=initiator, responsible=responsible,
            counterparty=counterparty, counterparty_inn=counterparty_inn, legal_entity=legal_entity,
            amount_min=amount_min, amount_max=amount_max, currency=currency,
            limit=limit, offset=offset,
        )
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_task_details",
    description=(
        "Полная карточка задачи по task_id (номер Pyrus): статус, даты, инициатор/ответственный, "
        "история согласований/переназначений, финансовые факты (сумма/валюта/контрагент/юрлицо), "
        "ссылка на Pyrus, известные ограничения данных. Используй при 'кто согласовал', 'покажи задачу', "
        "'на каком этапе'."
    ),
    annotations=_READ_ONLY,
)
def get_task_details(task_id: int) -> dict[str, Any] | None:
    db = SessionLocal()
    try:
        ctx = _authorize(db, "get_task_details")
        return task_tools.get_task_details_tool(db, ctx, task_id=task_id)
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_task_timeline",
    description=(
        "Полная хронология задачи по task_id: ВСЕ события (комментарии, согласования, переназначения, "
        "изменения полей, добавление подписчиков, системные события) одним хронологическим потоком, "
        "с автором (имя/email/должность) и временем каждого. В отличие от get_task_details (только "
        "approval/reassignment/status), здесь полный состав событий, включая field_update/comment/"
        "subscribers_added. Используй при 'полная история задачи', 'кто и когда что менял'."
    ),
    annotations=_READ_ONLY,
)
def get_task_timeline(
    task_id: int,
    event_types: list[str] | None = None,
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any] | None:
    db = SessionLocal()
    try:
        ctx = _authorize(db, "get_task_timeline")
        return task_tools.get_task_timeline_tool(
            db, ctx, task_id=task_id, event_types=event_types, limit=limit, offset=offset,
        )
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(name="search_documents", description="Полнотекстовый поиск по документам с назначенной access_policy.", annotations=_READ_ONLY)
def search_documents(query: str, limit: int = 20) -> SearchDocumentsOutput | dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "search_documents", requires_document=True)
        return tools.search_documents_tool(
            db, query, limit=limit, role=get_current_role(), external_identity_id=get_current_identity_id()
        )
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(name="fetch_document", description="Безопасные метаданные одного документа по его ID.", annotations=_READ_ONLY)
def fetch_document(document_id: int) -> FetchDocumentOutput | dict[str, Any] | None:
    db = SessionLocal()
    try:
        _authorize(db, "fetch_document", requires_document=True)
        return tools.fetch_document_tool(
            db, document_id, role=get_current_role(), external_identity_id=get_current_identity_id()
        )
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(name="fetch_document_file", description="Временная одноразовая ссылка на сам файл вложения по document_id: оригинал счёта, акта или договора, а не только его текст.", annotations=_READ_ONLY)
def fetch_document_file(document_id: int) -> dict[str, Any] | None:
    db = SessionLocal()
    try:
        _authorize(db, "fetch_document_file", requires_document=True)
        key_id, key_label = business_tools._current_key_identity()
        return tools.fetch_document_file_tool(
            db, document_id, role=get_current_role(),
            external_identity_id=get_current_identity_id(),
            owner_identity=key_label or "mcp_v2", owner_key_id=key_id,
        )
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(name="get_document_fragments", description="Структурные фрагменты документа (страницы/параграфы/слайды) с provenance.", annotations=_READ_ONLY)
def get_document_fragments(document_id: int, limit: int = 50) -> GetDocumentFragmentsOutput | dict[str, Any] | None:
    db = SessionLocal()
    try:
        _authorize(db, "get_document_fragments", requires_document=True)
        return tools.get_document_fragments_tool(
            db, document_id, limit=limit, role=get_current_role(), external_identity_id=get_current_identity_id()
        )
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(name="get_document_table", description="Одна таблица/лист документа (ячейки), кроме скрытых листов.", annotations=_READ_ONLY)
def get_document_table(document_id: int, table_index: int) -> GetDocumentTableOutput | dict[str, Any] | None:
    db = SessionLocal()
    try:
        _authorize(db, "get_document_table", requires_document=True)
        return tools.get_document_table_tool(
            db, document_id, table_index, role=get_current_role(), external_identity_id=get_current_identity_id()
        )
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(name="search_knowledge_base", description="Поиск по статьям Базы знаний с document_chat_visible=true.", annotations=_READ_ONLY)
def search_knowledge_base(query: str, limit: int = 10) -> SearchKnowledgeBaseOutput | dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "search_knowledge_base", requires_document=True)
        return tools.search_knowledge_base_tool(db, query, limit=limit)
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(name="fetch_knowledge_article", description="Полный текст одной статьи Базы знаний (если document_chat_visible=true).", annotations=_READ_ONLY)
def fetch_knowledge_article(article_id: int) -> FetchKnowledgeArticleOutput | dict[str, Any] | None:
    db = SessionLocal()
    try:
        _authorize(db, "fetch_knowledge_article", requires_document=True)
        return tools.fetch_knowledge_article_tool(db, article_id)
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_company_overview",
    description=(
        "Управленческая сводка: подключённые/неподключённые процессы, открытые/просроченные задачи, "
        "суммы по валютам, ограничения картины. Указывает scope (N синхронизированных источников), "
        "НЕ утверждает покрытие 'всей компании'."
    ),
    annotations=_READ_ONLY,
)
def get_company_overview(period_days: int = 30) -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_company_overview")
        return business_tools.get_company_overview_tool(db, period_days=period_days)
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_domain_overview",
    description="Сводка по одному бизнес-процессу/домену или именованной витрине (например finance_and_payments_overview).",
    annotations=_READ_ONLY,
)
def get_domain_overview(domain: str) -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_domain_overview", domain=domain)
        return business_tools.get_domain_overview_tool(db, domain=domain)
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_attention_required",
    description=(
        "Используй при вопросах 'что требует внимания', 'где проблемы', 'что горит' — "
        "объективные детерминированные правила (просрочено/зависло/финансовый конфликт и т.п.), без LLM-ранжирования."
    ),
    annotations=_READ_ONLY,
)
def get_attention_required(
    limit_per_reason: int = 15, include_non_canonical: bool = False
) -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_attention_required")
        return business_tools.get_attention_required_tool(
            db, limit_per_reason=limit_per_reason, include_non_canonical=include_non_canonical
        )
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="compare_periods",
    description=(
        "Используй при сравнении временных интервалов ('что изменилось за 30 дней', 'сравни месяц с месяцем') "
        "— НЕ пытайся собирать сравнение вручную через search."
    ),
    annotations=_READ_ONLY,
)
def compare_periods(last_n_days: int = 30, use_current_vs_previous_month: bool = False) -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "compare_periods")
        return business_tools.compare_periods_tool(
            db, last_n_days=last_n_days, use_current_vs_previous_month=use_current_vs_previous_month
        )
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_open_tasks",
    description="Открытые задачи (factual Pyrus status — task_facts.is_open, НЕ AI-статус).",
    annotations=_READ_ONLY,
)
def get_open_tasks(domain: str | None = None, limit: int = 50) -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_open_tasks", domain=domain)
        return business_tools.get_open_tasks_tool(db, domain=domain, limit=limit)
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(name="get_overdue_tasks", description="Просроченные задачи (factual Pyrus status).", annotations=_READ_ONLY)
def get_overdue_tasks(domain: str | None = None, limit: int = 50) -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_overdue_tasks", domain=domain)
        return business_tools.get_overdue_tasks_tool(db, domain=domain, limit=limit)
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_repeated_problems",
    description=(
        "Повторяющиеся проблемы — раздельно deterministic_repetition (группировка по домену+статусу, без AI) "
        "и ai_analyzed_repetition (category из уже посчитанных analysis_results текущей установки, новый анализ не запускается)."
    ),
    annotations=_READ_ONLY,
)
def get_repeated_problems(limit: int = 15) -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_repeated_problems")
        return business_tools.get_repeated_problems_tool(db, limit=limit)
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_workload",
    description="Нагрузка по ответственным — только там, где реально заполнено поле ответственного (не угадывается).",
    annotations=_READ_ONLY,
)
def get_workload(domain: str | None = None, limit: int = 30) -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_workload", domain=domain)
        return business_tools.get_workload_tool(db, domain=domain, limit=limit)
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_financial_overview",
    description=(
        "Только confirmed/reconciled финансовые факты, раздельно по валютам. "
        "Требует role (owner/accounting/finance/auditor) — без роли отказано (раздел 17)."
    ),
    annotations=_READ_ONLY,
)
def get_financial_overview() -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_financial_overview", requires_financial=True)
        return business_tools.get_financial_overview_tool(db, role=get_current_role())
    except (policy.AccessDenied, business_tools.ToolAccessDenied):
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_outstanding_payments",
    description="Суммы к оплате/ожидающие обработки. Требует role. Честный пробел: сейчас всегда пусто — нет источника с этим полем.",
    annotations=_READ_ONLY,
)
def get_outstanding_payments() -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_outstanding_payments", requires_financial=True)
        return business_tools.get_outstanding_payments_tool(db, role=get_current_role())
    except (policy.AccessDenied, business_tools.ToolAccessDenied):
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_payment_calendar",
    description=(
        "Платёжный календарь. Ось даты выбирается параметром date_axis: payment_date | planned_payment_date | payment_due_date | payment_order_date. По умолчанию payment_due_date (что предстоит). Если пользователь спрашивает \"календарь на дату X по дате платежа\" — передавай date_axis=payment_date, тогда календарь и реестр вернут ОДИН И ТОТ ЖЕ набор задач и одинаковые суммы. "
        "Категоризация confirmed/confirmed_with_warnings/probable/unknown/excluded по правилу 14 "
        "(номер платёжного поручения или дата платежа). Требует role. "
        "Используй при 'что нужно оплатить', 'платёжный календарь', 'сроки оплаты'. "
        "Для уже прошедших платежей бери get_payment_register."
    ),
    annotations=_READ_ONLY,
)
def get_payment_calendar(
    date_axis: str | None = None,
    date_from: str | None = None, date_to: str | None = None,
    source_ids: list[int] | None = None, limit: int = 100,
) -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_payment_calendar", requires_financial=True)
        return business_tools.get_payment_calendar_tool(
            db, role=get_current_role(), date_axis=date_axis,
            date_from=date_from, date_to=date_to,
            source_ids=source_ids, limit=limit,
        )
    except (policy.AccessDenied, business_tools.ToolAccessDenied):
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_financial_overview_v2",
    description=(
        "Финансовая сводка по ПЛАТЕЖАМ (канонический payment_facts: одна задача = "
        "один платёж). Используй ЕЁ для вопросов про суммы, объём платежей и "
        "финансовые итоги. Старый get_financial_overview суммирует ОТДЕЛЬНЫЕ ДЕНЕЖНЫЕ "
        "ПОЛЯ и поэтому считает задачи с суммой+НДС дважды; он помечен "
        "headline_status=UNRELIABLE_LEGACY_FIELD_AGGREGATION и годится только для "
        "сравнения со старыми выгрузками. Валюты не складываются между собой. "
        "Задачи, где сумму определить нельзя, вынесены в ambiguous и не входят ни в "
        "одну сумму. Требует role."
    ),
    annotations=_READ_ONLY,
)
def get_financial_overview_v2() -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_financial_overview_v2", requires_financial=True)
        return business_tools.get_financial_overview_v2_tool(db, role=get_current_role())
    except (policy.AccessDenied, business_tools.ToolAccessDenied):
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="export_dataset",
    description=(
        "Выгрузить набор данных ФАЙЛОМ (xlsx/csv/json). Для финансов domain='financial' — "
        "одна строка на платёж, канонический слой. XLSX содержит кликабельные ссылки на "
        "Pyrus, замороженную шапку, автофильтр, суммы числами и даты датами, а также листы "
        "«Провенанс» и «Фильтры» с областью и применёнными фильтрами. Параметры: domain, "
        "format, date_axis (payment_date|planned_payment_date|payment_due_date|"
        "payment_order_date|task_created), date_from, date_to, counterparty_inn, currency, "
        "payment_status, columns, limit. НЕЗАВИСИМЫЕ параметры: data_scope "
        "(canonical_owner_all | xlsm_configured_forms | explicit_source_ids | "
        "explicit_form_ids) задаёт СТРОКИ, layout (canonical | "
        "xlsm_v2_1_compatible) задаёт КОЛОНКИ — раскладка не сужает данные. "
        "XLSX содержит шесть листов: Платежи, Канонические данные, Провенанс, "
        "Фильтры, Покрытие, Расхождения. Для domain='financial' файл отдаётся по "
        "ОДНОРАЗОВОЙ временной ссылке secure_download_url (delivery_mode=signed_url), "
        "которую можно открыть в браузере без ввода API-ключа; base64 в ответе нет. "
        "Выборка — та же, что у get_payment_register: при одинаковых фильтрах "
        "совпадают query_hash, task_ids_hash, row_count и totals_by_currency. "
        "domain='hr' + layout='employee_register' — реестр сотрудников (листы "
        "Сотрудники, Провенанс, Покрытие, Неоднозначности, Источники); "
        "численность из него НЕ выводится, оклад не заполняется. "
        "domain='raw_pyrus' (или data_scope='raw_pyrus_forms') — сырые поля любой "
        "формы, включая НЕразмеченные: layout='raw_long' (строка = задача+поле) "
        "или 'raw_wide' (строка = задача, колонки по стабильному ключу "
        "Форма::field_id::Имя). Поля выбираются через requested_field_ids или "
        "requested_field_names; неоднозначное имя не разрешается наугад — "
        "возвращаются кандидаты и причина. Требует role."
    ),
    annotations=_READ_ONLY,
)
def export_dataset(
    domain: str = "financial",
    format: str = "xlsx",
    date_axis: str = "payment_date",
    date_from: str | None = None,
    date_to: str | None = None,
    source_ids: list[int] | None = None,
    counterparty_inn: str | None = None,
    currency: str | None = None,
    payment_status: str | None = None,
    columns: list[str] | None = None,
    profile: str = "canonical",
    limit: int = 5000,
    data_scope: str = "canonical_owner_all",
    layout: str = "canonical",
    explicit_source_ids: list[int] | None = None,
    explicit_form_ids: list[int] | None = None,
    requested_field_ids: list[str] | None = None,
    requested_field_names: list[str] | None = None,
    include_unmapped: bool = True,
    include_archived: bool = False,
) -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "export_dataset", requires_financial=(domain == "financial"))
        return business_tools.export_dataset_tool(
            db, domain=domain, format=format, date_axis=date_axis,
            date_from=date_from, date_to=date_to, source_ids=source_ids,
            counterparty_inn=counterparty_inn, currency=currency,
            payment_status=payment_status, columns=columns, profile=profile,
            limit=limit, role=get_current_role(),
            data_scope=data_scope, layout=layout,
            explicit_source_ids=explicit_source_ids,
            explicit_form_ids=explicit_form_ids,
            requested_field_ids=requested_field_ids,
            requested_field_names=requested_field_names,
            include_unmapped=include_unmapped,
            include_archived=include_archived,
        )
    except (policy.AccessDenied, business_tools.ToolAccessDenied):
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="resolve_counterparty",
    description=(
        "Найти контрагента по имени, алиасу, ИНН или ИНН+КПП. Возвращает ПОДТВЕРЖДЁННЫЕ "
        "совпадения и отдельно ВЕРОЯТНЫЕ: нечёткое совпадение имени никогда не считается "
        "подтверждённой личностью. Используй перед вопросами про платежи конкретного "
        "контрагента, чтобы получить counterparty_id и не потерять платежи из-за другого "
        "написания имени. Каждое совпадение несёт match_method и match_confidence."
    ),
    annotations=_READ_ONLY,
)
def resolve_counterparty(
    query: str | None = None, inn: str | None = None, kpp: str | None = None
) -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "resolve_counterparty")
        return business_tools.resolve_counterparty_tool(
            db, query=query, inn=inn, kpp=kpp, role=get_current_role()
        )
    except (policy.AccessDenied, business_tools.ToolAccessDenied):
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_coverage_manifest",
    description=(
        "Что Hub знает и чего НЕ знает по Pyrus API: по каждому endpoint — локальное "
        "количество, покрытие, статус (COVERED/PARTIAL/BLOCKED/NOT_IMPLEMENTED/UNKNOWN), "
        "свежесть и заблокированные источники. Используй при вопросах 'всё ли выгружено', "
        "'каких данных нет', 'почему форма не видна'. UNKNOWN означает, что удалённое "
        "количество не проверялось — это НЕ засчитывается как покрытие."
    ),
    annotations=_READ_ONLY,
)
def get_coverage_manifest() -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_coverage_manifest")
        return business_tools.get_coverage_manifest_tool(db, role=get_current_role())
    except (policy.AccessDenied, business_tools.ToolAccessDenied):
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_payment_register",
    description=(
        "Платёжный регистр: построчный список платежей, которые УЖЕ прошли — ось даты "
        "payment_date (факт), в отличие от get_payment_calendar (срок, что предстоит). "
        "date_field выбирает ось явно: payment_date | payment_due_date | planned_payment_date | "
        "task_created — и всегда возвращается в ответе, потому что 'за август по дате платежа' и "
        "'за август по дате создания задачи' — разные наборы. confirmed_only=true оставляет только "
        "платежи, подтверждённые по правилу 14 (номер ПП или дата ПП). Требует role. "
        "Используй при 'реестр платежей', 'что оплатили', 'выгрузка платежей за период'."
    ),
    annotations=_READ_ONLY,
)
def get_payment_register(
    date_axis: str = "payment_date",
    date_field: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    counterparty_id: int | None = None,
    counterparty_inn: str | None = None,
    source_ids: list[int] | None = None,
    confirmed_only: bool = False,
    limit: int = 500,
) -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_payment_register", requires_financial=True)
        return business_tools.get_payment_register_tool(
            db, role=get_current_role(),
            date_axis=date_field or date_axis,
            date_from=date_from, date_to=date_to,
            counterparty_id=counterparty_id, counterparty_inn=counterparty_inn,
            source_ids=source_ids,
            confirmed_only=confirmed_only, limit=limit,
        )
    except (policy.AccessDenied, business_tools.ToolAccessDenied):
        return _DENIAL
    except ValueError as exc:
        # Неизвестное date_field — это ошибка вызывающего, и молчать о ней
        # нельзя: иначе модель решит, что ось та, которую она попросила.
        from app.services.canonical.marts import PAYMENT_DATE_FIELDS

        return {"error": str(exc), "valid_date_fields": sorted(PAYMENT_DATE_FIELDS)}
    finally:
        db.close()


@mcp.tool(
    name="get_counterparty_overview",
    description="Детали одного контрагента: варианты названия (aliases), суммы по валютам. Требует role.",
    annotations=_READ_ONLY,
)
def get_counterparty_overview(counterparty_id: int) -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_counterparty_overview", requires_financial=True)
        return business_tools.get_counterparty_overview_tool(
            db, counterparty_id=counterparty_id, role=get_current_role()
        )
    except (policy.AccessDenied, business_tools.ToolAccessDenied):
        return _DENIAL
    finally:
        db.close()


@mcp.tool(name="get_data_quality", description="Сводка качества данных: распределение по уровням, конфликты, freshness.", annotations=_READ_ONLY)
def get_data_quality() -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_data_quality")
        return business_tools.get_data_quality_tool(db)
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="build_dataset",
    description=(
        "Используй для табличных выборок и группировок (например 'суммы по контрагентам и валютам'), "
        "НЕ для произвольного SQL — только whitelisted поля (см. datasets/schemas). "
        "domain=financial/counterparties требует role."
    ),
    annotations=_READ_ONLY,
)
def build_dataset(
    domain: str, fields: list[str], filters: list[dict[str, Any]] | None = None,
    group_by: list[str] | None = None, aggregations: list[list[str]] | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    db = SessionLocal()
    try:
        # Раздел 2 Этапа G6.4 (исправление): domain здесь — ключ dataset
        # SCHEMA ("tasks"/"financial"/...), НЕ имя business domain — не
        # передаём его в _authorize как domain= (см. v2_business.py::
        # datasets_build для полного объяснения бага, которым это было).
        _authorize(db, "build_dataset", requires_financial=domain in ("financial", "counterparties"))
        return business_tools.build_dataset_tool(
            db, domain=domain, fields=fields, filters=filters, group_by=group_by,
            aggregations=aggregations, limit=limit, role=get_current_role(),
        )
    except (policy.AccessDenied, business_tools.ToolAccessDenied):
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_metric_lineage",
    description=(
        "Используй, когда спрашивают 'откуда взялась эта цифра', 'на каких задачах основан вывод', "
        "'покажи документы для этой суммы', 'почему указано столько просроченных задач', "
        "'как рассчитан показатель'. Возвращает безопасное структурированное представление с источниками и ссылками."
    ),
    annotations=_READ_ONLY,
)
def get_metric_lineage(metric_id: str, limit: int = 20, offset: int = 0) -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_metric_lineage")
        return business_tools.get_metric_lineage_tool(
            db, metric_id=metric_id, limit=limit, offset=offset, role=get_current_role()
        )
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


def build_asgi_app():  # type: ignore[no-untyped-def]
    from app.integrations.mcp_v2.security_v2 import wrap_app_with_mcp_v2_auth

    return wrap_app_with_mcp_v2_auth(mcp.streamable_http_app())


# ВАЖНО: любые @mcp.tool обязаны объявляться ВЫШЕ блока `if __name__ ==
# "__main__"`. При запуске модуля как скрипта uvicorn.run() блокирует
# выполнение внутри этого блока, и всё, что ниже, не выполняется никогда:
# инструменты остаются незарегистрированными в РАБОТАЮЩЕМ сервере, хотя
# тесты (которые модуль импортируют, а не запускают) видят их прекрасно.
# Живой симптом — "Unknown tool" при 33 инструментах вместо 39.

@mcp.tool(
    name="compare_payment_tasks",
    description=(
        "Являются ли два платежа ДУБЛЕМ. Решение принимается по полному контексту "
        "обеих задач (период, договор, номер платёжного поручения, требование, "
        "получатель, комментарии, вложения), а НЕ по совпадению суммы, даты и "
        "плательщика — три совпавших поля дублем не являются. Возвращает decision "
        "(CONFIRMED_DUPLICATE | RECURRING_PAYMENT | DIFFERENT_PERIOD | "
        "DIFFERENT_CONTRACT | DIFFERENT_PAYMENT_ORDER | NOT_DUPLICATE | "
        "INSUFFICIENT_EVIDENCE), совпавшие и РАЗЛИЧАЮЩИЕ поля, причину и ссылки. "
        "Используй ВСЕГДА перед утверждением о дубле или ошибочном платеже. Требует role."
    ),
    annotations=_READ_ONLY,
)
def compare_payment_tasks(left_task_id: int, right_task_id: int) -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "compare_payment_tasks", requires_financial=True)
        return business_tools.compare_payment_tasks_tool(
            db, left_task_id=left_task_id, right_task_id=right_task_id,
            role=get_current_role(),
        )
    except (policy.AccessDenied, business_tools.ToolAccessDenied):
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="find_similar_payments",
    description=(
        "Кандидаты на дубль для одной задачи: подбор по совпадению суммы и валюты, "
        "решение по каждому — по полному контексту. Возвращает confirmed_duplicates "
        "и разбор каждой пары. Требует role."
    ),
    annotations=_READ_ONLY,
)
def find_similar_payments(task_id: int, limit: int = 20) -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "find_similar_payments", requires_financial=True)
        return business_tools.find_similar_payments_tool(
            db, task_id=task_id, limit=limit, role=get_current_role()
        )
    except (policy.AccessDenied, business_tools.ToolAccessDenied):
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_task_evidence",
    description=(
        "ПОЛНЫЙ контекст задачи: все поля формы (включая те, которых нет в витринах), "
        "канонические факты, маршрут, комментарии, вложения и состояние их обработки. "
        "evidence_completeness показывает, чего не хватает: DOCUMENT_NOT_PROCESSED_YET "
        "означает «ещё не разобрано», а не «документа нет». Используй перед любым "
        "выводом о дубле, ошибке, аномалии или содержании документа. Требует role."
    ),
    annotations=_READ_ONLY,
)
def get_task_evidence(task_id: int) -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_task_evidence")
        return business_tools.get_task_evidence_tool(
            db, task_id=task_id, role=get_current_role()
        )
    except (policy.AccessDenied, business_tools.ToolAccessDenied):
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_hr_funnel",
    description=(
        "Воронка кандидатов: собеседования, заявки на оформление, карточки, увольнения. "
        "Каждое число сопровождается тем, ЧЕМ оно является и что из него НЕ следует: "
        "собеседование не равно найму, заявка на оформление не равна вышедшему "
        "сотруднику. Исходы (принят/отклонён) возвращаются как UNKNOWN, если в формах "
        "нет поля исхода. Требует role."
    ),
    annotations=_READ_ONLY,
)
def get_hr_funnel(date_from: str | None = None, date_to: str | None = None) -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_hr_funnel")
        return business_tools.get_hr_funnel_tool(
            db, date_from=date_from, date_to=date_to, role=get_current_role()
        )
    except (policy.AccessDenied, business_tools.ToolAccessDenied):
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_headcount",
    description=(
        "Численность на дату. Карточка сотрудника НЕ содержит признака занятости, "
        "поэтому подтверждённая численность не выдаётся: возвращается оценка сверху "
        "с пометкой probable и перечень того, что нужно для подтверждённого ответа. "
        "Требует role."
    ),
    annotations=_READ_ONLY,
)
def get_headcount(as_of: str | None = None) -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_headcount")
        return business_tools.get_headcount_tool(db, as_of=as_of, role=get_current_role())
    except (policy.AccessDenied, business_tools.ToolAccessDenied):
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_payroll_coverage",
    description=(
        "Есть ли в Pyrus факт ВЫПЛАТЫ зарплаты. Отвечает DATA_NOT_AVAILABLE_IN_PYRUS, "
        "если зарплатных задач нет, и называет требуемый внешний источник (1С, банк). "
        "Суммировать вместо зарплаты другие платежи запрещено. Требует role."
    ),
    annotations=_READ_ONLY,
)
def get_payroll_coverage() -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_payroll_coverage", requires_financial=True)
        return business_tools.get_payroll_coverage_tool(db, role=get_current_role())
    except (policy.AccessDenied, business_tools.ToolAccessDenied):
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="query_raw_fields",
    description=(
        "Универсальный доступ к ЛЮБОМУ полю любой доступной владельцу формы Pyrus — "
        "включая поля БЕЗ канонической разметки. Фильтры: form_ids, source_ids, "
        "task_ids, field_ids, field_names, field_types, даты создания/изменения, "
        "текстовый поиск, include_archived, include_unmapped, include_empty. "
        "Возвращает сырое значение, типизированное значение, элементы списка, "
        "путь в payload, статус разметки и причину. Непромаппированное поле "
        "доступно, но canonical_role=null и reason_code=SEMANTICS_NOT_CONFIRMED: "
        "использовать такое значение как оклад или платёж нельзя. Используй при "
        "'покажи поле X', 'выгрузи поля по форме', 'есть ли в Pyrus данные о ...'."
    ),
    annotations=_READ_ONLY,
)
def query_raw_fields(
    form_ids: list[int] | None = None,
    source_ids: list[int] | None = None,
    task_ids: list[int] | None = None,
    field_ids: list[str] | None = None,
    field_names: list[str] | None = None,
    field_types: list[str] | None = None,
    created_from: str | None = None,
    created_to: str | None = None,
    modified_from: str | None = None,
    modified_to: str | None = None,
    text_query: str | None = None,
    include_archived: bool = False,
    include_unmapped: bool = True,
    include_empty: bool = False,
    limit: int = 500,
) -> dict[str, Any]:
    import datetime as _dt

    from app.services.canonical import raw_query

    def _d(v: str | None) -> _dt.date | None:
        return _dt.date.fromisoformat(v) if v else None

    db = SessionLocal()
    try:
        _authorize(db, "query_raw_fields")
        filters = raw_query.RawFilters(
            form_ids=form_ids, source_ids=source_ids, task_ids=task_ids,
            field_ids=field_ids, field_names=field_names, field_types=field_types,
            created_from=_d(created_from), created_to=_d(created_to),
            modified_from=_d(modified_from), modified_to=_d(modified_to),
            include_archived=include_archived, include_unmapped=include_unmapped,
            include_empty=include_empty, text_query=text_query, limit=limit,
        )
        from app.services.canonical import secret_redaction as redaction

        # Сырые значения — самая вероятная дорога для утечки пароля из
        # комментария или поля: режем на выходе, до владельца.
        return redaction.redact_tool_response(
            raw_query.query_raw_fields(db, filters), location="query_raw_fields")
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="describe_form_schema",
    description=(
        "Состав полей формы Pyrus: идентификаторы, имена, типы, группы и таблицы, "
        "ссылки на справочники и людей, структура маршрута, покрытие разметкой, "
        "список НЕразмеченных полей и открытые события дрейфа шаблона. "
        "field_name (необязательно) — проверить, встречается ли имя поля в разных "
        "формах: одинаковое имя при разной семантике помечается "
        "SEMANTIC_NAME_COLLISION. Используй при 'какие поля есть в форме', "
        "'что вообще можно выгрузить'."
    ),
    annotations=_READ_ONLY,
)
def describe_form_schema(
    form_id: int | None = None, field_name: str | None = None
) -> dict[str, Any]:
    from app.services.canonical import raw_query

    db = SessionLocal()
    try:
        _authorize(db, "describe_form_schema")
        if field_name and form_id is None:
            return raw_query.find_name_collisions(db, field_name)
        if form_id is None:
            return {"error": "нужен form_id или field_name"}
        result = raw_query.describe_form(db, form_id)
        if field_name:
            result["name_collisions"] = raw_query.find_name_collisions(db, field_name)
        return result
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_headcount_truth",
    description=(
        "Численность как контракт доказательности, а не как разность. Возвращает "
        "раздельно: карточек сотрудников, уникальных людей, дублей карточек, задач "
        "увольнения по ОБЕИМ формам, сопоставленных и несопоставленных увольнений, "
        "увольнений с будущей датой. confirmed_active_headcount=null, если в Pyrus "
        "нет поля состояния занятости. Арифметическая прикидка владельца "
        "возвращается отдельным полем с пометкой USER_DEFINED_ARITHMETIC_ESTIMATE и "
        "НЕ является подтверждённой численностью. Используй при 'сколько сотрудников'."
    ),
    annotations=_READ_ONLY,
)
def get_headcount_truth() -> dict[str, Any]:
    from app.services.canonical import hr_master

    db = SessionLocal()
    try:
        _authorize(db, "get_headcount_truth")
        return hr_master.headcount_truth(db)
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_employee_register",
    description=(
        "Реестр сотрудников: ФИО, должность, дата приёма, дата увольнения, юрлицо, "
        "подразделение, объект, ссылки на задачи Pyrus. Каждая строка помечена "
        "уверенностью сопоставления личности (CONFIRMED по person_id/СНИЛС/ИНН, "
        "PROBABLE по ФИО). Зарплата НЕ выводится: поле «Ставка» содержит сменную "
        "ставку, а не оклад, поэтому salary=null с причиной. Используй при 'список "
        "сотрудников', 'реестр персонала'."
    ),
    annotations=_READ_ONLY,
)
def get_employee_register(limit: int = 200, include_rows: bool = True) -> dict[str, Any]:
    from app.services.canonical import hr_master

    db = SessionLocal()
    try:
        _authorize(db, "get_employee_register")
        from app.services.canonical import secret_redaction as redaction

        result = redaction.redact_tool_response(
            hr_master.employee_register(db), location="employee_register")
        rows = result.get("rows") or []
        result["rows_returned"] = min(len(rows), limit) if include_rows else 0
        result["rows"] = rows[:limit] if include_rows else []
        return result
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_source_access_report",
    description=(
        "Какие формы Pyrus перестали быть видны учётной записи Hub, что за данные "
        "за ними стоят и что с ними делать. Для каждой: последняя успешная "
        "синхронизация, число задач, дата последней правки, статус доступа и "
        "рекомендация владельцу (восстановить доступ / вывести из эксплуатации / "
        "требует бизнес-разбора). Исторические данные сохраняются и остаются "
        "доступны поиску, но помечаются STALE_SOURCE_DATA."
    ),
    annotations=_READ_ONLY,
)
def get_source_access_report() -> dict[str, Any]:
    from app.services.canonical import source_access

    db = SessionLocal()
    try:
        _authorize(db, "get_source_access_report")
        from app.services.canonical import access_workbook

        report = source_access.access_report(db)
        # Раздел 11: нельзя отвечать «проанализированы все данные компании»
        # без этого блока.
        report.update(access_workbook.completeness_contract(report))
        return report
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_pipeline_state",
    description=(
        "Состояние конвейеров Hub, вычисленное по базе, а не по счётчикам процесса "
        "(те обнуляются при деплое): когда в последний раз шли синхронизация, "
        "обнаружение форм и сверка шаблонов, сколько источников с отказом доступа, "
        "сколько новых полей без разметки, отставание поискового индекса и "
        "документной очереди. Возвращает список активных предупреждений."
    ),
    annotations=_READ_ONLY,
)
def get_pipeline_state() -> dict[str, Any]:
    from app.services.canonical import source_access

    db = SessionLocal()
    try:
        _authorize(db, "get_pipeline_state")
        return source_access.pipeline_state(db)
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="export_source_access_report",
    description=(
        "Книга решений по формам, потерявшим видимость в Pyrus: листы "
        "Источники, Рекомендации, Покрытие, Провенанс. По каждой форме — "
        "сколько за ней задач, когда была последняя правка, статус доступа и "
        "рекомендация (вернуть доступ / вывести из эксплуатации / нужен "
        "бизнес-разбор), плюс пустая колонка для решения владельца. Файл "
        "ничего не отключает: решение принимает человек. Пока хотя бы одна "
        "форма недоступна, полнота данных компании — PARTIAL_SOURCE_ACCESS."
    ),
    annotations=_READ_ONLY,
)
def export_source_access_report(format: str = "xlsx") -> dict[str, Any]:
    import datetime as _dt

    from app.services.artifacts import delivery
    from app.services.canonical import access_workbook, source_access

    db = SessionLocal()
    try:
        _authorize(db, "export_source_access_report")
        report = source_access.access_report(db)
        meta = access_workbook.build_access_export(report)
        if (format or "xlsx").lower() == "json":
            return {**meta, "sources": report["sources"]}

        content = access_workbook.render_access_workbook(report)
        now = _dt.datetime.now(_dt.UTC)
        key_id, key_label = business_tools._current_key_identity()
        try:
            issued = delivery.create_artifact(
                db,
                content=content,
                file_name=f"source_access_{now.strftime('%Y%m%d_%H%M%S')}.xlsx",
                content_type=(
                    "application/vnd.openxmlformats-officedocument."
                    "spreadsheetml.sheet"),
                owner_identity=key_label or "mcp_v2",
                owner_key_id=key_id,
                purpose="source_access_report",
                details={"access_lost_count": report["access_lost_count"]},
            )
            db.commit()
        except delivery.ArtifactError as exc:
            db.rollback()
            return {**meta, "error": "ARTIFACT_PERSISTENCE_FAILED",
                    "detail": str(exc), "delivery_mode": "unavailable"}
        return {
            **meta, "format": "xlsx", "size_bytes": issued.size_bytes,
            "artifact_id": issued.artifact_id,
            "secure_download_url": issued.download_url,
            "expires_at": issued.expires_at.isoformat(),
            "delivery_mode": "signed_url",
        }
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="analyze_owner_question",
    description=(
        "Единый вход управленческого анализа: разбирает вопрос владельца, "
        "строит план данных, собирает доказательства и возвращает ответ, "
        "разложенный по классам утверждений — подтверждённый факт, "
        "вероятный вывод, пользовательская арифметическая оценка, "
        "неизвестное. К каждому ответу прилагается манифест доказательств: "
        "сколько записей найдено, сколько учтено в расчёте, сколько "
        "показано, полная ли пагинация, какие источники недоступны. "
        "ВАЖНО ДЛЯ ФОРМУЛИРОВКИ ОТВЕТА: заголовок обязан соответствовать "
        "claim_status. Значение со статусом "
        "USER_DEFINED_ARITHMETIC_ESTIMATE или NOT_DERIVABLE_FROM_PYRUS "
        "нельзя подавать как факт. Если analysis_scope=PARTIAL_SAMPLE, "
        "нельзя говорить «все» или «всего»: расчёт сделан по части данных. "
        "Если непусты ambiguities — сначала уточни у пользователя. Если "
        "непуст false_premise — оспорь предпосылку до ответа. Блок "
        "basis_and_completeness («На чём основан ответ») выводи вместе с "
        "ответом, а не по запросу."
    ),
    annotations=_READ_ONLY,
)
def analyze_owner_question(
    question: str,
    date_from: str | None = None,
    date_to: str | None = None,
    display_limit: int = 100,
) -> dict[str, Any]:
    import datetime as _dt

    from app.services.owner_analytics import owner_question as _oq

    def _d(value: str | None) -> _dt.date | None:
        return _dt.date.fromisoformat(value) if value else None

    db = SessionLocal()
    try:
        _authorize(db, "analyze_owner_question")
        key_id, key_label = business_tools._current_key_identity()
        return _oq.analyze(
            db, question,
            date_from=_d(date_from), date_to=_d(date_to),
            role=get_current_role(),
            display_limit=max(1, min(int(display_limit or 100), 1000)),
            actor=key_label or "mcp_v2", api_key_id=key_id,
        )
    except (policy.AccessDenied, business_tools.ToolAccessDenied):
        return _DENIAL
    except ValueError as exc:
        db.rollback()
        return {"error": "INVALID_ARGUMENT", "detail": str(exc)}
    finally:
        db.close()


@mcp.tool(
    name="get_task_audit_trail",
    description=(
        "Журнал изменений задачи: что менялось, старое и новое значение, кто "
        "и когда, после какого согласования и на каком этапе. Используй при "
        "вопросах «что изменилось после согласования», «кто поменял сумму/"
        "получателя/назначение», «покажи old value и new value». "
        "ВАЖНО ДЛЯ ФОРМУЛИРОВКИ: Pyrus не отдаёт прежнее значение поля. Оно "
        "известно только там, где поле меняли повторно и предыдущее "
        "состояние зафиксировано событием — тогда old_value_available=true. "
        "Если old_value_available=false, прежнее значение НЕИЗВЕСТНО: это не "
        "то же самое, что «было пусто», и придумывать его нельзя; причина "
        "указана в reason_code. Поле is_material_field отмечает изменения "
        "суммы, получателя, плательщика, назначения и статьи расходов."
    ),
    annotations=_READ_ONLY,
)
def get_task_audit_trail(task_id: int, rebuild: bool = True) -> dict[str, Any]:
    from app.services.canonical import audit_trail

    db = SessionLocal()
    try:
        _authorize(db, "get_task_audit_trail")
        if rebuild:
            # Журнал строится из уже сохранённого сырого ответа Pyrus:
            # обращения к Pyrus здесь нет, режим чтения сохранён.
            built = audit_trail.build_events_for_task(db, int(task_id))
            if built.get("error"):
                return {**built, "retryable": built["error"] == "RAW_PAYLOAD_NOT_STORED"}
            audit_trail.capture_snapshot(db, int(task_id))
        return audit_trail.task_audit_trail(db, int(task_id))
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(
    name="get_material_changes",
    description=(
        "Массовый отчёт об изменениях существенных полей: сумма, "
        "контрагент, ИНН, плательщик, назначение платежа, статья расходов, "
        "объект, срок оплаты, дата платежа, номер платёжного поручения. "
        "Одним запросом по периоду, форме, источнику или списку задач — "
        "перебирать задачи по одной не нужно. Используй при вопросах «что "
        "менялось после согласования», «где меняли сумму или получателя», "
        "«покажи old-new по циклу». Фильтр after_first_approval=true "
        "оставляет только изменения после первого решения согласующего. "
        "ВАЖНО ДЛЯ ФОРМУЛИРОВКИ: old_value_status различает FIRST_SET "
        "(поле впервые заполнили), CHANGED, CLEARED (значение убрали) и "
        "UNKNOWN_PRIOR_VALUE. Последнее означает, что прежнее значение "
        "НЕИЗВЕСТНО — Pyrus его не отдаёт; это не «было пусто», и "
        "придумывать его нельзя."
    ),
    annotations=_READ_ONLY,
)
def get_material_changes(
    date_from: str | None = None,
    date_to: str | None = None,
    form_id: int | None = None,
    source_id: int | None = None,
    task_ids: list[int] | None = None,
    field_roles: list[str] | None = None,
    after_first_approval: bool | None = None,
    actor: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any]:
    from app.services.canonical import material_changes

    db = SessionLocal()
    try:
        _authorize(db, "get_material_changes")
        # Журнал достраивается из уже сохранённого сырого ответа Pyrus:
        # обращения к Pyrus здесь нет, режим чтения сохранён.
        material_changes.build_events_for_range(
            db, date_from=date_from, date_to=date_to, source_id=source_id,
            limit=400)
        return material_changes.get_material_changes(
            db, date_from=date_from, date_to=date_to, form_id=form_id,
            source_id=source_id, task_ids=task_ids, field_roles=field_roles,
            after_first_approval=after_first_approval, actor=actor,
            limit=limit, offset=offset)
    except policy.AccessDenied:
        return _DENIAL
    except ValueError as exc:
        db.rollback()
        return {"error": "INVALID_ARGUMENT", "detail": str(exc)}
    finally:
        db.close()


@mcp.tool(
    name="get_raw_canonical_consistency",
    description=(
        "Сверка витрины платежей с разобранными полями Pyrus по каждому "
        "полю: сумма, валюта, дата платежа, номер ПП, назначение, "
        "контрагент, плательщик, статья расходов, объект, срок оплаты. "
        "Без task_id возвращает сводку по всей базе; с task_id — разбор "
        "конкретной задачи с разделением на current_value (что в Pyrus "
        "сейчас), historical_value (что было и когда исчезло) и "
        "source_event (кто и когда изменил). Используй, когда витрина и "
        "карточка расходятся, и при вопросах «оплачено ли», «почему "
        "показывает старое значение». Статус "
        "SOURCE_FIELD_CLEARED_AFTER_CANONICAL_BUILD означает, что поле "
        "очистили после сборки витрины: отсутствие значения сегодня НЕ "
        "доказывает, что события не было."
    ),
    annotations=_READ_ONLY,
)
def get_raw_canonical_consistency(task_id: int | None = None) -> dict[str, Any]:
    from app.services.canonical import consistency

    db = SessionLocal()
    try:
        _authorize(db, "get_raw_canonical_consistency")
        if task_id is not None:
            return consistency.payment_state(db, int(task_id))
        report = consistency.check_payment_consistency(db)
        return {k: v for k, v in report.items() if k != "tasks"}
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(name="search_participant_activity", description="Все уникальные задачи, в которых указанные сотрудники что-либо делали за период: создание, согласование, комментарий, изменение поля, переназначение, подписчики, возврат на шаг, закрытие. Период считается по дате ДЕЙСТВИЯ, а не по дате создания задачи. Возвращает список действий каждого, пересечения, разбивки по формам и типам событий и полноту выборки.", annotations=_READ_ONLY)
def search_participant_activity(
    participants: list[str],
    event_date_from: str | None = None,
    event_date_to: str | None = None,
    event_types: list[str] | None = None,
    source_ids: list[int] | None = None,
    form_ids: list[int] | None = None,
    include_archived: bool = False,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "search_participant_activity")
        return participants_service.search_participant_activity(
            db,
            participants=participants,
            event_date_from=event_date_from,
            event_date_to=event_date_to,
            event_types=event_types,
            source_ids=source_ids,
            form_ids=form_ids,
            include_archived=include_archived,
            limit=limit,
            offset=offset,
        )
    except participants_service.ParticipantQueryError as exc:
        return {"error": "INVALID_REQUEST", "detail": str(exc)}
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


@mcp.tool(name="get_sync_coverage", description="Честные показатели синхронизации и документного конвейера: discovered, downloaded по сохранённому SHA-256, AV passed, processed/extracted, OCR documents/pages, indexed, pending, failed, unsupported, quarantined, oldest pending, throughput за 1/6/24 часа и ETA; цепочки версий файлов; доступные/заблокированные источники; накопленная история. coverage_percent считается от discovered, а declared attachments может быть неизвестен, если Pyrus API не отдаёт общий счётчик. Отвечает на вопрос «чего Hub ещё не успел».", annotations=_READ_ONLY)
def get_sync_coverage() -> dict[str, Any]:
    db = SessionLocal()
    try:
        _authorize(db, "get_sync_coverage")
        return sweeps_service.pipeline_coverage(db)
    except policy.AccessDenied:
        return _DENIAL
    finally:
        db.close()


if __name__ == "__main__":
    import uvicorn

    from app.core.config import get_settings

    _settings = get_settings()
    uvicorn.run(build_asgi_app(), host=_settings.mcp_v2_server_host, port=_settings.mcp_v2_server_port)
