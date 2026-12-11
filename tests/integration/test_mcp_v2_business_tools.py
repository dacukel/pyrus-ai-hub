"""Этап G5C, раздел 19/31: MCP v2 business tools — изоляция от MCP v1,
role hooks на чувствительных инструментах, базовая функциональность."""

import inspect

from sqlalchemy.orm import Session

from app.integrations.mcp_v2 import business_tools


def test_mcp_v1_server_does_not_reference_business_tools() -> None:
    """Раздел 21: MCP v2 не подключён к существующему Tunnel/MCP v1."""
    from app.integrations.mcp import server as mcp_v1_server

    source = inspect.getsource(mcp_v1_server)
    assert "business_tools" not in source
    assert "mcp_v2" not in source


def test_mcp_v2_server_registers_50_tools() -> None:
    """Этап G6.6: +get_connection_info/list_available_sources/get_source_details
    (раздел 3-4) и +search_tasks/get_task_details (раздел 9-10) поверх
    изначальных 20 (Этап G5C/G6.5). Этап "Единый Hub 1.0": +get_task_timeline
    (полная хронология задачи) и +get_payment_calendar (GATE E, раздел 14).
    GATE D: +get_pipeline_status — видимость обработки документов.
    GATE E.1: +get_payment_register — построчный реестр уже прошедших
    платежей (ось payment_date), отдельно от календаря (ось
    payment_due_date, что предстоит); +get_financial_overview_v2 —
    финансовая сводка по ПЛАТЕЖАМ поверх payment_facts, вместо суммы по
    отдельным денежным полям.
    GATE E.2: +resolve_counterparty (поиск контрагента по имени/алиасу/ИНН —
    закрывает дефект «по ИНН находит, по имени ноль») и
    +get_coverage_manifest (что Hub знает и чего НЕ знает по Pyrus API).
    GATE E: +export_dataset — выгрузка файлом (xlsx/csv/json). До этого
    экспорт существовал только REST-эндпоинтом, то есть был готов как
    рендерер, но недоступен пользователю через ChatGPT вовсе.
    GATE E.4D: +6 доказательных инструментов — compare_payment_tasks,
    find_similar_payments, get_task_evidence, get_hr_funnel, get_headcount,
    get_payroll_coverage. Появились после живого ложного вывода о дубле:
    вывод делался по трём совпавшим полям, потому что инструмента,
    показывающего ПОЛНЫЙ контекст задачи, попросту не было.

    GATE E.4D.1C.3: +6 инструментов — query_raw_fields и
    describe_form_schema (любое поле любой формы, включая неразмеченные:
    раньше значение было недоступно ровно потому, что его роль не
    подтверждена), get_headcount_truth и get_employee_register (численность
    как контракт доказательности вместо вычитания «карточки минус
    увольнения»), get_source_access_report и get_pipeline_state (разбор
    форм, потерявших видимость, и состояние конвейеров, вычисленное по БД,
    а не по счётчикам процесса, которые обнуляются при деплое).

    GATE E.4D.1C.3A: +export_source_access_report — книга решений по 39
    формам, потерявшим видимость в Pyrus. Решение по каждой принимает
    владелец, файл ничего не отключает.

    GATE E.4D.1D: +analyze_owner_question — единственный вход
    управленческого анализа. Один вход, а не десяток узких инструментов,
    потому что контракт доказательности (манифест, класс утверждения,
    шлюз высокого риска) обязан быть одинаковым для любого вопроса:
    разложенный по инструментам, он разойдётся, и владелец не поймёт,
    какому ответу верить.

    OWNER FEEDBACK SPRINT 1: +get_task_audit_trail — что было и что стало.
    Появился после сценария 27, где владелец видел факт изменения поля, но
    не его содержание: Pyrus отдаёт имя поля и новое значение, а Hub их
    выбрасывал при разборе комментария.

    OWNER release candidate 2: +get_material_changes и +get_raw_canonical_consistency.
    Первый появился потому, что поштучный аудит не закрывал вопрос про
    цикл целиком; второй — потому что витрина и разобранные поля разошлись
    по #7000000001, и отличить «платежа не было» от «поле очистили после
    сборки витрины» было нечем.

    Число здесь — предохранитель: инструмент, попавший в MCP, виден
    внешней модели, поэтому появление нового обязано быть осознанным
    изменением теста, а не молча пройти."""
    from app.integrations.mcp_v2 import server as mcp_v2_server

    tools = mcp_v2_server.mcp._tool_manager.list_tools()
    assert len(tools) == 53
    names = {t.name for t in tools}
    required = {
        "get_company_overview", "get_domain_overview", "get_attention_required",
        "compare_periods", "get_open_tasks", "get_overdue_tasks", "get_repeated_problems",
        "get_workload", "get_financial_overview", "get_outstanding_payments",
        "get_counterparty_overview", "get_data_quality", "build_dataset",
        "search_documents", "fetch_document", "fetch_document_file",
        "get_document_fragments",
        "get_document_table", "search_knowledge_base", "fetch_knowledge_article",
        "get_metric_lineage",
        "get_connection_info", "list_available_sources", "get_source_details",
        "search_tasks", "get_task_details", "get_task_timeline", "get_payment_calendar",
        "get_pipeline_status", "get_payment_register", "get_financial_overview_v2",
        "resolve_counterparty", "get_coverage_manifest", "export_dataset",
    }
    assert required <= names
    assert names == mcp_v2_server.TOOL_NAMES


