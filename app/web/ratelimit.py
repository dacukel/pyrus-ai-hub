"""Rate limiting через Redis (fixed window). Один общий помощник для
login/search/integration API/export — не единый глобальный лимит на всё
приложение (не должен блокировать healthz/readyz)."""

import redis


class RateLimitExceededError(Exception):
    def __init__(self, retry_after_seconds: int) -> None:
        self.retry_after_seconds = retry_after_seconds
        super().__init__(f"Rate limit exceeded, retry after {retry_after_seconds}s")


def check_rate_limit(
    redis_client: redis.Redis,
    *,
    scope: str,
    identifier: str,
    limit: int,
    window_seconds: int,
) -> tuple[bool, int]:
    """Возвращает (allowed, current_count). Fail-open при недоступности Redis —
    отказ Redis не должен положить весь сервис (best-effort защита)."""
    key = f"ratelimit:{scope}:{identifier}"
    try:
        pipe = redis_client.pipeline()
        pipe.incr(key)
        pipe.expire(key, window_seconds, nx=True)
        count, _ = pipe.execute()
    except redis.RedisError:
        return True, 0
    return int(count) <= limit, int(count)


def enforce_rate_limit(
    redis_client: redis.Redis,
    *,
    scope: str,
    identifier: str,
    limit: int,
    window_seconds: int,
) -> None:
    allowed, _ = check_rate_limit(
        redis_client, scope=scope, identifier=identifier, limit=limit, window_seconds=window_seconds
    )
    if not allowed:
        raise RateLimitExceededError(retry_after_seconds=window_seconds)
