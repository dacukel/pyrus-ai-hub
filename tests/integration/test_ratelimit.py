import uuid

import pytest
import redis

from app.core.config import get_settings
from app.web.login_guard import clear_failures, is_locked_out, record_failure
from app.web.ratelimit import RateLimitExceededError, check_rate_limit, enforce_rate_limit


@pytest.fixture
def redis_client():  # noqa: ANN201 - фикстура, тип выводится pytest
    settings = get_settings()
    client = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=3)
    try:
        yield client
    finally:
        client.close()


def _unique_scope() -> str:
    return f"test-{uuid.uuid4().hex}"


def test_requests_within_limit_are_allowed(redis_client: redis.Redis) -> None:
    scope = _unique_scope()
    for _ in range(3):
        allowed, _count = check_rate_limit(
            redis_client, scope=scope, identifier="1.2.3.4", limit=5, window_seconds=60
        )
        assert allowed is True
    redis_client.delete(f"ratelimit:{scope}:1.2.3.4")


def test_requests_beyond_limit_are_rejected(redis_client: redis.Redis) -> None:
    scope = _unique_scope()
    identifier = "5.6.7.8"
    for _ in range(3):
        check_rate_limit(redis_client, scope=scope, identifier=identifier, limit=3, window_seconds=60)
    allowed, count = check_rate_limit(
        redis_client, scope=scope, identifier=identifier, limit=3, window_seconds=60
    )
    assert allowed is False
    assert count == 4
    redis_client.delete(f"ratelimit:{scope}:{identifier}")


def test_enforce_rate_limit_raises_when_exceeded(redis_client: redis.Redis) -> None:
    scope = _unique_scope()
    identifier = "9.9.9.9"
    for _ in range(2):
        enforce_rate_limit(redis_client, scope=scope, identifier=identifier, limit=2, window_seconds=60)
    with pytest.raises(RateLimitExceededError):
        enforce_rate_limit(redis_client, scope=scope, identifier=identifier, limit=2, window_seconds=60)
    redis_client.delete(f"ratelimit:{scope}:{identifier}")


def test_login_lockout_after_max_attempts(redis_client: redis.Redis) -> None:
    username = f"lockout_test_{uuid.uuid4().hex}"
    assert is_locked_out(redis_client, username, max_attempts=5) is False
    for _ in range(5):
        record_failure(redis_client, username, lockout_seconds=60)
    assert is_locked_out(redis_client, username, max_attempts=5) is True
    clear_failures(redis_client, username)
    assert is_locked_out(redis_client, username, max_attempts=5) is False


def test_login_failures_cleared_on_success(redis_client: redis.Redis) -> None:
    username = f"clear_test_{uuid.uuid4().hex}"
    record_failure(redis_client, username, lockout_seconds=60)
    record_failure(redis_client, username, lockout_seconds=60)
    clear_failures(redis_client, username)
    assert is_locked_out(redis_client, username, max_attempts=1) is False
