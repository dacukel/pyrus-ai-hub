"""Этап G5C/G6.4, раздел 17/26/19/1: identity/scope enforcement (default
deny), lineage и dataset builder эндпоинты API v2.

Раздел 1 Этапа G6.4 заменил старую X-Role-based capability-модель
(roles.py — сейчас реально достижима ТОЛЬКО для owner, остальные 9 ролей
`not_yet_approved`, назначить их себе через API невозможно) на единый
AuthorizationContext: для owner всё разрешено (ALL scope), для
приглашённых внешних пользователей — по invite.financial_access_level/
document_access_level/allowed_tools/allowed_domains. Тесты ниже проверяют
именно эту, реально достижимую в production модель."""

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from tests.integration.conftest import V2ContextSetter, make_v2_context


def test_finance_overview_denied_without_identity(client: TestClient) -> None:
    response = client.get("/api/v2/finance/overview")
    assert response.status_code == 401


def test_finance_overview_denied_with_none_financial_access(
    client: TestClient, v2_context_override: V2ContextSetter, db_session: Session
) -> None:
    v2_context_override(make_v2_context(db_session, role="owners_office", financial_access_level="none"))
    response = client.get("/api/v2/finance/overview")
    assert response.status_code == 403


def test_finance_overview_allowed_with_owner(v2_owner_client: TestClient) -> None:
    response = v2_owner_client.get("/api/v2/finance/overview")
    assert response.status_code == 200


def test_finance_overview_allowed_with_role_gated_invite(
    client: TestClient, v2_context_override: V2ContextSetter, db_session: Session
) -> None:
    v2_context_override(
        make_v2_context(
            db_session, role="owners_office", financial_access_level="role_gated",
            allowed_tools=frozenset({"get_financial_overview"}),
        )
    )
    response = client.get("/api/v2/finance/overview")
    assert response.status_code == 200


def test_counterparties_denied_without_identity(client: TestClient) -> None:
    response = client.get("/api/v2/counterparties")
    assert response.status_code == 401


def test_counterparties_allowed_with_owner(v2_owner_client: TestClient) -> None:
    response = v2_owner_client.get("/api/v2/counterparties")
    assert response.status_code == 200


def test_executive_overview_does_not_require_financial_access(v2_owner_client: TestClient) -> None:
    """executive/overview — не чувствительная capability, доступна owner'у
    без financial_access_level (раздел 6 Этапа G6.3: только tool/domain
    gate, не financial/document)."""
    response = v2_owner_client.get("/api/v2/executive/overview")
    assert response.status_code == 200


def test_lineage_financial_fact_denied_without_financial_access(
    client: TestClient, v2_context_override: V2ContextSetter, db_session: Session
) -> None:
    v2_context_override(
        make_v2_context(
            db_session, role="owners_office", financial_access_level="none",
            allowed_tools=frozenset({"get_fact_lineage"}),
        )
    )
    response = client.get("/api/v2/lineage/financial_fact/1")
    assert response.status_code == 403


def test_lineage_unknown_entity_type_returns_404(v2_owner_client: TestClient) -> None:
    response = v2_owner_client.get("/api/v2/lineage/not_a_type/1")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_dataset_build_tasks_domain_no_financial_access_needed(v2_owner_client: TestClient) -> None:
    response = v2_owner_client.post(
        "/api/v2/datasets/build", json={"domain": "tasks", "fields": ["task_id"], "limit": 3},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["domain"] == "tasks"
    assert body["row_count"] <= 3


def test_dataset_build_financial_domain_requires_financial_access(
    client: TestClient, v2_context_override: V2ContextSetter, db_session: Session
) -> None:
    v2_context_override(
        make_v2_context(
            db_session, role="owners_office", financial_access_level="none",
            allowed_tools=frozenset({"build_dataset"}), allowed_domains=frozenset({"financial"}),
        )
    )
    response = client.post(
        "/api/v2/datasets/build", json={"domain": "financial", "fields": ["task_id"], "limit": 3},
    )
    assert response.status_code == 403


def test_dataset_build_rejects_unknown_field(v2_owner_client: TestClient) -> None:
    response = v2_owner_client.post(
        "/api/v2/datasets/build", json={"domain": "tasks", "fields": ["not_a_real_field"], "limit": 3},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "bad_request"


def test_dataset_build_csv_format_returns_csv_content_type(v2_owner_client: TestClient) -> None:
    response = v2_owner_client.post(
        "/api/v2/datasets/build",
        json={"domain": "financial", "fields": ["task_id", "amount"], "limit": 2, "format": "csv"},
    )
    assert response.status_code == 200
    assert "text/csv" in response.headers["content-type"]


def test_dataset_schemas_lists_whitelisted_fields(v2_owner_client: TestClient) -> None:
    response = v2_owner_client.get("/api/v2/datasets/schemas")
    assert response.status_code == 200
    body = response.json()
    assert "tasks" in body
    assert "task_id" in body["tasks"]["fields"]


def test_operation_ids_include_lineage_and_dataset() -> None:
    from app.main import app

    openapi = app.openapi()
    operation_ids = {
        route.get("operationId")
        for path in openapi["paths"].values()
        for route in path.values()
        if isinstance(route, dict)
    }
    required = {"getFactLineage", "buildDataset", "listDatasetSchemas"}
    assert required <= operation_ids
