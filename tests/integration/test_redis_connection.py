import redis

from app.core.config import get_settings


def test_redis_ping_succeeds() -> None:
    settings = get_settings()
    client = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=3)
    try:
        assert client.ping() is True
    finally:
        client.close()
