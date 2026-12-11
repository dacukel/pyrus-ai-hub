from fastapi.testclient import TestClient

from app.main import app


def test_readyz_returns_ok_when_postgres_and_redis_are_up() -> None:
    """Требует запущенных postgres и redis (docker compose up -d postgres redis)."""
    with TestClient(app) as client:
        response = client.get("/readyz")
    assert response.status_code == 200
    body = response.json()
    assert body["checks"]["postgres"] == "ok"
    assert body["checks"]["redis"] == "ok"
