"""MCP v2 business tools — read-only обёртки над canonical-сервисами.

Инструменты не запускают новый LLM-анализ по пользовательскому запросу:
они читают уже рассчитанные результаты текущей установки. Чувствительные
инструменты требуют явного контекста роли и по умолчанию запрещены.
"""

from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.canonical.attention_required import get_attention_required
from app.services.canonical.compare_periods import (
    compare_current_vs_previous_month,
    compare_last_n_days,
    compare_periods,
)
from app.services.canonical.dataset_builder import (
    DatasetBuilderError,
    DatasetFilter,
    DatasetRequest,
    build_dataset,
)
from app.services.canonical.executive import get_executive_overview
from app.services.canonical.lineage import LineageError, get_fact_lineage
from app.services.canonical.marts import NAMED_MART_DOMAINS, get_domain_overview
from app.services.canonical.roles import AccessDenied, require_access

# Этап G6.5, раздел 4: server_version/toolset_version/data_scope_version —
# технические поля для отличения "v2 показывает мало, потому что scope
# реально узкий" от "v2 сломан/использует не тот код" (раздел 1 — именно
# так путаница между legacy chat_visible-scope и v2's ролевым scope
# ошибочно выглядела как баг v2). Бампится вручную при значимых изменениях
# toolset/scope-семантики, не привязан к git commit (тот уже есть в
# GET /version, раздел 7 Этапа G6.4).
# GATE E.4, раздел 16: метка версии не должна оставаться исторической
# после того, как схемы инструментов изменились. Владелец видел
# g6.6-2026-08-26 уже после нескольких GATE E — по этой метке нельзя было
# понять, свежий ли у коннектора снапшот.
# GATE E.4C: контракт export_dataset изменился (signed_url вместо
# content_base64, новые поля ответа, денежные значения строками) — версия
# обязана измениться вместе с ним, иначе клиент не отличит один контракт
# от другого.
# GATE E.4D: добавлены доказательные инструменты (evidence bundle,
# классификация дублей, HR-воронка, покрытие зарплаты) — состав
# инструментов изменился, версия обязана это отразить.
MCP_V2_TOOLSET_VERSION = "gate-e4d-2026-08-28"
MCP_V2_DATA_SCOPE_VERSION = "gate-e-owner-full-all-tools"


def compute_tool_schema_hash() -> str:
    """Отпечаток ФАКТИЧЕСКИХ схем инструментов.

    Считается по именам и сигнатурам, а не по номеру версии: если схема
    get_payment_calendar изменилась, хеш изменится сам, даже если про
    версию забыли. Именно это отличает «коннектор устарел» от «коннектор
    свежий» без ручного учёта.
    """
    import hashlib
    import json

    from app.integrations.mcp_v2.server import mcp

    payload = []
    for tool in sorted(mcp._tool_manager.list_tools(), key=lambda t: t.name):
        schema = getattr(tool, "parameters", None) or {}
        payload.append({"name": tool.name, "params": sorted(schema.get("properties") or {})})
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _diagnostics_block(db: Session, *, role: str | None, external_identity_id: int | None) -> dict[str, Any]:
    from app.core.version import get_version_info
    from app.services.auth.query_scope import get_source_scope_diagnostics

    version_info = get_version_info()
    scope_counts = get_source_scope_diagnostics(db, role, external_identity_id=external_identity_id)
    return {
        "server_version": version_info["git_commit"],
        "toolset_version": MCP_V2_TOOLSET_VERSION,
        "data_scope_version": MCP_V2_DATA_SCOPE_VERSION,
        **scope_counts,
    }


class ToolAccessDenied(Exception):
    pass


def _check_role(role: str | None, capability: str) -> None:
    try:
        require_access(role, capability)
    except AccessDenied as exc:
        # GATE E.4C, раздел 13: отказ обязан попасть в журнал КАК отказ.
        # Первая версия помечала отказ только в _authorize, но большинство
        # инструментов отклоняется НЕ там: _authorize с role=None
        # отрабатывает без исключения, а запрет возникает здесь. Живой
        # прогон показал запись allowed=true у отклонённого export_dataset —
        # журнал утверждал обратное произошедшему.
        from app.integrations.mcp_v2 import tool_audit

        tool_audit.record_tool_metrics(allowed=False, denied_capability=capability)
        tool_audit.write_denial_audit(
            tool_name=capability, capability=capability, reason=type(exc).__name__
        )
        raise ToolAccessDenied(str(exc)) from exc


def get_company_overview_tool(
    db: Session, *, period_days: int = 30
) -> dict[str, Any]:
    """Раздел 20: указывает scope ("по N синхронизированным источникам"),
    НЕ утверждает покрытие всей компании без основания. Раздел 2/3 Этапа
    G6.4: role берётся из реального OAuth-контекста — "по N источникам"
    отражает ТОЛЬКО разрешённые источники для этого пользователя, не
    общее число в системе."""
    import datetime

    from app.integrations.mcp_v2.context import get_current_identity_id, get_current_role

    now = datetime.datetime.now(datetime.UTC)
    role, identity_id = get_current_role(), get_current_identity_id()
    overview = get_executive_overview(
        db, period_start=now - datetime.timedelta(days=period_days), period_end=now,
        role=role, external_identity_id=identity_id,
    )
    overview["diagnostics"] = _diagnostics_block(db, role=role, external_identity_id=identity_id)
    return overview


def get_domain_overview_tool(db: Session, *, domain: str) -> dict[str, Any]:
    from app.integrations.mcp_v2.context import get_current_identity_id, get_current_role

    if domain in NAMED_MART_DOMAINS:
        domain_names = NAMED_MART_DOMAINS[domain]
    else:
        exists = db.execute(text("SELECT 1 FROM business_domains WHERE name = :name"), {"name": domain}).first()
        if not exists:
            return {"error": f"домен или витрина '{domain}' не найдены"}
        domain_names = [domain]
    return get_domain_overview(
        db, domain_names, role=get_current_role(), external_identity_id=get_current_identity_id()
    )


def get_attention_required_tool(
    db: Session, *, limit_per_reason: int = 15, include_non_canonical: bool = False
) -> dict[str, Any]:
    """Раздел 13/22: используется для "что требует внимания", "что горит",
    "где риски" — объективные правила, без LLM-ранжирования. Раздел 2
    Этапа G6.4: role берётся из реального OAuth-контекста.

    GATE D.3, раздел 19: по умолчанию только канонические текущие
    источники; include_non_canonical=True добавляет архивные/дублирующие/
    «НЕ ИСПОЛЬЗОВАТЬ» формы."""
    from app.integrations.mcp_v2.context import get_current_identity_id, get_current_role

    return get_attention_required(
        db,
        limit_per_reason=limit_per_reason,
        role=get_current_role(),
        external_identity_id=get_current_identity_id(),
        include_non_canonical=include_non_canonical,
    )


def compare_periods_tool(
    db: Session, *, last_n_days: int | None = None, use_current_vs_previous_month: bool = False,
) -> dict[str, Any]:
    """Раздел 20/22: для сравнения временных интервалов — НЕ собирайте
    сравнение вручную через search. Раздел 2 Этапа G6.4: role берётся из
    реального OAuth-контекста."""
    from app.integrations.mcp_v2.context import get_current_identity_id, get_current_role

    role, identity_id = get_current_role(), get_current_identity_id()
    if use_current_vs_previous_month:
        return compare_current_vs_previous_month(db, role=role, external_identity_id=identity_id)
    return compare_last_n_days(db, n=last_n_days or 30, role=role, external_identity_id=identity_id)


