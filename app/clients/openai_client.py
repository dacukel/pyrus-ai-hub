"""Асинхронный клиент OpenAI API для структурированного анализа задач.

Использует Responses API + Structured Outputs (client.responses.parse) —
проверяйте по официальной документации OpenAI для вашей версии API.
Retry — только для временных ошибок (429/5xx/timeout/connection).
"""

import asyncio
import json
import random
import time
from typing import Any, TypeVar

import httpx
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    InternalServerError,
    RateLimitError,
)
from pydantic import BaseModel

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.core.metrics import (
    OPENAI_INPUT_TOKENS_TOTAL,
    OPENAI_OUTPUT_TOKENS_TOTAL,
    OPENAI_REQUEST_DURATION_SECONDS,
    OPENAI_REQUESTS_TOTAL,
)

logger = get_logger(__name__)

T = TypeVar("T", bound=BaseModel)

_MAX_RETRIES = 3
_BASE_BACKOFF_SECONDS = 1.0
_RETRYABLE_EXCEPTIONS = (RateLimitError, InternalServerError, APITimeoutError, APIConnectionError)


class OpenAIRequestError(AppError):
    """Запрос к OpenAI не удался.

    ``status_code`` is retained for the caller so an unavailable model or
    unauthorized project is not retried as if it were a transient outage.
    """

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class OpenAIOutputError(AppError):
    """OpenAI не вернул валидный structured output."""


class AnalysisUsage(BaseModel):
    model: str
    input_tokens: int
    output_tokens: int
    response_id: str | None
    duration_ms: int


class OpenAIClient:
    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._settings.require_openai_credentials()
        client_kwargs: dict[str, Any] = {
            "api_key": self._settings.openai_api_key,
            "timeout": self._settings.openai_request_timeout_seconds,
            # Retry реализован в _request_with_retry — отключаем встроенный retry
            # SDK, иначе одна логическая попытка превращается в N реальных HTTP
            # запросов (двойной retry), что ускоряет исчерпание rate limit.
            "max_retries": 0,
        }
        if self._settings.openai_proxy_url:
            # Keep the proxy scoped to this client.  Do not set HTTP_PROXY in
            # the whole container: Pyrus, PostgreSQL and Redis must not be
            # routed through an external VLESS exit by accident.
            client_kwargs["http_client"] = httpx.AsyncClient(
                proxy=self._settings.openai_proxy_url,
                timeout=self._settings.openai_request_timeout_seconds,
            )
        self._client = AsyncOpenAI(
            **client_kwargs,
        )

    async def __aenter__(self) -> "OpenAIClient":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.close()

    async def test_connection(self) -> dict[str, Any]:
        """Минимальный нейтральный запрос — не передаёт корпоративные данные."""
        model = self._settings.openai_bulk_model
        if not model:
            from app.core.exceptions import OpenAIConfigurationError

            raise OpenAIConfigurationError(
                "OPENAI_BULK_MODEL не настроена: укажите доступный ID модели "
                "или оставьте AI-анализ отключённым."
            )
        start = time.monotonic()
        response = await self._request_with_retry(
            model,
            lambda: self._client.responses.create(
                model=model,
                input="Reply with exactly one word: OK",
                store=self._settings.openai_store,
            ),
        )
        duration = time.monotonic() - start
        text = getattr(response, "output_text", "") or ""
        return {
            "authenticated": True,
            "model": model,
            "response_ok": text.strip().upper().startswith("OK"),
            "duration_seconds": round(duration, 3),
        }

    async def analyze(
        self,
        *,
        model: str,
        system_prompt: str,
        payload: dict[str, Any],
        response_schema: type[T],
    ) -> tuple[T, AnalysisUsage]:
        start = time.monotonic()
        response = await self._request_with_retry(
            model,
            lambda: self._client.responses.parse(
                model=model,
                input=[
                    {"role": "system", "content": system_prompt},
                    {
                        "role": "user",
                        "content": "TASK_DATA:\n"
                        + json.dumps(payload, ensure_ascii=False, default=str),
                    },
                ],
                text_format=response_schema,
                store=self._settings.openai_store,
            ),
        )
        duration_ms = int((time.monotonic() - start) * 1000)

        parsed = getattr(response, "output_parsed", None)
        if parsed is None:
            raise OpenAIOutputError("OpenAI не вернул валидный structured output")

        usage_obj = getattr(response, "usage", None)
        input_tokens = getattr(usage_obj, "input_tokens", 0) or 0
        output_tokens = getattr(usage_obj, "output_tokens", 0) or 0
        OPENAI_INPUT_TOKENS_TOTAL.labels(model=model).inc(input_tokens)
        OPENAI_OUTPUT_TOKENS_TOTAL.labels(model=model).inc(output_tokens)

        usage = AnalysisUsage(
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            response_id=getattr(response, "id", None),
            duration_ms=duration_ms,
        )
        return parsed, usage

    async def _request_with_retry(self, model: str, call: Any) -> Any:
        attempt = 0
        while True:
            start = time.monotonic()
            try:
                result = await call()
            except _RETRYABLE_EXCEPTIONS as exc:
                duration = time.monotonic() - start
                OPENAI_REQUEST_DURATION_SECONDS.labels(model=model).observe(duration)
                attempt += 1
                if attempt > _MAX_RETRIES:
                    OPENAI_REQUESTS_TOTAL.labels(model=model, status="error").inc()
                    raise OpenAIRequestError(
                        f"OpenAI запрос не удался после {attempt} попыток: "
                        f"{type(exc).__name__}"
                    ) from exc
                delay = _BASE_BACKOFF_SECONDS * (2 ** (attempt - 1))
                jitter = random.uniform(0, delay * 0.25)
                logger.warning(
                    "openai_retry",
                    attempt=attempt,
                    error_type=type(exc).__name__,
                    model=model,
                )
                await asyncio.sleep(delay + jitter)
                continue
            except APIStatusError as exc:
                duration = time.monotonic() - start
                OPENAI_REQUEST_DURATION_SECONDS.labels(model=model).observe(duration)
                OPENAI_REQUESTS_TOTAL.labels(model=model, status="error").inc()
                raise OpenAIRequestError(
                    f"OpenAI API вернул ошибку {exc.status_code}: {type(exc).__name__}",
                    status_code=exc.status_code,
                ) from exc

            duration = time.monotonic() - start
            OPENAI_REQUEST_DURATION_SECONDS.labels(model=model).observe(duration)
            OPENAI_REQUESTS_TOTAL.labels(model=model, status="success").inc()
            return result
