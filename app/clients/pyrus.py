"""Асинхронный read-only клиент Pyrus API v4.

Контракт эндпоинтов проверен по официальной документации
(см. docs/SYNC_DESIGN.md) и, где отмечено, реальными вызовами API.
Методы записи (создание/изменение задач, комментариев и т.д.) на Этапе B
намеренно не реализованы.
"""

import asyncio
import random
import re
from contextlib import suppress
from typing import Any

import httpx

from app.core.config import Settings, get_settings
from app.core.exceptions import (
    PyrusAccessDeniedError,
    PyrusAuthenticationError,
    PyrusNotFoundError,
    PyrusRateLimitError,
    PyrusTemporaryError,
    PyrusValidationError,
)
from app.core.logging import get_logger
from app.core.metrics import (
    PYRUS_API_REQUESTS_TOTAL,
    PYRUS_AUTH_REFRESH_TOTAL,
    PYRUS_RATE_LIMIT_REMAINING,
)

logger = get_logger(__name__)

_RETRYABLE_STATUS_CODES = {502, 503, 504}
_MAX_RETRIES = 3
_BASE_BACKOFF_SECONDS = 1.0
_NUMERIC_SEGMENT = re.compile(r"/\d+")


def _endpoint_label(path: str) -> str:
    """Заменяет числовые id в пути на {id} — не используем task_id как Prometheus label."""
    return _NUMERIC_SEGMENT.sub("/{id}", path)
_DEFAULT_RATE_LIMIT_RESET_SECONDS = 60.0