def get_open_tasks_tool(db: Session, *, domain: str | None = None, limit: int = 50) -> dict[str, Any]:
    """Раздел 20/22: factual Pyrus status (task_facts.is_open), НЕ AI status.
    Общая реализация в app/services/canonical/marts.py — переиспользуется
    /api/v2/open-tasks. Раздел 12 Этапа G6.2: role берётся из реального
    OAuth-контекста (app.integrations.mcp_v2.context), НЕ из tool input —
    даже owner видит только явно утверждённые источники."""
    from app.integrations.mcp_v2.context import get_current_identity_id, get_current_role
    from app.services.canonical.marts import get_open_tasks

    return get_open_tasks(
        db, domain=domain, limit=limit, role=get_current_role(), external_identity_id=get_current_identity_id()
    )


def get_overdue_tasks_tool(db: Session, *, domain: str | None = None, limit: int = 50) -> dict[str, Any]:
    from app.integrations.mcp_v2.context import get_current_identity_id, get_current_role
    from app.services.canonical.marts import get_overdue_tasks

    return get_overdue_tasks(
        db, domain=domain, limit=limit, role=get_current_role(), external_identity_id=get_current_identity_id()
    )


def get_repeated_problems_tool(db: Session, *, limit: int = 15) -> dict[str, Any]:
    """Раздел 17 (оригинальный список): БЕЗ нового AI-анализа — только
    повтор category/service из УЖЕ посчитанных analysis_results текущей установки
    (ai_analyzed_repetition) + деterministic-группировка по domain+status
    (deterministic_repetition). Явно разделены — не утверждается семантическая
    кластеризация всех 34к задач. Раздел 2 Этапа G6.4: обе выборки
    фильтруются по allowed_source_ids ДО агрегации (HAVING count(*) > 1
    считается только по разрешённым источникам); analysis_results не имеет
    своего source_id — фильтруется через JOIN на task_facts.task_id."""
    from app.integrations.mcp_v2.context import get_current_identity_id, get_current_role
    from app.services.auth.query_scope import get_allowed_source_ids, source_scope_sql

    role = get_current_role()
    scope_condition: str = "1=1"
    scope_params: dict[str, Any] = {}
    if role is not None:
        scope = get_allowed_source_ids(db, role, external_identity_id=get_current_identity_id())
        scope_condition, scope_params = source_scope_sql(scope)

    deterministic = db.execute(
        text(
            f"""
            SELECT bd.name AS business_domain, tf.business_status, count(*) AS task_count
            FROM task_facts tf LEFT JOIN business_domains bd ON bd.id = tf.business_domain_id
            WHERE tf.business_domain_id IS NOT NULL AND {scope_condition}
            GROUP BY bd.name, tf.business_status
            HAVING count(*) > 1
            ORDER BY task_count DESC LIMIT :limit
            """
        ),
        {"limit": limit, **scope_params},
    ).mappings().all()

    ai_analyzed = db.execute(
        text(
            f"""
            SELECT ar.result_json ->> 'category' AS category, count(*) AS occurrences
            FROM analysis_results ar
            JOIN task_facts tf ON tf.task_id = ar.task_id
            WHERE ar.result_json ? 'category' AND ar.result_json ->> 'category' IS NOT NULL AND {scope_condition}
            GROUP BY ar.result_json ->> 'category'
            HAVING count(*) > 1
            ORDER BY occurrences DESC LIMIT :limit
            """
        ),
        {"limit": limit, **scope_params},
    ).mappings().all()

    return {
        "deterministic_repetition": [dict(r) for r in deterministic],
        "ai_analyzed_repetition": [dict(r) for r in ai_analyzed],
        "note": "ai_analyzed_repetition — только уже посчитанные analysis_results текущей установки, "
        "новый OpenAI-анализ не запускался. Не утверждается семантическая кластеризация всех задач.",
    }


def get_workload_tool(db: Session, *, domain: str | None = None, limit: int = 30) -> dict[str, Any]:
    """Раздел 18: только там, где реально есть надёжное поле ответственного
    — не распределяет задачи по сотруднику предположительно. Раздел 2
    Этапа G6.4: role берётся из реального OAuth-контекста (не из tool
    input), source-level фильтрация ДО агрегации по сотруднику."""
    from app.integrations.mcp_v2.context import get_current_identity_id, get_current_role
    from app.services.auth.query_scope import get_allowed_source_ids, source_scope_sql

    conditions = ["tf.responsible_raw IS NOT NULL"]
    params: dict[str, Any] = {"limit": limit}
    if domain:
        conditions.append("bd.name = :domain")
        params["domain"] = domain
    role = get_current_role()
    if role is not None:
        scope = get_allowed_source_ids(db, role, external_identity_id=get_current_identity_id())
        sql, scope_params = source_scope_sql(scope)
        conditions.append(sql)
        params.update(scope_params)
    rows = db.execute(
        text(
            f"""
            SELECT tf.responsible_raw, bd.name AS business_domain,
                   count(*) AS total, count(*) FILTER (WHERE tf.is_open) AS open_count,
                   count(*) FILTER (WHERE tf.is_overdue) AS overdue_count
            FROM task_facts tf LEFT JOIN business_domains bd ON bd.id = tf.business_domain_id
            WHERE {" AND ".join(conditions)}
            GROUP BY tf.responsible_raw, bd.name
            ORDER BY total DESC LIMIT :limit
            """
        ),
        params,
    ).mappings().all()
    return {
        "items": [dict(r) for r in rows],
        "note": "только задачи с заполненным responsible_raw — раздел 18 запрещает предположительное распределение",
    }


def get_financial_overview_tool(db: Session, *, role: str | None = None) -> dict[str, Any]:
    """Раздел 2 Этапа G6.4: единая реализация с API v2
    (app.services.canonical.marts.get_financial_overview) — source-level
    SQL filtering ДО агрегации (SUM/COUNT), запрещённые источники не
    влияют даже на суммарные показатели по валюте."""
    from app.integrations.mcp_v2.context import get_current_identity_id
    from app.services.canonical.financial_disclosure import get_financial_disclosure
    from app.services.canonical.marts import get_financial_overview

    _check_role(role, "financial_detail")
    overview = get_financial_overview(db, role=role, external_identity_id=get_current_identity_id())
    overview["disclosure"] = get_financial_disclosure(db)
    return overview


def get_outstanding_payments_tool(
    db: Session, *, role: str | None = None, limit: int = 100
) -> dict[str, Any]:
    """GATE D.3, раздел 18: реальная задолженность по данным Pyrus. Раньше
    возвращался пустой список — тогда действительно нечем было подтверждать
    оплату (payment_date у 0 из 29 891 факта). После маппинга блока «Данные
    оплаты» признаки есть, и «неоплачено» определяется отсутствием номера ПП
    и даты платежа, а НЕ открытостью задачи (правило 10)."""
    from app.integrations.mcp_v2.context import get_current_identity_id
    from app.services.canonical.marts import get_outstanding_payments

    _check_role(role, "financial_detail")
    return get_outstanding_payments(
        db, role=role, external_identity_id=get_current_identity_id(), limit=limit
    )


