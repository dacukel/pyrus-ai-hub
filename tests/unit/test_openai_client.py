"""Mock-тесты retry-логики OpenAIClient. Не обращаются к реальному OpenAI API."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from openai import APIStatusError, InternalServerError, RateLimitError

from app.clients import openai_client as openai_client_module
from app.clients.openai_client import OpenAIClient, OpenAIOutputError, OpenAIRequestError
from app.core.config import Settings
from app.core.exceptions import OpenAIConfigurationError


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        openai_api_key="test-key",
        openai_bulk_model="test-bulk",
        openai_escalation_model="test-escalation",
    )


def _fake_response(status_code: int) -> httpx.Response:
    request = httpx.Request("POST", "https://api.openai.com/v1/responses")
    return httpx.Response(status_code, request=request, json={"error": {"message": "boom"}})


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(openai_client_module, "_MAX_RETRIES", 2)
    monkeypatch.setattr(openai_client_module, "_BASE_BACKOFF_SECONDS", 0.001)


def test_sdk_internal_retries_are_disabled() -> None:
    """Регрессионный тест: retry реализован только в _request_with_retry.

    Если SDK-клиент создан с default max_retries, каждая наша "попытка"
    превращается в несколько реальных HTTP-запросов (двойной retry) —
    именно так на живом прогоне Этапа D была случайно исчерпана rate limit
    буквально на первом же вызове.
    """
    client = OpenAIClient(_settings())
    assert client._client.max_retries == 0


async def test_openai_proxy_is_scoped_to_openai_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class FakeAsyncOpenAI:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)
            self.max_retries = kwargs["max_retries"]

        async def close(self) -> None:
            http_client = captured.get("http_client")
            if isinstance(http_client, httpx.AsyncClient):
                await http_client.aclose()

    monkeypatch.setattr(openai_client_module, "AsyncOpenAI", FakeAsyncOpenAI)
    settings = _settings()
    settings.openai_proxy_url = "http://proxy-user:proxy-password@127.0.0.1:10809"

    client = OpenAIClient(settings)

    proxy_client = captured["http_client"]
    assert isinstance(proxy_client, httpx.AsyncClient)
    assert client._client.max_retries == 0
    await client.aclose()


async def test_test_connection_returns_ok_on_success() -> None:
    client = OpenAIClient(_settings())
    fake_response = SimpleNamespace(output_text="OK")
    client._client.responses.create = AsyncMock(return_value=fake_response)  # type: ignore[method-assign]

    result = await client.test_connection()

    assert result["authenticated"] is True
    assert result["response_ok"] is True
    assert result["model"] == "test-bulk"
    await client.aclose()


async def test_test_connection_requires_a_model() -> None:
    settings = _settings()
    settings.openai_bulk_model = ""
    client = OpenAIClient(settings)

    with pytest.raises(OpenAIConfigurationError, match="OPENAI_BULK_MODEL"):
        await client.test_connection()

    await client.aclose()


async def test_retryable_error_recovers_on_second_attempt() -> None:
    client = OpenAIClient(_settings())
    error = RateLimitError("rate limited", response=_fake_response(429), body=None)
    success = SimpleNamespace(output_text="OK")
    client._client.responses.create = AsyncMock(side_effect=[error, success])  # type: ignore[method-assign]

    result = await client.test_connection()

    assert result["response_ok"] is True
    assert client._client.responses.create.call_count == 2
    await client.aclose()


async def test_retries_exhausted_raises_openai_request_error() -> None:
    client = OpenAIClient(_settings())
    error = InternalServerError("server error", response=_fake_response(500), body=None)
    client._client.responses.create = AsyncMock(side_effect=[error, error, error, error])  # type: ignore[method-assign]

    with pytest.raises(OpenAIRequestError):
        await client.test_connection()
    await client.aclose()


async def test_non_retryable_status_error_fails_immediately() -> None:
    client = OpenAIClient(_settings())
    error = APIStatusError("bad request", response=_fake_response(400), body=None)
    mock = AsyncMock(side_effect=[error])
    client._client.responses.create = mock  # type: ignore[method-assign]

    with pytest.raises(OpenAIRequestError) as caught:
        await client.test_connection()

    assert mock.call_count == 1  # ни одной повторной попытки
    assert caught.value.status_code == 400
    await client.aclose()


async def test_analyze_raises_output_error_when_not_parsed() -> None:
    client = OpenAIClient(_settings())
    fake_response = SimpleNamespace(output_parsed=None, usage=None, id="resp_1")
    client._client.responses.parse = AsyncMock(return_value=fake_response)  # type: ignore[method-assign]

    from app.schemas.analysis import TaskAnalysisResult

    with pytest.raises(OpenAIOutputError):
        await client.analyze(
            model="test-bulk",
            system_prompt="system",
            payload={"task_id": 1},
            response_schema=TaskAnalysisResult,
        )
    await client.aclose()


async def test_analyze_extracts_usage_and_parsed_result() -> None:
    client = OpenAIClient(_settings())
    from app.schemas.analysis import (
        DataQuality,
        Priority,
        RequestType,
        TaskAnalysisResult,
        TaskStatus,
    )

    parsed = TaskAnalysisResult(
        task_id=1,
        summary="ok",
        request_type=RequestType.OTHER,
        priority=Priority.NORMAL,
        status=TaskStatus.NEW,
        data_quality=DataQuality(sufficient=True, missing=[], contradictions=[]),
        confidence=0.5,
        evidence=[],
    )
    fake_usage = SimpleNamespace(input_tokens=42, output_tokens=17)
    fake_response = SimpleNamespace(output_parsed=parsed, usage=fake_usage, id="resp_42")
    client._client.responses.parse = AsyncMock(return_value=fake_response)  # type: ignore[method-assign]

    result, usage = await client.analyze(
        model="test-bulk",
        system_prompt="system",
        payload={"task_id": 1},
        response_schema=TaskAnalysisResult,
    )

    assert result.task_id == 1
    assert usage.input_tokens == 42
    assert usage.output_tokens == 17
    assert usage.response_id == "resp_42"
    await client.aclose()
