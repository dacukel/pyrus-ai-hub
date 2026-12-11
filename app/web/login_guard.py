"""Защита от подбора пароля: блокировка по логину после серии неудачных
попыток. Отдельно от общего rate limit (app/web/ratelimit.py) — тот
ограничивает частоту запросов с IP, это ограничивает количество неверных
паролей для конкретного логина независимо от того, с скольких IP их вводят."""

import contextlib

import redis


def _key(username: str) -> str:
    return f"login_failures:{username.strip().lower()}"


def is_locked_out(redis_client: redis.Redis, username: str, max_attempts: int) -> bool:
    try:
        raw = redis_client.get(_key(username))
    except redis.RedisError:
        return False
    if raw is None:
        return False
    return int(raw) >= max_attempts


def record_failure(redis_client: redis.Redis, username: str, lockout_seconds: int) -> int:
    key = _key(username)
    try:
        pipe = redis_client.pipeline()
        pipe.incr(key)
        pipe.expire(key, lockout_seconds, nx=True)
        count, _ = pipe.execute()
    except redis.RedisError:
        return 0
    return int(count)


def clear_failures(redis_client: redis.Redis, username: str) -> None:
    with contextlib.suppress(redis.RedisError):
        redis_client.delete(_key(username))