def get_payment_calendar_tool(
    db: Session, *, role: str | None = None,
    date_axis: str | None = None,
    date_from: str | None = None, date_to: str | None = None,
    source_ids: list[int] | None = None, limit: int = 100,
) -> dict[str, Any]:
    """GATE E.4, разделы 1/4: календарь принимает ТУ ЖЕ ось даты, что и
    реестр.

    Дефект, который это закрывает: сервисный слой ось уже поддерживал, но
    ни MCP-инструмент, ни эта обёртка её не принимали. Владелец просил
    календарь на 21.08.2026 по дате платежа, получал выборку по СРОКУ
    оплаты (9 строк вместо 18) и не имел никакой возможности это изменить —
    параметра просто не существовало в схеме инструмента.

    Умолчание остаётся `payment_due_date` (что предстоит) ради обратной
    совместимости, но явно переданная ось теперь НИКОГДА не игнорируется.
    """
    from app.integrations.mcp_v2.context import get_current_identity_id
    from app.services.canonical.marts import get_payment_calendar

    _check_role(role, "financial_detail")
    return get_payment_calendar(
        db, role=role, external_identity_id=get_current_identity_id(),
        date_field=date_axis or "payment_due_date",
        source_ids=source_ids,
        date_from=date_from, date_to=date_to, limit=limit,
    )


def get_financial_overview_v2_tool(
    db: Session, *, role: str | None = None
) -> dict[str, Any]:
    """GATE E.1, раздел 12: финансовая сводка по ПЛАТЕЖАМ (payment_facts).

    Отличается от get_financial_overview тем, что не суммирует отдельные
    денежные поля. Старая сводка оставлена как diagnostic с
    headline_status=UNRELIABLE_LEGACY_FIELD_AGGREGATION."""
    from app.integrations.mcp_v2.context import get_current_identity_id
    from app.services.canonical.marts import get_financial_overview_v2

    _check_role(role, "financial_detail")
    return get_financial_overview_v2(
        db, role=role, external_identity_id=get_current_identity_id()
    )


def get_payment_register_tool(
    db: Session, *, role: str | None = None,
    date_field: str = "payment_date",
    date_axis: str | None = None,
    date_from: str | None = None, date_to: str | None = None,
    counterparty_id: int | None = None, counterparty_inn: str | None = None,
    source_ids: list[int] | None = None,
    confirmed_only: bool = False, limit: int = 500,
) -> dict[str, Any]:
    """GATE E.1: построчный платёжный регистр — что УЖЕ прошло, ось
    `payment_date` (календарь смотрит вперёд по `payment_due_date`).

    `date_field` обязателен в ответе: выборка «за август» по дате платежа и
    по дате создания задачи даёт разные наборы, и молчаливое смешение этих
    осей — ровно тот дефект, который аудит нашёл в прежней XLSM-выгрузке
    (docs/XLSM_PAYMENT_EXPORT_AUDIT.md, §5)."""
    from app.integrations.mcp_v2.context import get_current_identity_id
    from app.services.canonical.marts import get_payment_register

    _check_role(role, "financial_detail")
    return get_payment_register(
        db, role=role, external_identity_id=get_current_identity_id(),
        # date_axis — единое имя параметра во всех финансовых инструментах;
        # date_field сохранено ради совместимости с уже написанными вызовами.
        date_field=date_axis or date_field,
        date_from=date_from, date_to=date_to,
        counterparty_id=counterparty_id, counterparty_inn=counterparty_inn,
        source_ids=source_ids,
        confirmed_only=confirmed_only, limit=limit,
    )


def resolve_counterparty_tool(
    db: Session, *, query: str | None = None, inn: str | None = None,
    kpp: str | None = None, role: str | None = None,
) -> dict[str, Any]:
    """GATE E.2, раздел 7: найти контрагента по имени, алиасу или ИНН.

    Закрывает живой дефект: поиск по ИНН находил платежи, а поиск по имени
    «ИП Иванов Алексей» возвращал 0, потому что алиасов у контрагента не было,
    а canonical_name хранится с отчеством."""
    from app.services.canonical.counterparty_resolution import resolve_counterparty

    _check_role(role, "counterparty_detail")
    return resolve_counterparty(db, query=query, inn=inn, kpp=kpp)



# Набор колонок по умолчанию для выгрузки. Повторяет то, что казначейство
# видело в XLSM-книге, плюс поля, которых там не хватало для проверки:
# идентификатор задачи, ссылка, статус и провенанс.
_DEFAULT_EXPORT_COLUMNS: dict[str, list[str]] = {
    "financial": [
        "task_id", "pyrus_url", "form_id", "source_id", "source",
        "payment_date", "payment_order_number", "planned_payment_date", "due_date",
        "amount_total", "currency", "vat_rate", "vat_amount",
        "payment_purpose", "site_object", "expense_category", "cost_center",
        "counterparty", "counterparty_inn", "counterparty_kpp",
        "counterparty_id", "counterparty_match_method",
        "payer_legal_entity", "payer_legal_entity_raw", "payer_legal_entity_id",
        "payer_match_method", "current_responsible",
        "initiator", "current_step", "current_step_name",
        "current_approver", "approver_source",
        "payment_status", "amount_resolution_status", "amount_resolution_rule",
        "validation_status", "reconciliation_status", "confidence", "mapping_version",
    ],
    "financial_components": [
        "task_id", "pyrus_url", "payment_fact_id", "pyrus_field_id", "field_name",
        "raw_value", "amount", "currency", "semantic_role", "included_in_total",
        "exclusion_reason", "mapping_method", "confidence",
    ],
    "tasks": [
        "task_id", "business_domain", "source", "business_status",
        "create_date", "due_date", "close_date", "responsible_raw",
    ],
    "counterparties": [
        "canonical_name", "inn", "kpp", "match_status", "occurrences",
    ],
}


def _json_dumps_stable(obj: dict) -> str:
    import json as _json

    return _json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)


