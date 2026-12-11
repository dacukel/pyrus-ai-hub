"""Распределённая блокировка синхронизации источника через Redis.

Предотвращает одновременный запуск двух sync (historical/incremental) для
одного и того же source_id.
"""

import uuid
from types import TracebackType

import redis

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError

_LOCK_KEY_PREFIX = "pyrus_ai:sync_lock:source:"
_DEFAULT_TTL_SECONDS = 1800  # 30 минут, продлевается heartbeat-ом во время sync

_RELEASE_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""

_RENEW_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("expire", KEYS[1], ARGV[2])
else
    return 0
end
"""


class SourceLockedError(AppError):
    """Для этого source уже выполняется другая синхронизация."""


class SyncSourceLock:
    """Использовать как context manager: `with SyncSourceLock(source_id, owner=run_id): ...`."""

    def __init__(
        self,
        source_id: int,
        owner: str | None = None,
        ttl_seconds: int = _DEFAULT_TTL_SECONDS,
        settings: Settings | None = None,
    ) -> None:
        settings = settings or get_settings()
        self._redis = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=3)
        self._key = f"{_LOCK_KEY_PREFIX}{source_id}"
        self._owner = owner or str(uuid.uuid4())
        self._ttl_seconds = ttl_seconds
        self._release_script = self._redis.register_script(_RELEASE_SCRIPT)
        self._renew_script = self._redis.register_script(_RENEW_SCRIPT)

    def acquire(self) -> None:
        acquired = self._redis.set(
            self._key, self._owner, nx=True, ex=self._ttl_seconds
        )
        if not acquired:
            raise SourceLockedError(
                f"Источник заблокирован другой синхронизацией (ключ {self._key})"
            )

    def renew(self) -> None:
        self._renew_script(keys=[self._key], args=[self._owner, self._ttl_seconds])

    def release(self) -> None:
        self._release_script(keys=[self._key], args=[self._owner])
        self._redis.close()

    def __enter__(self) -> "SyncSourceLock":
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.release()
