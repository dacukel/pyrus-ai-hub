from app.tasks.maintenance_tasks import ping


def test_celery_ping_task_executes_via_worker() -> None:
    """Требует запущенного Celery worker (docker compose up -d worker)."""
    async_result = ping.delay()
    assert async_result.get(timeout=15) == "pong"
