"""Этап G5B/G6.4, раздел 20/1: API v2 — auth (единый AuthorizationContext,
раздел 1 Этапа G6.4), unified error format, отдельность от MCP v1."""

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from tests.integration.conftest import V2ContextSetter, make_v2_context


def test_v2_endpoints_require_auth(client: TestClient) -> None:
    """Раздел 1: без Auth0 Bearer token (или общего технического
    INTEGRATION_API_KEY — он больше не принимается для API v2) — 401."""
    for path in [
        "/api/v2/executive/overview",
        "/api/v2/domains",
        "/api/v2/attention-required",
        "/api/v2/compare-periods?last_n_days=7",
        "/api/v2/data-quality",
        "/api/v2/finance/overview",
        "/api/v2/counterparties",
    ]:
        response = client.get(path)
        assert response.status_code == 401, path
        assert response.json()["error"]["code"] == "unauthorized"


def test_v2_integration_api_key_no_longer_grants_access(client: TestClient) -> None:
    """Раздел 1: 'запрещено в production... общий технический bearer как
    пользовательская identity' — INTEGRATION_API_KEY (v1 read-only ключ)
    НЕ должен давать доступ к API v2."""
    from app.core.config import get_settings

    headers = {"Authorization": f"Bearer {get_settings().integration_api_key}"}
    response = client.get("/api/v2/domains", headers=headers)
    assert response.status_code == 401


def test_v2_domains_list_with_auth(v2_owner_client: TestClient) -> None:
    response = v2_owner_client.get("/api/v2/domains")
    assert response.status_code == 200
    body = response.json()
    assert "domains" in body
    assert "named_marts" in body


def test_v2_executive_overview_shape(v2_owner_client: TestClient) -> None:
    response = v2_owner_client.get("/api/v2/executive/overview")
    assert response.status_code == 200
    body = response.json()
    assert "coverage_note" in body
    assert "не по всей компании" in body["coverage_note"]
    assert "limitations" in body


def test_v2_unknown_domain_returns_404_unified_format(v2_owner_client: TestClient) -> None:
    response = v2_owner_client.get("/api/v2/domains/несуществующий-домен/overview")
    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "not_found"
    assert "request_id" in body["error"]


def test_v2_compare_periods_requires_params(v2_owner_client: TestClient) -> None:
    response = v2_owner_client.get("/api/v2/compare-periods")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "bad_request"


def test_v2_compare_periods_last_n_days(v2_owner_client: TestClient) -> None:
    response = v2_owner_client.get("/api/v2/compare-periods?last_n_days=7")
    assert response.status_code == 200
    body = response.json()
    assert "delta" in body
    assert "warnings" in body


def test_v2_finance_overview_notes_currency_gap(v2_owner_client: TestClient) -> None:
    response = v2_owner_client.get("/api/v2/finance/overview")
    assert response.status_code == 200
    assert "валюта не подтверждена" in response.json()["note"]


def test_v2_finance_overview_denied_without_financial_access(
    client: TestClient, v2_context_override: V2ContextSetter, db_session: Session
) -> None:
    """Раздел 6 Этапа G6.3/G6.4: financial_access_level='none' -> 403,
    даже с валидной identity и разрешённым tool."""
    v2_context_override(make_v2_context(db_session, role="owners_office", financial_access_level="none"))
    response = client.get("/api/v2/finance/overview")
    assert response.status_code == 403


def test_v2_attention_required_shape(v2_owner_client: TestClient) -> None:
    response = v2_owner_client.get("/api/v2/attention-required?limit_per_reason=5")
    assert response.status_code == 200
    body = response.json()
    assert "items" in body
    assert "by_reason" in body


def test_v2_not_mounted_on_mcp_v1_server() -> None:
    """Раздел 20: API v2 — отдельные HTTP-эндпоинты основного приложения
    (app/main.py), НЕ часть MCP v1 (app/integrations/mcp/server.py,
    отдельный процесс/порт — раздел 21). Достаточно убедиться, что MCP v1
    модуль не импортирует и не регистрирует v2_business router."""
    import inspect

    from app.integrations.mcp import server as mcp_v1_server

    source = inspect.getsource(mcp_v1_server)
    assert "v2_business" not in source
    assert "api/v2" not in source


def test_operation_ids_include_v2_business_routes() -> None:
    from app.main import app

    openapi = app.openapi()
    operation_ids = {
        route.get("operationId")
        for path in openapi["paths"].values()
        for route in path.values()
        if isinstance(route, dict)
    }
    required = {
        "getExecutiveOverview",
        "listBusinessDomains",
        "getDomainOverview",
        "getAttentionRequired",
        "comparePeriods",
        "getDataQualityOverviewV2",
        "getFinanceOverview",
        "listCounterpartiesV2",
    }
    assert required <= operation_ids
