import uuid

import pytest

from app.services.sync.lock import SourceLockedError, SyncSourceLock


def test_lock_prevents_concurrent_acquisition_for_same_source() -> None:
    source_id = uuid.uuid4().int % 1_000_000
    lock_a = SyncSourceLock(source_id, owner="run-a", ttl_seconds=5)
    lock_b = SyncSourceLock(source_id, owner="run-b", ttl_seconds=5)
    lock_a.acquire()
    try:
        with pytest.raises(SourceLockedError):
            lock_b.acquire()
    finally:
        lock_a.release()


def test_lock_release_allows_reacquire() -> None:
    source_id = uuid.uuid4().int % 1_000_000
    lock_a = SyncSourceLock(source_id, owner="run-a", ttl_seconds=5)
    lock_a.acquire()
    lock_a.release()

    lock_b = SyncSourceLock(source_id, owner="run-b", ttl_seconds=5)
    lock_b.acquire()
    lock_b.release()


def test_lock_context_manager_releases_on_exit() -> None:
    source_id = uuid.uuid4().int % 1_000_000
    with SyncSourceLock(source_id, owner="run-a", ttl_seconds=5):
        pass
    # Если lock не освободился — второй acquire упадёт.
    lock_b = SyncSourceLock(source_id, owner="run-b", ttl_seconds=5)
    lock_b.acquire()
    lock_b.release()


def test_release_does_not_affect_lock_held_by_different_owner() -> None:
    source_id = uuid.uuid4().int % 1_000_000
    lock_a = SyncSourceLock(source_id, owner="run-a", ttl_seconds=5)
    lock_a.acquire()
    try:
        # "Чужой" release с owner=run-b не должен снять чужой lock.
        foreign = SyncSourceLock(source_id, owner="run-b", ttl_seconds=5)
        foreign.release()

        with pytest.raises(SourceLockedError):
            SyncSourceLock(source_id, owner="run-c", ttl_seconds=5).acquire()
    finally:
        lock_a.release()
