from collections.abc import Generator
from typing import Annotated

import redis
from fastapi import Depends, Request

from app.core.config import Settings, get_settings


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def get_redis(settings: Annotated[Settings, Depends(get_settings)]) -> Generator[redis.Redis, None, None]:
    client = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=3)
    try:
        yield client
    finally:
        client.close()


def get_redis_sync() -> redis.Redis:
    """Для кода вне FastAPI dependency injection (MCP-сервер — отдельный
    ASGI-процесс без Depends). Вызывающий обязан закрыть клиент."""
    return redis.Redis.from_url(get_settings().redis_url, socket_connect_timeout=3)
