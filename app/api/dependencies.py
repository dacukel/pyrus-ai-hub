from collections.abc import Generator

import redis
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.session import get_db

__all__ = ["get_db", "get_settings"]


def get_redis_client(settings: Settings | None = None) -> Generator[redis.Redis, None, None]:
    settings = settings or get_settings()
    client = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=3)
    try:
        yield client
    finally:
        client.close()


def db_session_dependency() -> Generator[Session, None, None]:
    yield from get_db()
