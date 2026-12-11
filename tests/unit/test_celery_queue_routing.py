"""GATE D.2, раздел 1: task_routes — тяжёлая обработка документов (в т.ч.
OCR, живой инцидент этой же сессии) больше не должна делить очередь с
sync/API/MCP-чувствительным кодом."""

from app.celery_app import celery_app


def test_document_backlog_and_sync_use_different_queues() -> None:
    routes = celery_app.conf.task_routes
    document_queue = routes["app.tasks.document_tasks.process_document_backlog"]["queue"]
    sync_queue = routes["app.tasks.sync_tasks.run_sync"]["queue"]
    assert document_queue != sync_queue


def test_all_registered_tasks_have_explicit_routes() -> None:
    """Раздел "Не смешивать OCR с API/MCP/sync" — каждая зарегистрированная
    задача должна попадать в НАМЕРЕННУЮ очередь, не в неявный default
    только потому, что кто-то забыл добавить маршрут для новой задачи."""
    routes = celery_app.conf.task_routes
    registered = {
        name for name in celery_app.tasks if not name.startswith("celery.")
    }
    missing = registered - set(routes.keys())
    assert not missing, f"Задачи без явного маршрута в task_routes: {missing}"


def test_finance_and_document_ai_are_isolated_from_document_download() -> None:
    routes = celery_app.conf.task_routes
    assert routes["app.tasks.canonical_tasks.refresh_canonical_facts"]["queue"] == "finance"
    assert routes["app.tasks.analysis_tasks.run_analysis"]["queue"] == "document_ai"
    assert routes["app.tasks.document_tasks.process_document_backlog"]["queue"] == "document_download"