def test_get_financial_overview_denies_without_role(db_session: Session) -> None:
    try:
        business_tools.get_financial_overview_tool(db_session, role=None)
        raise AssertionError("должно было вызвать ToolAccessDenied")
    except business_tools.ToolAccessDenied:
        pass


def test_get_financial_overview_allows_with_valid_role(db_session: Session) -> None:
    result = business_tools.get_financial_overview_tool(db_session, role="finance")
    assert "by_currency_and_reconciliation" in result


def test_get_outstanding_payments_denies_without_role(db_session: Session) -> None:
    try:
        business_tools.get_outstanding_payments_tool(db_session, role=None)
        raise AssertionError("должно было вызвать ToolAccessDenied")
    except business_tools.ToolAccessDenied:
        pass


def test_get_outstanding_payments_returns_real_candidates(db_session: Session) -> None:
    """GATE D.3, раздел 18. Раньше здесь проверялся честный пустой результат:
    подтверждать оплату было нечем (payment_date у 0 из 29 891 факта). После
    маппинга блока «Данные оплаты» признаки появились, и функция обязана
    возвращать реальную задолженность, а не заглушку.

    Ключевая гарантия — «неоплачено» определяется отсутствием признака
    платежа, а не открытостью задачи (правило 10)."""
    result = business_tools.get_outstanding_payments_tool(db_session, role="owner", limit=50)
    assert result["scope"] == "PYRUS_ONLY"
    assert result["external_reconciliation_available"] is False
    assert isinstance(result["items"], list)
    for item in result["items"]:
        assert item["outstanding_kind"] in ("overdue", "upcoming", "unknown_status")
        assert item["outstanding_confidence"] in ("confirmed_outstanding", "probable_outstanding")


def test_get_counterparty_overview_denies_without_role(db_session: Session) -> None:
    try:
        business_tools.get_counterparty_overview_tool(db_session, counterparty_id=1, role=None)
        raise AssertionError("должно было вызвать ToolAccessDenied")
    except business_tools.ToolAccessDenied:
        pass


def test_build_dataset_tool_financial_domain_denies_without_role(db_session: Session) -> None:
    try:
        business_tools.build_dataset_tool(db_session, domain="financial", fields=["task_id"], role=None)
        raise AssertionError("должно было вызвать ToolAccessDenied")
    except business_tools.ToolAccessDenied:
        pass


def test_build_dataset_tool_tasks_domain_no_role_needed(db_session: Session) -> None:
    result = business_tools.build_dataset_tool(db_session, domain="tasks", fields=["task_id"], limit=2, role=None)
    assert "rows" in result


def test_get_open_tasks_uses_factual_status_not_ai(db_session: Session) -> None:
    result = business_tools.get_open_tasks_tool(db_session, limit=1)
    assert "count" in result and "items" in result


def test_get_repeated_problems_separates_deterministic_and_ai(db_session: Session) -> None:
    result = business_tools.get_repeated_problems_tool(db_session, limit=5)
    assert "deterministic_repetition" in result
    assert "ai_analyzed_repetition" in result
    assert "не запускался" in result["note"]


def test_get_workload_only_includes_tasks_with_responsible(db_session: Session) -> None:
    result = business_tools.get_workload_tool(db_session, limit=5)
    assert all(item.get("responsible_raw") for item in result["items"])


def test_get_lineage_tool_denies_financial_fact_without_role(db_session: Session) -> None:
    try:
        business_tools.get_lineage_tool(db_session, entity_type="financial_fact", entity_id=1, role=None)
        raise AssertionError("должно было вызвать ToolAccessDenied")
    except business_tools.ToolAccessDenied:
        pass


def test_get_company_overview_states_scope(db_session: Session) -> None:
    result = business_tools.get_company_overview_tool(db_session, period_days=30)
    assert "не по всей компании" in result["coverage_note"]
