"""Реальные read-only обращения к Pyrus API. Выполняются только при RUN_LIVE_TESTS=true.

Ничего не изменяют в Pyrus. Не выполняются в CI/по умолчанию.
"""

import pytest

from app.clients.pyrus import PyrusClient
from app.core.config import get_settings

settings = get_settings()

pytestmark = pytest.mark.skipif(
    not settings.run_live_tests,
    reason="RUN_LIVE_TESTS не включён — реальные обращения к Pyrus API пропущены",
)


async def test_live_authenticate_succeeds() -> None:
    client = PyrusClient(settings)
    try:
        await client.authenticate()
        assert client._access_token is not None
    finally:
        await client.aclose()


async def test_live_get_forms_returns_list() -> None:
    client = PyrusClient(settings)
    try:
        result = await client.get_forms()
        assert "forms" in result
        assert isinstance(result["forms"], list)
    finally:
        await client.aclose()
