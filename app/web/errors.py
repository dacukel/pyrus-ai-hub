"""Единый формат ошибок API (см. раздел AP мастер-промпта Этапа E):
{"error": {"code", "message", "request_id"}}. request_id подставляется
глобальным exception handler'ом в app.main из request.state.request_id."""

from fastapi import HTTPException


class ApiError(HTTPException):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.code = code
        super().__init__(status_code=status_code, detail=message)


class RateLimitedError(ApiError):
    def __init__(self, retry_after_seconds: int) -> None:
        self.retry_after_seconds = retry_after_seconds
        super().__init__(
            status_code=429,
            code="rate_limited",
            message="Слишком много запросов. Повторите попытку позже.",
        )
        self.headers = {"Retry-After": str(retry_after_seconds)}


class NotFoundApiError(ApiError):
    def __init__(self, message: str) -> None:
        super().__init__(status_code=404, code="not_found", message=message)


class ValidationApiError(ApiError):
    def __init__(self, message: str) -> None:
        super().__init__(status_code=422, code="invalid_request", message=message)