class PyrusClient:
    """Read-only клиент Pyrus API v4. Использовать как async context manager."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._settings.require_pyrus_credentials()
        self._access_token: str | None = None
        self._api_url: str | None = None
        self._files_url: str | None = None
        self._http = httpx.AsyncClient(
            timeout=self._settings.pyrus_request_timeout_seconds
        )
        self._auth_lock = asyncio.Lock()

    async def __aenter__(self) -> "PyrusClient":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def authenticate(self) -> None:
        """POST /auth. Не логирует и не возвращает access_token/security_key."""
        async with self._auth_lock:
            try:
                response = await self._http.post(
                    self._settings.pyrus_auth_url,
                    json={
                        "login": self._settings.pyrus_login,
                        "security_key": self._settings.pyrus_security_key,
                    },
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                raise PyrusTemporaryError(
                    f"Сетевая ошибка при авторизации в Pyrus: {exc}"
                ) from exc

            if response.status_code == 401:
                raise PyrusAuthenticationError("Неверный логин или security_key Pyrus")
            self._raise_for_status(response)

            data = response.json()
            self._access_token = data["access_token"]
            self._api_url = str(data["api_url"]).rstrip("/")
            self._files_url = data.get("files_url")
            logger.info("pyrus_authentication_success")

    async def _request(
        self, method: str, path: str, *, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if self._access_token is None:
            await self.authenticate()

        reauthenticated = False
        retry_count = 0
        while True:
            assert self._api_url is not None  # noqa: S101 — гарантировано authenticate()
            url = f"{self._api_url}{path}"
            try:
                response = await self._http.request(
                    method,
                    url,
                    params=params,
                    headers={"Authorization": f"Bearer {self._access_token}"},
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                retry_count += 1
                if retry_count > _MAX_RETRIES:
                    raise PyrusTemporaryError(
                        f"Сетевая ошибка Pyrus API: {exc}"
                    ) from exc
                await self._sleep_backoff(retry_count)
                continue

            remaining = response.headers.get("X-RateLimit-Remaining")
            if remaining is not None:
                with suppress(ValueError):
                    PYRUS_RATE_LIMIT_REMAINING.set(float(remaining))
            PYRUS_API_REQUESTS_TOTAL.labels(
                method=method,
                endpoint=_endpoint_label(path),
                status_code=str(response.status_code),
            ).inc()

            if response.status_code == 401 and not reauthenticated:
                reauthenticated = True
                self._access_token = None
                PYRUS_AUTH_REFRESH_TOTAL.inc()
                await self.authenticate()
                continue

            # Раздел G3B-5 Этапа G3: живым инцидентом на Волне 4 (источники
            # 43/82, ~5000 запросов за 10 минут) подтверждено, что Pyrus
            # иногда сигнализирует rate limit НЕ статусом 429, а обычным 400
            # с error_code="too_many_requests" в теле — раньше это падало в
            # generic _raise_for_status() как невосстанавливаемый
            # PyrusValidationError, обходя retry/backoff полностью и обрушивая
            # весь execute_run() без возможности продолжить после паузы.
            if response.status_code == 429 or self._is_rate_limit_error_body(response):
                retry_count += 1
                reset_seconds = self._parse_rate_limit_reset(response)
                logger.warning(
                    "pyrus_rate_limited",
                    reset_seconds=reset_seconds,
                    retry_count=retry_count,
                    status_code=response.status_code,
                )
                if retry_count > _MAX_RETRIES:
                    raise PyrusRateLimitError("Превышен лимит запросов Pyrus API")
                await asyncio.sleep(reset_seconds)
                continue

            if response.status_code in _RETRYABLE_STATUS_CODES:
                retry_count += 1
                if retry_count > _MAX_RETRIES:
                    raise PyrusTemporaryError(
                        f"Pyrus API вернул {response.status_code} после "
                        f"{retry_count} попыток"
                    )
                await self._sleep_backoff(retry_count)
                continue

            self._raise_for_status(response)
            if response.status_code == 204 or not response.content:
                return {}
            result: dict[str, Any] = response.json()
            return result

    @staticmethod
    def _is_rate_limit_error_body(response: httpx.Response) -> bool:
        """Раздел G3B-5: Pyrus иногда возвращает rate limit как HTTP 400 с
        {"error_code": "too_many_requests"} вместо статуса 429 (подтверждено
        живым инцидентом, Волна 4). Безопасный best-effort парсинг — любая
        ошибка чтения тела просто означает "не этот случай"."""
        if response.status_code != 400:
            return False
        try:
            body = response.json()
        except ValueError:
            return False
        return isinstance(body, dict) and body.get("error_code") == "too_many_requests"

    @staticmethod
    def _parse_rate_limit_reset(response: httpx.Response) -> float:
        raw = response.headers.get("X-RateLimit-Reset")
        if not raw:
            return _DEFAULT_RATE_LIMIT_RESET_SECONDS
        try:
            return max(float(raw), 0.0)
        except ValueError:
            return _DEFAULT_RATE_LIMIT_RESET_SECONDS

    @staticmethod
    async def _sleep_backoff(attempt: int) -> None:
        delay = _BASE_BACKOFF_SECONDS * (2 ** (attempt - 1))
        jitter = random.uniform(0, delay * 0.25)
        await asyncio.sleep(delay + jitter)

    @staticmethod
    def _raise_for_status(response: httpx.Response) -> None:
        if response.status_code == 401:
            raise PyrusAuthenticationError("Токен Pyrus недействителен")
        if response.status_code == 403:
            raise PyrusAccessDeniedError("Доступ к ресурсу Pyrus запрещён")
        if response.status_code == 404:
            raise PyrusNotFoundError("Ресурс Pyrus не найден")
        if response.status_code in (400, 422):
            raise PyrusValidationError(
                f"Некорректный запрос к Pyrus API: {response.text[:500]}"
            )
        if response.status_code >= 500:
            raise PyrusTemporaryError(
                f"Ошибка сервера Pyrus API: {response.status_code}"
            )
        response.raise_for_status()

    # --- Read-only методы ---

    async def get_forms(self) -> dict[str, Any]:
        return await self._request("GET", "/forms")

    async def get_form(self, form_id: int) -> dict[str, Any]:
        return await self._request("GET", f"/forms/{form_id}")

    async def get_form_register(
        self,
        form_id: int,
        *,
        item_count: int | None = None,
        include_archived: bool | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
        modified_after: str | None = None,
        modified_before: str | None = None,
        id_gt: int | None = None,
        sort: str | None = None,
    ) -> dict[str, Any]:
        params = self._build_register_params(
            item_count=item_count,
            include_archived=include_archived,
            created_after=created_after,
            created_before=created_before,
            modified_after=modified_after,
            modified_before=modified_before,
        )
        if id_gt is not None:
            params["id"] = f"gt{id_gt}"
        if sort is not None:
            params["sort"] = sort
        return await self._request(
            "GET", f"/forms/{form_id}/register", params=params
        )

    async def get_lists(self) -> dict[str, Any]:
        return await self._request("GET", "/lists")

    async def get_list(self, list_id: int) -> dict[str, Any]:
        return await self._request("GET", f"/lists/{list_id}")

    async def get_list_tasks(
        self,
        list_id: int,
        *,
        item_count: int | None = None,
        include_archived: bool | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
        modified_after: str | None = None,
        modified_before: str | None = None,
    ) -> dict[str, Any]:
        params = self._build_register_params(
            item_count=item_count,
            include_archived=include_archived,
            created_after=created_after,
            created_before=created_before,
            modified_after=modified_after,
            modified_before=modified_before,
        )
        return await self._request("GET", f"/lists/{list_id}/tasks", params=params)

    async def get_task(self, task_id: int) -> dict[str, Any]:
        return await self._request("GET", f"/tasks/{task_id}")

    async def get_catalogs(self) -> dict[str, Any]:
        """GET /catalogs — список всех справочников аккаунта. Раздел GATE D
        (доп. подэтап "Pyrus API account, catalogs and event ingestion"):
        живым вызовом 2026-08-27 подтверждено 101 элемент (82 не удалённых),
        форма ответа {"catalogs": [{"catalog_id","name","source_type",
        "version","deleted","last_change_date"?,"supervisors",
        "column_settings"?}]} — без items/headers (те только в get_catalog)."""
        return await self._request("GET", "/catalogs")

    async def get_catalog(self, catalog_id: int, *, include_deleted: bool = True) -> dict[str, Any]:
        """GET /catalogs/{id} — headers+items конкретного справочника. Живым
        тестом подтверждено: для справочника с deleted=True в списке /catalogs
        этот вызов отвечает 403 PyrusAccessDeniedError даже с include_deleted
        — удалённые справочники не читаемы через этот endpoint вообще, только
        их метаданные видны в списке. Вызывающий код должен ловить это
        отдельно и не считать ошибкой всего sync-прогона."""
        params = {"include_deleted": "true"} if include_deleted else None
        return await self._request("GET", f"/catalogs/{catalog_id}", params=params)

    async def get_knowledgebase_structure(self) -> dict[str, Any]:
        """Раздел G4/1: подтверждено документацией и живым тестом на реальном
        аккаунте, 2026-08-23 (26 разделов, 23 статьи)."""
        return await self._request("GET", "/knowledgebase/structure")

    async def get_knowledgebase_article(self, article_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/knowledgebase/{article_id}")

    async def download_file(self, file_id: int) -> bytes:
        """GET /files/download/{file-id} — бинарное тело вложения. Раздел
        G4/9: маршрут подтверждён живым HEAD-запросом (405 на неверный метод
        без скачивания содержимого) и офиц. документацией Pyrus API v4.
        Отдельный метод (не через _request) — ответ не JSON, а бинарные байты."""
        if self._access_token is None:
            await self.authenticate()

        reauthenticated = False
        retry_count = 0
        while True:
            assert self._api_url is not None  # noqa: S101 — гарантировано authenticate()
            url = f"{self._api_url}/files/download/{file_id}"
            try:
                response = await self._http.get(
                    url, headers={"Authorization": f"Bearer {self._access_token}"}
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                retry_count += 1
                if retry_count > _MAX_RETRIES:
                    raise PyrusTemporaryError(
                        f"Сетевая ошибка при скачивании файла Pyrus: {exc}"
                    ) from exc
                await self._sleep_backoff(retry_count)
                continue

            PYRUS_API_REQUESTS_TOTAL.labels(
                method="GET",
                endpoint="/files/download/{id}",
                status_code=str(response.status_code),
            ).inc()

            if response.status_code == 401 and not reauthenticated:
                reauthenticated = True
                self._access_token = None
                PYRUS_AUTH_REFRESH_TOTAL.inc()
                await self.authenticate()
                continue

            if response.status_code == 429 or self._is_rate_limit_error_body(response):
                retry_count += 1
                reset_seconds = self._parse_rate_limit_reset(response)
                logger.warning(
                    "pyrus_rate_limited",
                    reset_seconds=reset_seconds,
                    retry_count=retry_count,
                    status_code=response.status_code,
                    endpoint="files_download",
                )
                if retry_count > _MAX_RETRIES:
                    raise PyrusRateLimitError("Превышен лимит запросов Pyrus API при скачивании файла")
                await asyncio.sleep(reset_seconds)
                continue

            if response.status_code in _RETRYABLE_STATUS_CODES:
                retry_count += 1
                if retry_count > _MAX_RETRIES:
                    raise PyrusTemporaryError(
                        f"Pyrus API вернул {response.status_code} при скачивании файла "
                        f"после {retry_count} попыток"
                    )
                await self._sleep_backoff(retry_count)
                continue

            self._raise_for_status(response)
            return response.content

    @staticmethod
    def _build_register_params(
        *,
        item_count: int | None,
        include_archived: bool | None,
        created_after: str | None,
        created_before: str | None,
        modified_after: str | None,
        modified_before: str | None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if item_count is not None:
            params["item_count"] = item_count
        if include_archived is not None:
            params["include_archived"] = "y" if include_archived else "n"
        if created_after is not None:
            params["created_after"] = created_after
        if created_before is not None:
            params["created_before"] = created_before
        if modified_after is not None:
            params["modified_after"] = modified_after
        if modified_before is not None:
            params["modified_before"] = modified_before
        return params
