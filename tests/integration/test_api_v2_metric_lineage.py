"""Этап G5-финал/G6.4, раздел 4/1: GET /api/v2/metrics/{metric_id}/lineage."""

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from tests.integration.conftest import V2ContextSetter, make_v2_context


def _encode(metric_type: str, **kwargs: object) -> str:
    from app.services.canonical.metric_lineage import encode_metric_id

    return encode_metric_id(metric_type, **kwargs)  # type: ignore[arg-type]


def test_metric_lineage_task_count_no_financial_access_still_ok(v2_owner_client: TestClient) -> None:
    metric_id = _encode("task_count", filter="open")
    response = v2_owner_client.get(f"/api/v2/metrics/{metric_id}/lineage")
    assert response.status_code == 200
    body = response.json()
    assert body["metric"]["metric_type"] == "task_count"
    assert "items" in body and "total" in body and "has_more" in body


def test_metric_lineage_financial_sum_requires_financial_access(
    client: TestClient, v2_context_override: V2ContextSetter, db_session: Session
) -> None:
    v2_context_override(make_v2_context(db_session, role="owners_office", financial_access_level="none"))
    metric_id = _encode("financial_sum", group_by="currency", group_value=None)
    response = client.get(f"/api/v2/metrics/{metric_id}/lineage")
    assert response.status_code == 403


def test_metric_lineage_financial_sum_allowed_with_financial_access(v2_owner_client: TestClient) -> None:
    metric_id = _encode("financial_sum", group_by="currency", group_value=None)
    response = v2_owner_client.get(f"/api/v2/metrics/{metric_id}/lineage")
    assert response.status_code == 200


def test_metric_lineage_invalid_metric_id_returns_404(v2_owner_client: TestClient) -> None:
    response = v2_owner_client.get("/api/v2/metrics/not-a-valid-id/lineage")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_metric_lineage_respects_limit_param(v2_owner_client: TestClient) -> None:
    metric_id = _encode("task_count", filter="open")
    response = v2_owner_client.get(f"/api/v2/metrics/{metric_id}/lineage?limit=200")
    assert response.status_code == 200


def test_metric_lineage_rejects_limit_above_max(v2_owner_client: TestClient) -> None:
    metric_id = _encode("task_count", filter="open")
    response = v2_owner_client.get(f"/api/v2/metrics/{metric_id}/lineage?limit=99999")
    assert response.status_code == 422  # FastAPI query validation


def test_metric_lineage_no_identity_is_401(client: TestClient) -> None:
    metric_id = _encode("task_count", filter="open")
    response = client.get(f"/api/v2/metrics/{metric_id}/lineage")
    assert response.status_code == 401


def test_operation_id_get_metric_lineage_present() -> None:
    from app.main import app

    openapi = app.openapi()
    operation_ids = {
        route.get("operationId")
        for path in openapi["paths"].values()
        for route in path.values()
        if isinstance(route, dict)
    }
    assert "getMetricLineage" in operation_ids
