import datetime

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models.search_document import TaskSearchDocument
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask

_FORM_ID = 999997


def _integration_headers() -> dict[str, str]:
    key = get_settings().integration_api_key
    return {"Authorization": f"Bearer {key}"}


def _seed_task_with_source(db: Session, pyrus_task_id: int, chat_visible: bool) -> None:
    now = datetime.datetime.now(tz=datetime.UTC)
    source = PyrusSource(
        source_type="form",
        pyrus_source_id=str(_FORM_ID),
        name="integration-test-source",
        enabled=True,
        chat_visible=chat_visible,
    )
    db.add(source)
    db.flush()

    task = PyrusTask(
        pyrus_task_id=pyrus_task_id,
        form_id=_FORM_ID,
        normalized_payload={"fields": []},
        first_seen_at=now,
        last_seen_at=now,
        last_modified_date=now,
        is_archived=False,
    )
    db.add(task)
    db.flush()

    doc = TaskSearchDocument(
        task_id=task.id,
        pyrus_task_id=pyrus_task_id,
        primary_source_id=source.id,
        form_id=_FORM_ID,
        is_archived=False,
        create_date=now,
        last_modified_date=now,
        current_step=1,
        title="integration visibility test",
        text_content="integration visibility test",
        has_analysis=False,
        analysis_is_stale=False,
        risk_flags=[],
        indexed_at=now,
    )
    db.add(doc)
    db.commit()


def test_search_without_auth_returns_401(client: TestClient) -> None:
    response = client.get("/api/v1/search")
    assert response.status_code == 401
    body = response.json()
    assert body["error"]["code"] == "unauthorized"
    assert "request_id" in body["error"]


def test_search_with_invalid_bearer_key_returns_401(client: TestClient) -> None:
    response = client.get("/api/v1/search", headers={"Authorization": "Bearer not-the-real-key"})
    assert response.status_code == 401


def test_search_with_valid_integration_key_succeeds(client: TestClient, db_session: Session) -> None:
    _seed_task_with_source(db_session, 820001, chat_visible=True)
    response = client.get(
        "/api/v1/search", params={"form_id": _FORM_ID}, headers=_integration_headers()
    )
    assert response.status_code == 200
    body = response.json()
    assert any(item["task_id"] == 820001 for item in body["items"])


def test_chat_visible_false_hides_task_from_integration_client(
    client: TestClient, db_session: Session
) -> None:
    _seed_task_with_source(db_session, 820002, chat_visible=False)
    response = client.get(
        "/api/v1/search", params={"form_id": _FORM_ID}, headers=_integration_headers()
    )
    assert response.status_code == 200
    body = response.json()
    assert all(item["task_id"] != 820002 for item in body["items"])


def test_chat_visible_true_shows_task_to_integration_client(
    client: TestClient, db_session: Session
) -> None:
    _seed_task_with_source(db_session, 820003, chat_visible=True)
    response = client.get(
        "/api/v1/search", params={"form_id": _FORM_ID}, headers=_integration_headers()
    )
    body = response.json()
    assert any(item["task_id"] == 820003 for item in body["items"])


def test_web_session_bypasses_chat_visible_filter(
    authed_client: TestClient, db_session: Session
) -> None:
    """Авторизованный администратор Web UI видит все задачи независимо от chat_visible —
    фильтр chat_visible применяется только к integration-режиму (раздел AK)."""
    _seed_task_with_source(db_session, 820004, chat_visible=False)
    response = authed_client.get("/api/v1/search", params={"form_id": _FORM_ID})
    assert response.status_code == 200
    body = response.json()
    assert any(item["task_id"] == 820004 for item in body["items"])


def test_safe_task_response_never_includes_raw_payload_or_secrets(
    client: TestClient, db_session: Session
) -> None:
    _seed_task_with_source(db_session, 820005, chat_visible=True)
    response = client.get(f"/api/v1/tasks/{820005}", headers=_integration_headers())
    assert response.status_code == 200
    body = response.json()
    forbidden_keys = {
        "normalized_payload",
        "encrypted_raw_payload",
        "person",
        "email",
        "access_token",
        "api_key",
    }
    assert not (forbidden_keys & set(body.keys()))


def test_nonexistent_task_returns_404(client: TestClient) -> None:
    response = client.get("/api/v1/tasks/7000000001", headers=_integration_headers())
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_search_limit_above_100_is_clamped_not_rejected(client: TestClient) -> None:
    response = client.get(
        "/api/v1/search", params={"limit": 5000}, headers=_integration_headers()
    )
    assert response.status_code == 200
    assert response.json()["limit"] <= 100


def test_search_invalid_confidence_returns_422(client: TestClient) -> None:
    response = client.get(
        "/api/v1/search", params={"confidence_min": 5.0}, headers=_integration_headers()
    )
    assert response.status_code == 422


def test_search_pagination_fields_present(client: TestClient) -> None:
    response = client.get("/api/v1/search", headers=_integration_headers())
    body = response.json()
    assert {"items", "total", "limit", "offset", "has_more", "coverage"} <= set(body.keys())


def test_operation_ids_are_stable() -> None:
    from app.main import app

    openapi = app.openapi()
    operation_ids = {
        route.get("operationId")
        for path in openapi["paths"].values()
        for route in path.values()
        if isinstance(route, dict)
    }
    required = {
        "searchTasks",
        "getTask",
        "getTaskAnalysis",
        "getAnalyticsSummary",
        "getAnalyticsDistributions",
    }
    assert required <= operation_ids