def _export_employee_register(
    db: Session, *, fmt: str, limit: int = 5000
) -> dict[str, Any]:
    """GATE E.4D.1C.3, раздел 14: книга кадрового реестра из пяти листов."""
    import datetime as _dt

    from sqlalchemy import text as _text

    from app.services.artifacts import delivery
    from app.services.canonical import hr_master, hr_workbook

    now = _dt.datetime.now(_dt.UTC)
    register = hr_master.employee_register(db)
    headcount = hr_master.headcount_truth(db)

    hr_sources = [dict(r) for r in db.execute(_text(
        """
        SELECT s.pyrus_source_id AS form_id, s.id AS source_id, s.name,
               s.governance_status,
               count(DISTINCT ts.task_id) AS "задач",
               (SELECT count(*) FROM form_schema_snapshots f
                 WHERE f.form_id = s.pyrus_source_id) AS "снимок",
               (SELECT count(*) FROM field_mappings fm
                 WHERE fm.source_id = s.id) AS "маппингов"
        FROM pyrus_sources s
        LEFT JOIN pyrus_task_sources ts ON ts.source_id = s.id
        WHERE s.source_type = 'FORM'
          AND s.pyrus_source_id = ANY(:ids)
        GROUP BY 1,2,3,4 ORDER BY 5 DESC
        """
    ), {"ids": [str(f) for f in (
        hr_master.FORM_EMPLOYEE_CARD, hr_master.FORM_ONBOARDING,
        hr_master.FORM_INTERVIEW, hr_master.FORM_TERMINATION_LINE,
        hr_master.FORM_TERMINATION_BYPASS, hr_master.FORM_TRANSFER,
    )]}).mappings()]
    for src in hr_sources:
        src["access_status"] = "ACCESS_READY" if src["снимок"] else "ACCESS_LOST"

    common = {
        "domain": "hr",
        "layout_used": "employee_register",
        "contract_version": register["contract_version"],
        "as_of": register["as_of"],
        "row_count": register["row_count"],
        # GATE E.4D.1C.3A.1: имена счётчиков разведены — «строк реестра» и
        # «различимых людей» это разные величины, и одно слово для обеих
        # давало владельцу два «количества сотрудников».
        "employee_register_row_count": register["employee_register_row_count"],
        "employee_observation_count": register["employee_observation_count"],
        "confirmed_unique_employee_count": register["confirmed_unique_employee_count"],
        "probable_identity_observation_count": register[
            "probable_identity_observation_count"],
        "probable_identity_cluster_count": register["probable_identity_cluster_count"],
        "duplicate_employee_card_count": register["duplicate_employee_card_count"],
        "unresolved_identity_count": register["unresolved_identity_count"],
        "unique_employee_entity_count": register["unique_employee_entity_count"],
        "row_semantics_counts": register["row_semantics_counts"],
        "metric_definitions": register["metric_definitions"],
        "headcount_warning": register["headcount_warning"],
        "by_confidence": register["by_confidence"],
        "coverage_percent": register["coverage_percent"],
        "salary_status": register["salary_status"],
        "generic_amount_used_as_salary": register["generic_amount_used_as_salary"],
        "headcount_status": headcount["headcount_status"],
        "confirmed_active_headcount": headcount["confirmed_active_headcount"],
        "probable_active_upper_bound": headcount["probable_active_upper_bound"],
        "user_defined_arithmetic_estimate": headcount["user_defined_arithmetic_estimate"],
        "estimate_classification": headcount["estimate_classification"],
        "sheet_names": list(hr_workbook.SHEET_ORDER),
    }

    if fmt == "json":
        return {**common, "rows": register["rows"][:limit]}

    payload = hr_workbook.render_hr_workbook(register, headcount, hr_sources)
    key_id, key_label = _current_key_identity()
    try:
        issued = delivery.create_artifact(
            db,
            content=payload,
            file_name=f"employee_register_{now.strftime('%Y%m%d_%H%M%S')}.xlsx",
            content_type=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            owner_identity=key_label or "mcp_v2",
            owner_key_id=key_id,
            purpose="hr_employee_register",
            details={
                "row_count": register["row_count"],
                "headcount_status": headcount["headcount_status"],
                "salary_status": register["salary_status"],
            },
        )
        # create_artifact только flush-ит: без commit строка откатывается при
        # закрытии сессии, файл остаётся на диске, а владелец получает
        # рабочую на вид ссылку, которая отдаёт ARTIFACT_NOT_FOUND. Найдено
        # живой приёмкой: ответ выглядел успешным, скачивание давало 404.
        db.commit()
    except delivery.ArtifactError as exc:
        db.rollback()
        return {
            **common,
            "error": "ARTIFACT_PERSISTENCE_FAILED",
            "detail": str(exc),
            "delivery_mode": "unavailable",
        }
    return {
        **common,
        "format": "xlsx",
        "size_bytes": issued.size_bytes,
        "artifact_id": issued.artifact_id,
        "secure_download_url": issued.download_url,
        "expires_at": issued.expires_at.isoformat(),
        "delivery_mode": "signed_url",
        "note": (
            "Численность из этого файла не выводится: см. лист «Провенанс». "
            "Оклад не заполняется — поле «Ставка» содержит сменную ставку."
        ),
    }


def _export_raw_pyrus(
    db: Session, *, fmt: str, layout: str,
    form_ids: list[int] | None, source_ids: list[int] | None,
    field_ids: list[str] | None, field_names: list[str] | None,
    include_unmapped: bool, include_archived: bool, limit: int,
) -> dict[str, Any]:
    """GATE E.4D.1C.3A: выгрузка сырых полей в raw_long или raw_wide."""
    import datetime as _dt

    from app.services.artifacts import delivery
    from app.services.canonical import raw_export
    from app.services.canonical import secret_redaction as redaction

    if layout not in raw_export.SUPPORTED_RAW_LAYOUTS:
        return {
            "error": (
                f"layout для сырой выгрузки должен быть одним из "
                f"{list(raw_export.SUPPORTED_RAW_LAYOUTS)}, получено {layout!r}"
            ),
            "supported_raw_layouts": list(raw_export.SUPPORTED_RAW_LAYOUTS),
        }

    payload = raw_export.build_raw_export(
        db, layout=layout, form_ids=form_ids, source_ids=source_ids,
        field_ids=field_ids, field_names=field_names,
        include_unmapped=include_unmapped, include_archived=include_archived,
        limit=limit,
    )
    # Сырые значения — самая вероятная дорога для утечки пароля из
    # комментария или поля: режем до того, как они попадут в файл.
    payload = redaction.redact_tool_response(payload, location="raw_export")

    meta_keys = (
        "layout_used", "data_scope_used", "row_count", "value_column_count",
        "tasks_scanned", "tasks_without_raw_payload", "mapped_field_rows",
        "unmapped_field_rows", "truncated", "limit_applied",
        "contract_version", "parser_version", "as_of", "generated_at",
        "sheet_names", "semantic_name_collisions", "field_selection",
        "secret_redaction",
    )
    common = {k: payload[k] for k in meta_keys if k in payload}
    common["domain"] = "raw_pyrus"
    common["supported_raw_layouts"] = list(raw_export.SUPPORTED_RAW_LAYOUTS)

    if fmt == "json":
        rows = payload["wide"]["rows"] if layout == raw_export.LAYOUT_RAW_WIDE             else payload["rows"]
        return {**common, "rows": rows[:limit]}

    content = raw_export.render_raw_workbook(payload, layout=layout)
    now = _dt.datetime.now(_dt.UTC)
    key_id, key_label = _current_key_identity()
    try:
        issued = delivery.create_artifact(
            db,
            content=content,
            file_name=f"raw_pyrus_{layout}_{now.strftime('%Y%m%d_%H%M%S')}.xlsx",
            content_type=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            owner_identity=key_label or "mcp_v2",
            owner_key_id=key_id,
            purpose="raw_pyrus_export",
            details={"layout": layout, "row_count": payload["row_count"]},
        )
        db.commit()
    except delivery.ArtifactError as exc:
        db.rollback()
        return {**common, "error": "ARTIFACT_PERSISTENCE_FAILED",
                "detail": str(exc), "delivery_mode": "unavailable"}

    return {
        **common,
        "format": "xlsx",
        "size_bytes": issued.size_bytes,
        "artifact_id": issued.artifact_id,
        "secure_download_url": issued.download_url,
        "expires_at": issued.expires_at.isoformat(),
        "delivery_mode": "signed_url",
    }


