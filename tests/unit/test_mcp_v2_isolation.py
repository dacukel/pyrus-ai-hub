"""Этап G4H: инвариант изоляции — mcp_v2 не должен упоминаться ни в
docker-compose.yml, ни в MCP v1 сервере, ни в Celery-расписании. Защищает от
случайного будущего подключения черновика к production без явного решения."""

import importlib
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _read(path: str) -> str:
    return (_REPO_ROOT / path).read_text(encoding="utf-8")


def test_mcp_v1_server_does_not_import_v2() -> None:
    assert "mcp_v2" not in _read("app/integrations/mcp/server.py")


def test_docker_compose_does_not_reference_v2() -> None:
    # docker-compose.yml не копируется в образ (см. Dockerfile) — проверяем,
    # только если файл физически присутствует в этом окружении (хост-репозиторий).
    path = _REPO_ROOT / "docker-compose.yml"
    if not path.exists():
        pytest.skip("docker-compose.yml недоступен внутри образа контейнера")
    assert "mcp_v2" not in path.read_text(encoding="utf-8")


def test_celery_beat_schedule_does_not_reference_v2() -> None:
    assert "mcp_v2" not in _read("app/celery_app.py")


def test_mcp_v2_module_is_importable_but_standalone() -> None:
    """Черновик должен оставаться корректным Python-модулем (не битым кодом),
    но не тянуть за собой запуск/регистрацию в MCP v1."""
    module = importlib.import_module("app.integrations.mcp_v2.tools")
    assert hasattr(module, "search_documents_tool")
