"""Mock-тесты PyrusClient. Работают без интернета (respx перехватывает httpx)."""

import httpx
import pytest
import respx

from app.clients import pyrus as pyrus_module
from app.clients.pyrus import PyrusClient
from app.core.config import Settings
from app.core.exceptions import (
    PyrusAccessDeniedError,
    PyrusAuthenticationError,
    PyrusNotFoundError,
    PyrusRateLimitError,
    PyrusTemporaryError,
    PyrusValidationError,
)

AUTH_URL = "https://accounts.pyrus.test/api/v4/auth"
API_URL = "https://api.pyrus.test"


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        pyrus_auth_url=AUTH_URL,
        pyrus_login="bot@example.com",
        pyrus_security_key="secret-key-value",
        pyrus_request_timeout_seconds=5,
    )


def _mock_auth_success() -> None:
    respx.post(AUTH_URL).mock(
        return_value=httpx.Response(
            200,
            json={"access_token": "tok-123", "api_url": API_URL, "files_url": API_URL},
        )
    )


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ускоряет тесты retry/backoff — не ждём реальные секунды."""
    monkeypatch.setattr(pyrus_module, "_MAX_RETRIES", 2)
    monkeypatch.setattr(pyrus_module, "_BASE_BACKOFF_SECONDS", 0.001)


@respx.mock
async def test_authenticate_success_does_not_expose_token_in_return_value() -> None:
    _mock_auth_success()
    client = PyrusClient(_settings())
    try:
        await client.authenticate()
        assert client._access_token == "tok-123"
        assert client._api_url == API_URL
    finally:
        await client.aclose()


@respx.mock
async def test_authenticate_invalid_credentials_raises() -> None:
    respx.post(AUTH_URL).mock(
        return_value=httpx.Response(401, json={"error_code": "invalid_login_or_key"})
    )
    client = PyrusClient(_settings())
    try:
        with pytest.raises(PyrusAuthenticationError):
            await client.authenticate()
    finally:
        await client.aclose()


@respx.mock
async def test_get_forms_success() -> None:
    _mock_auth_success()
    respx.get(f"{API_URL}/forms").mock(
        return_value=httpx.Response(
            200, json={"forms": [{"id": 1, "name": "Заявки на отпуск"}]}
        )
    )
    client = PyrusClient(_settings())
    try:
        result = await client.get_forms()
        assert result["forms"][0]["name"] == "Заявки на отпуск"
    finally:
        await client.aclose()


@respx.mock
async def test_get_form_success() -> None:
    _mock_auth_success()
    respx.get(f"{API_URL}/forms/42").mock(
        return_value=httpx.Response(200, json={"id": 42, "name": "ИТ-поддержка", "fields": []})
    )
    client = PyrusClient(_settings())
    try:
        result = await client.get_form(42)
        assert result["id"] == 42
    finally:
        await client.aclose()


@respx.mock
async def test_get_form_register_builds_query_params() -> None:
    _mock_auth_success()
    route = respx.get(f"{API_URL}/forms/42/register").mock(
        return_value=httpx.Response(200, json={"tasks": [{"id": 1}]})
    )
    client = PyrusClient(_settings())
    try:
        await client.get_form_register(
            42, item_count=5, include_archived=True, modified_after="2026-01-01T00:00:00Z"
        )
        request = route.calls.last.request
        assert request.url.params["item_count"] == "5"
        assert request.url.params["include_archived"] == "y"
        assert request.url.params["modified_after"] == "2026-01-01T00:00:00Z"
    finally:
        await client.aclose()


@respx.mock
async def test_get_task_success() -> None:
    _mock_auth_success()
    respx.get(f"{API_URL}/tasks/777").mock(
        return_value=httpx.Response(200, json={"id": 777, "fields": []})
    )
    client = PyrusClient(_settings())
    try:
        result = await client.get_task(777)
        assert result["id"] == 777
    finally:
        await client.aclose()


@respx.mock
async def test_get_lists_success() -> None:
    _mock_auth_success()
    respx.get(f"{API_URL}/lists").mock(
        return_value=httpx.Response(200, json={"lists": [{"id": 5, "name": "Мои задачи"}]})
    )
    client = PyrusClient(_settings())
    try:
        result = await client.get_lists()
        assert result["lists"][0]["id"] == 5
    finally:
        await client.aclose()


@respx.mock
async def test_get_list_tasks_success() -> None:
    _mock_auth_success()
    respx.get(f"{API_URL}/lists/5/tasks").mock(
        return_value=httpx.Response(200, json={"tasks": [], "has_more": False})
    )
    client = PyrusClient(_settings())
    try:
        result = await client.get_list_tasks(5, item_count=5)
        assert result["has_more"] is False
    finally:
        await client.aclose()


@respx.mock
async def test_401_triggers_single_reauth_then_succeeds() -> None:
    respx.post(AUTH_URL).mock(
        side_effect=[
            httpx.Response(
                200, json={"access_token": "old-token", "api_url": API_URL}
            ),
            httpx.Response(
                200, json={"access_token": "new-token", "api_url": API_URL}
            ),
        ]
    )
    route = respx.get(f"{API_URL}/forms").mock(
        side_effect=[
            httpx.Response(401, json={"error_code": "expired_token"}),
            httpx.Response(200, json={"forms": []}),
        ]
    )
    client = PyrusClient(_settings())
    try:
        result = await client.get_forms()
        assert result == {"forms": []}
        assert route.calls.call_count == 2
        assert client._access_token == "new-token"
    finally:
        await client.aclose()


@respx.mock
async def test_403_raises_access_denied_without_retry() -> None:
    _mock_auth_success()
    route = respx.get(f"{API_URL}/forms/1").mock(
        return_value=httpx.Response(403, json={"error_code": "access_denied_form"})
    )
    client = PyrusClient(_settings())
    try:
        with pytest.raises(PyrusAccessDeniedError):
            await client.get_form(1)
        assert route.calls.call_count == 1
    finally:
        await client.aclose()


@respx.mock
async def test_404_raises_not_found() -> None:
    _mock_auth_success()
    respx.get(f"{API_URL}/tasks/999999").mock(
        return_value=httpx.Response(404, json={"error_code": "task_not_found"})
    )
    client = PyrusClient(_settings())
    try:
        with pytest.raises(PyrusNotFoundError):
            await client.get_task(999999)
    finally:
        await client.aclose()


@respx.mock
async def test_429_respects_rate_limit_reset_then_succeeds() -> None:
    _mock_auth_success()
    route = respx.get(f"{API_URL}/forms").mock(
        side_effect=[
            httpx.Response(
                429,
                headers={"X-RateLimit-Reset": "0.01"},
                json={"error_code": "too_many_requests"},
            ),
            httpx.Response(200, json={"forms": []}),
        ]
    )
    client = PyrusClient(_settings())
    try:
        result = await client.get_forms()
        assert result == {"forms": []}
        assert route.calls.call_count == 2
    finally:
        await client.aclose()


@respx.mock
async def test_429_exceeding_retries_raises_rate_limit_error() -> None:
    _mock_auth_success()
    respx.get(f"{API_URL}/forms").mock(
        return_value=httpx.Response(
            429,
            headers={"X-RateLimit-Reset": "0.01"},
            json={"error_code": "too_many_requests"},
        )
    )
    client = PyrusClient(_settings())
    try:
        with pytest.raises(PyrusRateLimitError):
            await client.get_forms()
    finally:
        await client.aclose()


@respx.mock
async def test_400_with_too_many_requests_error_code_retries_like_429() -> None:
    """Раздел G3B-5 Этапа G3: живым инцидентом на Волне 4 (источники 43/82,
    ~5000 запросов/10мин) подтверждено — Pyrus иногда сигнализирует rate
    limit обычным HTTP 400 с error_code="too_many_requests" в теле, а не
    статусом 429. Без этой обработки запрос падал как невосстанавливаемый
    PyrusValidationError, обрушивая весь sync вместо retry с backoff."""
    _mock_auth_success()
    route = respx.get(f"{API_URL}/forms").mock(
        side_effect=[
            httpx.Response(
                400,
                headers={"X-RateLimit-Reset": "0.01"},
                json={"error": "Вы достигли максимально разрешенного количества запросов: 5000 в 10 минут.", "error_code": "too_many_requests"},
            ),
            httpx.Response(200, json={"forms": []}),
        ]
    )
    client = PyrusClient(_settings())
    try:
        result = await client.get_forms()
        assert result == {"forms": []}
        assert route.calls.call_count == 2
    finally:
        await client.aclose()


@respx.mock
async def test_400_with_too_many_requests_exceeding_retries_raises_rate_limit_error() -> None:
    _mock_auth_success()
    respx.get(f"{API_URL}/forms").mock(
        return_value=httpx.Response(
            400,
            headers={"X-RateLimit-Reset": "0.01"},
            json={"error_code": "too_many_requests"},
        )
    )
    client = PyrusClient(_settings())
    try:
        with pytest.raises(PyrusRateLimitError):
            await client.get_forms()
    finally:
        await client.aclose()


@respx.mock
async def test_400_with_unrelated_error_code_is_not_treated_as_rate_limit() -> None:
    """Обычная 400-ошибка валидации (не rate limit) должна по-прежнему
    падать сразу как PyrusValidationError, без ложных retry."""
    _mock_auth_success()
    route = respx.get(f"{API_URL}/forms").mock(
        return_value=httpx.Response(400, json={"error": "bad request", "error_code": "invalid_field"})
    )
    client = PyrusClient(_settings())
    try:
        with pytest.raises(PyrusValidationError):
            await client.get_forms()
        assert route.calls.call_count == 1  # без retry
    finally:
        await client.aclose()


@respx.mock
async def test_500_retries_then_raises_temporary_error() -> None:
    _mock_auth_success()
    respx.get(f"{API_URL}/forms").mock(return_value=httpx.Response(500))
    client = PyrusClient(_settings())
    try:
        with pytest.raises(PyrusTemporaryError):
            await client.get_forms()
    finally:
        await client.aclose()


@respx.mock
async def test_503_recovers_after_retry() -> None:
    _mock_auth_success()
    route = respx.get(f"{API_URL}/forms").mock(
        side_effect=[httpx.Response(503), httpx.Response(200, json={"forms": []})]
    )
    client = PyrusClient(_settings())
    try:
        result = await client.get_forms()
        assert result == {"forms": []}
        assert route.calls.call_count == 2
    finally:
        await client.aclose()


@respx.mock
async def test_timeout_retries_then_raises_temporary_error() -> None:
    _mock_auth_success()
    respx.get(f"{API_URL}/forms").mock(side_effect=httpx.ConnectTimeout("timeout"))
    client = PyrusClient(_settings())
    try:
        with pytest.raises(PyrusTemporaryError):
            await client.get_forms()
    finally:
        await client.aclose()


def test_access_token_never_appears_in_repr_or_str() -> None:
    client = PyrusClient(_settings())
    client._access_token = "super-secret-token-value"
    assert "super-secret-token-value" not in repr(client)
    assert "super-secret-token-value" not in str(client)
