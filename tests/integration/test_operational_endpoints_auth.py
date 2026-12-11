"""Регрессия Этапа F, раздел 7: операционные API Этапов B-D были полностью
открыты без аутентификации — см. docs/API_SECURITY_AUDIT.md. Теперь требуют
admin cookie-сессию; INTEGRATION_API_KEY явно НЕ должен давать доступ."""

from fastapi.testclient import TestClient

from app.core.config import get_settings

_OPERATIONAL_ROUTES: list[tuple[str, str]] = [
    ("POST", "/api/v1/pyrus/test-connection"),
    ("POST", "/api/v1/pyrus/discover"),
    ("POST", "/api/v1/sources/1/preview"),
    ("POST", "/api/v1/sync/historical"),
    ("POST", "/api/v1/sync/incremental"),
    ("GET", "/api/v1/sync/runs"),
    ("GET", "/api/v1/sync/runs/1"),
    ("POST", "/api/v1/sync/runs/1/resume"),
    ("POST", "/api/v1/openai/test-connection"),
    ("POST", "/api/v1/tasks/1/analyze"),
    ("POST", "/api/v1/analysis/bulk"),
    ("GET", "/api/v1/analysis/jobs"),
    ("GET", "/api/v1/analysis/jobs/1"),
    ("POST", "/api/v1/analysis/jobs/1/retry"),
]


def test_operational_endpoints_reject_anonymous_requests(client: TestClient) -> None:
    for method, path in _OPERATIONAL_ROUTES:
        response = client.request(method, path, json={"source_id": 1} if method == "POST" else None)
        assert response.status_code == 401, f"{method} {path} -> {response.status_code}"


def test_operational_endpoints_reject_integration_key(client: TestClient) -> None:
    key = get_settings().integration_api_key
    headers = {"Authorization": f"Bearer {key}"}
    for method, path in _OPERATIONAL_ROUTES:
        response = client.request(
            method, path, headers=headers, json={"source_id": 1} if method == "POST" else None
        )
        assert response.status_code == 403, f"{method} {path} -> {response.status_code}"


def test_operational_endpoint_accepts_admin_session(authed_client: TestClient) -> None:
    # sync/runs — безопасный GET, не запускает реальную синхронизацию/OpenAI.
    response = authed_client.get("/api/v1/sync/runs")
    assert response.status_code == 200


def test_read_only_search_api_still_works_with_integration_key(client: TestClient) -> None:
    """Integration key остаётся полностью рабочим для read-only search/tasks/analytics —
    раздел 7 запрещает только операционные endpoints, не всю integration-поверхность."""
    key = get_settings().integration_api_key
    response = client.get("/api/v1/search", headers={"Authorization": f"Bearer {key}"})
    assert response.status_code == 200