def export_dataset_tool(
    db: Session, *, domain: str = "financial", format: str = "xlsx",
    date_axis: str = "payment_date", date_from: str | None = None,
    date_to: str | None = None, source_ids: list[int] | None = None,
    counterparty_inn: str | None = None, currency: str | None = None,
    payment_status: str | None = None, columns: list[str] | None = None,
    profile: str = "canonical", limit: int = 5000, role: str | None = None,
    data_scope: str = "canonical_owner_all", layout: str = "canonical",
    explicit_source_ids: list[int] | None = None,
    explicit_form_ids: list[int] | None = None,
    requested_field_ids: list[str] | None = None,
    requested_field_names: list[str] | None = None,
    include_unmapped: bool = True,
    include_archived: bool = False,
) -> dict[str, Any]:
    """GATE E.4C: выгрузка файлом по подписанной ссылке, из ОДНОЙ витрины.

    ЧТО БЫЛО СЛОМАНО. Инструмент строил собственный запрос через
    dataset_builder и применял к датам полуинтервал [date_from, date_to).
    Колонка payment_date хранится ровно в 00:00:00, поэтому однодневный
    запрос давал условие `>= 21-е AND < 21-е` — пустое множество: реестр
    возвращал 18 строк, выгрузка на тех же параметрах ноль. Диапазон в
    месяц при этом молча терял последний день.

    ЧТО СЕЙЧАС. Строки берутся из payment_export.fetch_payment_rows —
    того же canonical_payment_view, которым пользуется реестр. Равенство
    множеств задач, числа строк и итогов по валютам выполняется по
    построению, а не проверяется постфактум.

    Файл больше не возвращается base64: он сохраняется и отдаётся по
    одноразовой временной ссылке (раздел 9).
    """
    import datetime as _dt

    from app.integrations.mcp_v2.context import get_current_identity_id
    from app.services.artifacts import delivery
    from app.services.canonical import canonical_payment_view as cpv
    from app.services.canonical import export_columns, payment_export

    if domain in ("financial", "financial_components", "counterparties"):
        _check_role(role, f"dataset_domain_{domain}")

    fmt = (format or "xlsx").lower()
    if fmt not in ("xlsx", "csv", "json"):
        return {"error": f"format должен быть xlsx|csv|json, получено {format!r}"}

    # GATE E.4D.1C.3, раздел 14: кадровый реестр идёт тем же артефактным
    # конвейером, что и финансовая выгрузка, — владелец получает файл по
    # подписанной ссылке, а не текст в чате, который потом печатают как
    # официальный документ.
    if domain == "hr" and layout == "employee_register":
        return _export_employee_register(db, fmt=fmt, limit=limit)

    # GATE E.4D.1C.3A, разделы 2/3: сырые поля Pyrus тем же артефактным
    # конвейером. Каноническая разметка не является условием чтения: поле
    # без подтверждённой роли доступно, но ролью не наделяется.
    if domain == "raw_pyrus" or data_scope == "raw_pyrus_forms":
        return _export_raw_pyrus(
            db, fmt=fmt, layout=layout,
            form_ids=explicit_form_ids, source_ids=explicit_source_ids,
            field_ids=requested_field_ids, field_names=requested_field_names,
            include_unmapped=include_unmapped, include_archived=include_archived,
            limit=limit,
        )

    if domain != "financial":
        return _export_non_financial(
            db, domain=domain, fmt=fmt, date_from=date_from, date_to=date_to,
            source_ids=source_ids, columns=columns, limit=limit, role=role,
        )

    # Колонки: владелец не обязан перечислять их, чтобы получить файл.
    applied_aliases: dict[str, str] = {}
    if not columns:
        selected = export_columns.default_columns()
    else:
        selected, invalid, applied_aliases = export_columns.validate(columns)
        if invalid:
            return {
                "error": f"неизвестные колонки: {invalid}",
                "invalid_columns": invalid,
                "available_columns": export_columns.available_columns(),
                "accepted_aliases": dict(export_columns.COLUMN_ALIASES),
            }

    # GATE E.4D.1C, раздел 2: область данных и раскладка независимы.
    # Раскладка задаёт КОЛОНКИ, область — СТРОКИ; связывать их значит
    # молча сужать данные при просьбе «покажи в привычном виде».
    from app.services.canonical import export_profiles

    if layout not in export_profiles.SUPPORTED_LAYOUTS:
        return {
            "error": f"layout должен быть одним из {list(export_profiles.SUPPORTED_LAYOUTS)}",
            "supported_layouts": list(export_profiles.SUPPORTED_LAYOUTS),
        }
    scope_info = export_profiles.resolve_data_scope(
        data_scope,
        explicit_source_ids=explicit_source_ids,
        explicit_form_ids=explicit_form_ids,
    )
    if "error" in scope_info:
        return {**scope_info, "supported_data_scopes": list(export_profiles.SUPPORTED_DATA_SCOPES)}

    scope_source_ids = scope_info.get("source_ids") or (
        list(source_ids) if source_ids else None
    )
    scope_form_ids = scope_info.get("form_ids")

    try:
        query = cpv.PaymentQuery(
            date_axis=date_axis,
            date_from=date_from,
            date_to=date_to,
            source_ids=scope_source_ids,
            form_ids=scope_form_ids,
            counterparty_inn=counterparty_inn,
            currencies=[currency] if currency else None,
            statuses=[payment_status] if payment_status else None,
            profile=profile,
            limit=min(limit, 5000),
            requested_date_axis=date_axis,
        )
        result = payment_export.fetch_payment_rows(
            db, query, role=role, external_identity_id=get_current_identity_id()
        )
    except cpv.DateFilterError as exc:
        return {"error": str(exc)}
    except ValueError as exc:
        return {"error": str(exc)}

    rows = [export_columns.project(r, selected) for r in result["rows"]]
    now = _dt.datetime.now(_dt.UTC)
    stamp = now.strftime("%Y-%m-%d")

    filters_applied = {
        "profile": profile,
        "date_axis": result["date_axis_used"],
        "date_from": date_from,
        "date_to": date_to,
        "counterparty_inn": counterparty_inn,
        "currency": currency,
        "payment_status": payment_status,
        "source_ids": sorted(source_ids) if source_ids else None,
    }
    dataset = {
        "domain": domain,
        "rows": rows,
        "row_count": result["row_count"],
        "columns": selected,
        "scope": result["scope"],
        "date_axis_used": result["date_axis_used"],
        "metric_version": result["metric_version"],
        "mapping_version": result.get("row_contract_version"),
        "filters_applied": filters_applied,
        "external_reconciliation_available": False,
    }

    # --- покрытие по источникам (раздел 4) --------------------------------
    source_rows = db.execute(
        text(
            """
            SELECT s.id AS source_id, s.pyrus_source_id AS form_id, s.name AS source_name,
                   s.enabled, s.owner_access_enabled, s.raw_sync_enabled,
                   count(pf.id) AS payment_fact_count
            FROM pyrus_sources s
            LEFT JOIN payment_facts pf ON pf.source_id = s.id
            WHERE s.id = ANY(:ids)
            GROUP BY 1,2,3,4,5,6 ORDER BY 7 DESC
            """
        ),
        {"ids": sorted({r["source_id"] for r in result["rows"] if r.get("source_id")})},
    ).mappings().all()
    source_coverage = [
        {
            "source_id": r["source_id"], "form_id": r["form_id"],
            "source_name": r["source_name"],
            "access_status": "available" if r["owner_access_enabled"] else "no_owner_access",
            "raw_sync_status": "enabled" if r["raw_sync_enabled"] else "disabled",
            "canonical_status": "enabled" if r["enabled"] else "disabled",
            "payment_fact_count": r["payment_fact_count"],
            "included_reason": "в выборке по заданной области данных",
            "excluded_reason": None,
        }
        for r in source_rows
    ]
    blocked = db.execute(
        text(
            "SELECT count(*) FROM pyrus_sources "
            "WHERE owner_access_enabled = false AND enabled = true"
        )
    ).scalar_one()
    completeness = "PARTIAL_SOURCE_COVERAGE" if blocked else "FULL_SOURCE_COVERAGE"

    # --- расхождения (раздел 4) -------------------------------------------
    # Считаются всегда, а не только для xlsx: их сводка входит в ответ
    # инструмента, каким бы ни был формат выгрузки.
    from app.services.canonical import reconciliation

    discrepancies, reconciliation_summary = reconciliation.build_discrepancies(
        db,
        rows=result["rows"],
        layout=layout,
        source_coverage=source_coverage,
        blocked_count=blocked,
        reference_requested=False,
    )

    sheet_names = list(export_profiles.SHEET_ORDER)
    if fmt == "xlsx":
        from app.services.canonical.export_workbook import render_workbook

        payload = render_workbook(
            rows=result["rows"],
            layout=layout,
            meta={
                "scope": result["scope"],
                "data_scope_used": scope_info["data_scope_used"],
                "layout_used": layout,
                "date_axis_used": result["date_axis_used"],
                "boundary_semantics": "inclusive/inclusive",
                "metric_version": result["metric_version"],
                "row_contract_version": result.get("row_contract_version"),
                "query_hash": result["query_hash"],
                "task_ids_hash": result["task_ids_hash"],
                "row_count": result["row_count"],
                "generated_at": now.isoformat(),
                "filters_applied": filters_applied,
            },
            source_coverage=source_coverage,
            discrepancies=discrepancies,
        )
        content_type = (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
    elif fmt == "csv":
        from app.services.canonical.dataset_builder import render_csv

        payload = render_csv(
            {**dataset, "rows": [payment_export.serialize_row(r) for r in rows]}
        ).encode("utf-8-sig")
        content_type = "text/csv; charset=utf-8"
        sheet_names = []
    else:
        import json as _json

        payload = _json.dumps(
            [payment_export.serialize_row(r) for r in rows], ensure_ascii=False
        ).encode("utf-8")
        content_type = "application/json"
        sheet_names = []

    file_name = f"{domain}_{stamp}.{fmt}"
    identity = get_current_identity_id()
    key_id, key_label = _current_key_identity()
    try:
        issued = delivery.create_artifact(
            db,
            content=payload,
            file_name=file_name,
            content_type=content_type,
            owner_identity=key_label or (str(identity) if identity else "mcp_v2"),
            owner_key_id=key_id,
            purpose="financial_export",
            details={
                "query_hash": result["query_hash"],
                "task_ids_hash": result["task_ids_hash"],
                "row_count": result["row_count"],
                "totals_by_currency": result["totals_by_currency"],
                "filters_applied": filters_applied,
            },
        )
        db.commit()
    except delivery.ArtifactPersistenceError as exc:
        # GATE E.4C.2, раздел 4: неработающую ссылку возвращать нельзя.
        # Владелец уже получал URL, который отдавал
        # ARTIFACT_CONTENT_MISSING, — честный отказ полезнее.
        db.rollback()
        return {
            "error": "ARTIFACT_PERSISTENCE_FAILED",
            "detail": str(exc),
            "delivery_mode": "unavailable",
            "row_count": result["row_count"],
            "query_hash": result["query_hash"],
            "task_ids_hash": result["task_ids_hash"],
            "totals_by_currency": result["totals_by_currency"],
        }
    except delivery.ArtifactError as exc:
        db.rollback()
        return {"error": str(exc), "delivery_mode": "unavailable"}

    from app.integrations.mcp_v2 import tool_audit

    tool_audit.record_tool_metrics(
        query_hash=result["query_hash"],
        task_ids_hash=result["task_ids_hash"],
        row_count=result["row_count"],
        date_axis_used=result["date_axis_used"],
        artifact_id=issued.artifact_id,
        columns_count=len(selected),
    )

    return {
        "tool_called": "export_dataset",
        "file_name": issued.file_name,
        "content_type": content_type,
        "row_count": result["row_count"],
        "task_ids_hash": result["task_ids_hash"],
        "totals_by_currency": result["totals_by_currency"],
        "query_hash": result["query_hash"],
        "generated_at": now.isoformat(),
        "expires_at": issued.expires_at.isoformat(),
        "secure_download_url": issued.download_url,
        "delivery_mode": "signed_url",
        "sheet_names": sheet_names,
        "scope": result["scope"],
        "as_of": now.isoformat(),
        "profile": profile,
        "requested_data_scope": data_scope,
        "data_scope_used": scope_info["data_scope_used"],
        "data_scope_explanation": scope_info["explanation"],
        "requested_layout": layout,
        "layout_used": layout,
        "source_count_used": len(source_coverage),
        "source_count_blocked": blocked,
        "completeness_status": completeness,
        # Раздел 8: контракт сверки виден в ответе, а не только в файле.
        "reconciliation_requested": reconciliation_summary["reconciliation_requested"],
        "reconciliation_reference": reconciliation_summary["reconciliation_reference"],
        "reconciliation_status": reconciliation_summary["reconciliation_status"],
        "discrepancy_count_total": reconciliation_summary["discrepancy_count_total"],
        "discrepancy_counts_by_class": reconciliation_summary["discrepancy_counts_by_class"],
        "hub_defect_count": reconciliation_summary["hub_defect_count"],
        "coverage_status": "FULL_MATRIX_BOTH_LAYOUTS" if fmt == "xlsx" else "NOT_IN_THIS_FORMAT",
        "coverage_sheet_present": fmt == "xlsx",
        "discrepancy_sheet_present": fmt == "xlsx",
        "boundary_semantics": "inclusive/inclusive",
        "date_axis_used": result["date_axis_used"],
        "requested_date_axis": result["requested_date_axis"],
        "filters_applied": filters_applied,
        "columns": selected,
        "accepted_aliases": applied_aliases or None,
        "size_bytes": issued.size_bytes,
        "artifact_id": issued.artifact_id,
        "row_contract_version": result["row_contract_version"],
        "note": (
            "Ссылка одноразовая и живёт до expires_at. Файл собран той же "
            "выборкой, что и get_payment_register: query_hash и task_ids_hash "
            "совпадают при одинаковых фильтрах."
        ),
    }


def _current_key_identity() -> tuple[int | None, str | None]:
    """ID и подпись текущего API-ключа. Сам ключ не читается и не хранится."""
    from app.integrations.mcp_v2.context import get_current_api_key_context

    ctx = get_current_api_key_context()
    if ctx is None:
        return None, None
    key_id = ctx.api_key_id
    label = ctx.api_key_prefix or ctx.subject
    return (int(key_id) if key_id is not None else None), (str(label) if label else None)


def _export_non_financial(
    db: Session, *, domain: str, fmt: str, date_from: str | None, date_to: str | None,
    source_ids: list[int] | None, columns: list[str] | None, limit: int,
    role: str | None,
) -> dict[str, Any]:
    """Прочие домены — прежним путём через dataset_builder.

    Канонический платёжный слой существует только для финансов; тянуть
    задачи и контрагентов через него было бы подгонкой. Границы дат при
    этом считаются общей функцией parse_period_bounds, поэтому дефект
    полуинтервала не возвращается и здесь.
    """
    import base64
    import datetime as _dt

    from app.integrations.mcp_v2.context import get_current_identity_id
    from app.services.canonical.dataset_builder import (
        DATASET_SCHEMAS,
        FIELD_ALIASES,
        DatasetRequest,
        build_dataset,
        parse_period_bounds,
        render_csv,
        render_xlsx,
        validate_columns,
    )

    if not columns:
        columns = _DEFAULT_EXPORT_COLUMNS.get(domain)
    else:
        schema = DATASET_SCHEMAS.get(domain)
        if schema is not None:
            resolved, invalid = validate_columns(schema, columns)
            if invalid:
                return {
                    "error": f"неизвестные колонки: {invalid}",
                    "invalid_columns": invalid,
                    "available_columns": sorted(schema["fields"]),
                    "accepted_aliases": {
                        k: v for k, v in FIELD_ALIASES.items() if v in schema["fields"]
                    },
                }
            columns = resolved

    period_start, period_end = parse_period_bounds(date_from, date_to)
    try:
        dataset = build_dataset(
            db,
            DatasetRequest(
                domain=domain, fields=columns or [],
                period_start=period_start, period_end=period_end,
                limit=min(limit, 5000),
            ),
            role=role,
            external_identity_id=get_current_identity_id(),
        )
    except DatasetBuilderError as exc:
        return {"error": str(exc), "hint": _DATASET_FILTER_HINT}
    except ValueError as exc:
        return {"error": str(exc)}

    if source_ids:
        allowed = set(source_ids)
        dataset["rows"] = [r for r in dataset["rows"] if r.get("source_id") in allowed]
        dataset["row_count"] = len(dataset["rows"])

    now = _dt.datetime.now(_dt.UTC)
    if fmt == "xlsx":
        payload = render_xlsx(dataset)
        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    elif fmt == "csv":
        payload = render_csv(dataset).encode("utf-8-sig")
        content_type = "text/csv; charset=utf-8"
    else:
        import json as _json

        payload = _json.dumps(dataset["rows"], ensure_ascii=False, default=str).encode("utf-8")
        content_type = "application/json"

    return {
        "tool_called": "export_dataset",
        "file_name": f"{domain}_{now.strftime('%Y-%m-%d')}.{fmt}",
        "content_type": content_type,
        "row_count": dataset["row_count"],
        "generated_at": now.isoformat(),
        "scope": "PYRUS_ONLY",
        "delivery_mode": "content_base64",
        "content_base64": base64.b64encode(payload).decode("ascii"),
        "size_bytes": len(payload),
        "note": (
            "Домен вне канонического платёжного слоя: подписанная ссылка "
            "реализована для financial, здесь файл встроен как base64."
        ),
    }


def get_coverage_manifest_tool(db: Session, *, role: str | None = None) -> dict[str, Any]:
    """GATE E.2, раздел 15: что Hub знает и чего НЕ знает по Pyrus API."""
    from app.services.coverage_manifest import build_coverage_manifest

    return build_coverage_manifest(db)


def get_counterparty_overview_tool(db: Session, *, counterparty_id: int, role: str | None = None) -> dict[str, Any]:
    """Раздел 2 Этапа G6.4: financial_by_currency фильтруется по
    allowed_source_ids ДО агрегации (SUM/COUNT) — запрещённые источники не
    влияют на суммы контрагента, даже если сам контрагент виден."""
    from app.integrations.mcp_v2.context import get_current_identity_id
    from app.services.auth.query_scope import get_allowed_source_ids, source_scope_sql

    _check_role(role, "counterparty_detail")
    cp = db.execute(
        text("SELECT id, inn, kpp, raw_name, canonical_name, match_status, occurrences FROM counterparties WHERE id = :id"),
        {"id": counterparty_id},
    ).mappings().first()
    if cp is None:
        return {"error": f"counterparty {counterparty_id} не найден"}
    aliases = db.execute(
        text("SELECT source_name, normalized_name, occurrences FROM counterparty_aliases WHERE counterparty_id = :id"),
        {"id": counterparty_id},
    ).mappings().all()
    conditions = ["counterparty_id = :id", "validation_status = 'valid'"]
    params: dict[str, Any] = {"id": counterparty_id}
    if role is not None:
        scope = get_allowed_source_ids(db, role, external_identity_id=get_current_identity_id())
        sql, scope_params = source_scope_sql(scope, column="source_id")
        conditions.append(sql)
        params.update(scope_params)
    financial = db.execute(
        text(
            f"SELECT currency, sum(amount_numeric) AS total, count(*) AS fact_count "
            f"FROM financial_facts WHERE {' AND '.join(conditions)} GROUP BY currency"
        ),
        params,
    ).mappings().all()
    return {
        "counterparty": dict(cp),
        "aliases": [dict(a) for a in aliases],
        "financial_by_currency": [dict(f) for f in financial],
    }


def get_data_quality_tool(db: Session) -> dict[str, Any]:
    from app.integrations.mcp_v2.context import get_current_identity_id, get_current_role
    from app.services.canonical.marts import get_data_quality_overview

    return get_data_quality_overview(
        db, role=get_current_role(), external_identity_id=get_current_identity_id()
    )


def build_dataset_tool(
    db: Session, *, domain: str, fields: list[str], filters: list[dict[str, Any]] | None = None,
    group_by: list[str] | None = None, aggregations: list[list[str]] | None = None,
    limit: int = 100, role: str | None = None,
) -> dict[str, Any]:
    """Раздел 22: для табличных выборок/группировок, НЕ для произвольного SQL.
    Раздел 2 Этапа G6.4: source-level фильтрация ДО агрегации для
    tasks/financial/sources доменов (см. dataset_builder._DOMAIN_SOURCE_COLUMN)."""
    from app.integrations.mcp_v2.context import get_current_identity_id

    if domain in ("financial", "counterparties"):
        _check_role(role, f"dataset_domain_{domain}")
    try:
        parsed_filters = _parse_dataset_filters(filters)
        request = DatasetRequest(
            domain=domain, fields=fields,
            filters=parsed_filters,
            group_by=group_by or [], aggregations=[(a[0], a[1]) for a in (aggregations or [])],
            limit=min(limit, 500),
        )
        return build_dataset(db, request, role=role, external_identity_id=get_current_identity_id())
    except DatasetBuilderError as exc:
        return {"error": str(exc), "hint": _DATASET_FILTER_HINT}


# Внешняя модель не видит наш dataclass и пишет ключи как ей естественно:
# op вместо operator, column/name вместо field. Раньше build_dataset_tool
# делал f["field"] напрямую, ловил только DatasetBuilderError, и KeyError
# уходил наружу как «('field')» — сообщение, по которому невозможно понять,
# что именно не так. В ChatGPT это выглядело как «внутренняя ошибка Hub»,
# и модель отказывалась строить реестр, хотя данные были на месте.
_FIELD_KEYS = ("field", "name", "column", "field_name")
_OPERATOR_KEYS = ("operator", "op", "comparison", "comparator")
_VALUE_KEYS = ("value", "val", "values")

_DATASET_FILTER_HINT = (
    "filters — список объектов вида "
    '{"field": "<имя поля>", "operator": "eq|ne|gt|gte|lt|lte|in|contains|is_null", '
    '"value": <значение>}. Принимаются также ключи name/column вместо field и '
    "op вместо operator. Список допустимых полей домена возвращает сама ошибка "
    "валидации; для финансового домена ось даты — payment_date, "
    "planned_payment_date, due_date, payment_order_date или task_created."
)


def _parse_dataset_filters(filters: list[dict[str, Any]] | None) -> list[DatasetFilter]:
    """Разбирает фильтры терпимо к именам ключей и с внятной ошибкой.

    Терпимость здесь не косметика: инструмент вызывает языковая модель по
    описанию, а описание не содержало точной формы объекта. Любое разумное
    написание, кроме единственно верного, роняло вызов без объяснения.
    """
    parsed: list[DatasetFilter] = []
    for index, raw in enumerate(filters or []):
        if not isinstance(raw, dict):
            raise DatasetBuilderError(
                f"filters[{index}] должен быть объектом, получено {type(raw).__name__}. "
                + _DATASET_FILTER_HINT
            )
        field = next((raw[k] for k in _FIELD_KEYS if k in raw), None)
        operator = next((raw[k] for k in _OPERATOR_KEYS if k in raw), None)
        has_value = any(k in raw for k in _VALUE_KEYS)
        value = next((raw[k] for k in _VALUE_KEYS if k in raw), None)

        if field is None:
            raise DatasetBuilderError(
                f"filters[{index}]: не указано поле (ключи {list(raw)}). " + _DATASET_FILTER_HINT
            )
        if operator is None:
            # Умолчание разумно и однозначно: «поле = значение».
            operator = "in" if isinstance(value, list) else "eq"
        if not has_value and operator not in ("is_null", "is_not_null"):
            raise DatasetBuilderError(
                f"filters[{index}] ({field}): не указано значение. " + _DATASET_FILTER_HINT
            )
        parsed.append(DatasetFilter(str(field), str(operator), value))
    return parsed


def get_lineage_tool(db: Session, *, entity_type: str, entity_id: int, role: str | None = None) -> dict[str, Any]:
    if entity_type in ("financial_fact", "counterparty"):
        _check_role(role, "lineage")
    try:
        return get_fact_lineage(db, entity_type=entity_type, entity_id=entity_id)
    except LineageError as exc:
        return {"error": str(exc)}


def get_metric_lineage_tool(
    db: Session, *, metric_id: str, limit: int = 20, offset: int = 0, role: str | None = None
) -> dict[str, Any]:
    """Раздел G5-финал/6: используй, когда пользователь спрашивает 'откуда
    взялась эта цифра', 'на каких задачах основан вывод', 'покажи документы
    для этой суммы', 'почему указано столько просроченных', 'как рассчитан
    показатель'. metric_id получают из ответов get_company_overview/
    get_domain_overview (когда витрина отдаёт его вместе с показателем)."""
    from app.integrations.mcp_v2.context import get_current_identity_id
    from app.services.canonical.metric_lineage import (
        MetricLineageError,
        decode_metric_id,
        get_metric_lineage,
    )

    try:
        decoded = decode_metric_id(metric_id)
    except MetricLineageError as exc:
        return {"error": str(exc)}
    if decoded.get("metric_type") == "financial_sum":
        _check_role(role, "financial_detail")
    try:
        return get_metric_lineage(
            db, metric_id, limit=min(limit, 200), offset=offset,
            role=role, external_identity_id=get_current_identity_id(),
        )
    except MetricLineageError as exc:
        return {"error": str(exc)}


# compare_periods_tool с явными периодами (для "сравни текущий месяц с предыдущим" и т.п.)
def compare_periods_explicit_tool(
    db: Session, *, period_a_start: str, period_a_end: str, period_b_start: str, period_b_end: str,
) -> dict[str, Any]:
    import datetime

    from app.integrations.mcp_v2.context import get_current_identity_id, get_current_role

    return compare_periods(
        db,
        period_a_start=datetime.datetime.fromisoformat(period_a_start),
        period_a_end=datetime.datetime.fromisoformat(period_a_end),
        period_b_start=datetime.datetime.fromisoformat(period_b_start),
        period_b_end=datetime.datetime.fromisoformat(period_b_end),
        role=get_current_role(), external_identity_id=get_current_identity_id(),
    )


# --- GATE E.4D: доказательные инструменты ---------------------------------


def compare_payment_tasks_tool(
    db: Session, *, left_task_id: int, right_task_id: int, role: str | None = None
) -> dict[str, Any]:
    """GATE E.4D, раздел 6: являются ли два платежа дублем.

    Решение принимается по ПОЛНОМУ контексту задач, а не по совпадению
    суммы, даты и плательщика. Живой инцидент: 7000000001 и 7000000001 были
    названы дублем именно по этим трём полям, тогда как это арендная плата
    по одному договору за разные кварталы с разными номерами ПП.
    """
    from app.services.canonical.payment_duplicates import compare_task_pair

    _check_role(role, "dataset_domain_financial")
    result = compare_task_pair(db, int(left_task_id), int(right_task_id))
    if isinstance(result, dict):
        return result
    payload = result.as_dict()
    payload["note"] = (
        "Совпадение суммы, даты и плательщика — повод проверить, а не вывод. "
        "Дубль подтверждается только совпадением основания: период, договор, "
        "номер платёжного поручения."
    )
    return payload


def find_similar_payments_tool(
    db: Session, *, task_id: int, limit: int = 20, role: str | None = None
) -> dict[str, Any]:
    """Кандидаты на дубль для задачи — каждый с обоснованным решением."""
    from app.services.canonical.payment_duplicates import find_similar_payments

    _check_role(role, "dataset_domain_financial")
    return find_similar_payments(db, int(task_id), limit=min(int(limit), 50))


def get_task_evidence_tool(
    db: Session, *, task_id: int, role: str | None = None
) -> dict[str, Any]:
    """GATE E.4D, раздел 2: полный контекст задачи с честными пробелами."""
    from app.services.canonical.task_evidence import build_task_evidence_bundle

    _check_role(role, "task_detail")
    bundle = build_task_evidence_bundle(db, int(task_id))
    if bundle is None:
        return {"error": "TASK_NOT_FOUND", "task_id": task_id}
    data = bundle.as_dict()
    # Комментарии и поля могут быть объёмными: наружу отдаём всё, но
    # предупреждаем о размере, чтобы потребитель не обрезал молча.
    data["note"] = (
        "evidence_completeness показывает, чего НЕ хватает. "
        "DOCUMENT_NOT_PROCESSED_YET означает «ещё не разобрано», а не "
        "«документа нет» — на выводы это влияет по-разному."
    )
    return data


def get_hr_funnel_tool(
    db: Session, *, date_from: str | None = None, date_to: str | None = None,
    role: str | None = None,
) -> dict[str, Any]:
    """GATE E.4D, раздел 8: воронка кандидатов без выдуманных исходов."""
    from app.services.canonical.hr_lifecycle import candidate_funnel

    _check_role(role, "workload")
    return candidate_funnel(db, date_from=date_from, date_to=date_to)


def get_headcount_tool(
    db: Session, *, as_of: str | None = None, role: str | None = None
) -> dict[str, Any]:
    """GATE E.4D, раздел 9: численность с честным «не подтверждено»."""
    from app.services.canonical.hr_lifecycle import headcount_as_of

    _check_role(role, "workload")
    return headcount_as_of(db, as_of=as_of)


def get_payroll_coverage_tool(db: Session, *, role: str | None = None) -> dict[str, Any]:
    """GATE E.4D, раздел 10: есть ли в Pyrus факт выплаты зарплаты."""
    from app.services.canonical.hr_lifecycle import payroll_coverage

    _check_role(role, "dataset_domain_financial")
    return payroll_coverage(db)
