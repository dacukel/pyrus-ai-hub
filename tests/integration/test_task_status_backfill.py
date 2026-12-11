"""Этап G3, раздел G3B-7/19: was_reopened (по истории версий) и backfill
close_date/due_date для уже синхронизированных задач."""

import base64
import datetime
import os
import uuid

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.models.task import PyrusTask, PyrusTaskVersion
from app.services import crypto, task_status


def _b64_key() -> str:
    return base64.b64encode(os.urandom(32)).decode()


def _settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "_env_file": None,
        "pyrus_auth_url": "https://accounts.pyrus.test/api/v4/auth",
        "pyrus_login": "bot@example.com",
        "pyrus_security_key": "secret",
        "raw_payload_encryption_key": _b64_key(),
        "raw_payload_encryption_key_version": 1,
        "store_raw_pyrus_payload": True,
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def _make_task(db: Session) -> PyrusTask:
    now = datetime.datetime.now(tz=datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=uuid.uuid4().int % 900_000_000 + 1_000_000_000,
        form_id=1,
        normalized_payload={},
        content_hash="h",
        first_seen_at=now,
        last_seen_at=now,
    )
    db.add(task)
    db.flush()
    return task


def _add_version(db: Session, task: PyrusTask, is_closed: bool, when: datetime.datetime) -> None:
    db.add(
        PyrusTaskVersion(
            task_id=task.id,
            last_modified_date=when,
            content_hash=str(when),
            normalized_payload={"is_closed": is_closed},
            created_at=when,
        )
    )


def test_was_reopened_true_when_closed_then_opened_again(db_session: Session) -> None:
    task = _make_task(db_session)
    t0 = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    _add_version(db_session, task, is_closed=False, when=t0)
    _add_version(db_session, task, is_closed=True, when=t0 + datetime.timedelta(days=1))
    _add_version(db_session, task, is_closed=False, when=t0 + datetime.timedelta(days=2))
    db_session.commit()

    assert task_status.was_reopened(db_session, task.id) is True


def test_was_reopened_false_for_simple_close(db_session: Session) -> None:
    task = _make_task(db_session)
    t0 = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    _add_version(db_session, task, is_closed=False, when=t0)
    _add_version(db_session, task, is_closed=True, when=t0 + datetime.timedelta(days=1))
    db_session.commit()

    assert task_status.was_reopened(db_session, task.id) is False


def test_was_reopened_false_for_never_closed(db_session: Session) -> None:
    task = _make_task(db_session)
    t0 = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    _add_version(db_session, task, is_closed=False, when=t0)
    db_session.commit()

    assert task_status.was_reopened(db_session, task.id) is False


def test_backfill_populates_close_date_and_due_date_from_plaintext(db_session: Session) -> None:
    now = datetime.datetime.now(tz=datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=uuid.uuid4().int % 900_000_000 + 1_000_000_000,
        form_id=1,
        normalized_payload={
            "close_date": "2026-08-19T05:51:02Z",
            "due": "2026-08-26T12:15:00Z",
        },
        content_hash="h",
        first_seen_at=now,
        last_seen_at=now,
        close_date=None,
        due_date=None,
    )
    db_session.add(task)
    db_session.commit()
    db_session.refresh(task)

    settings = _settings()
    result = task_status.backfill_task_status_fully(
        db_session, batch_size=10, dry_run=False, settings=settings
    )
    assert result.tasks_updated >= 1

    db_session.refresh(task)
    assert task.close_date == datetime.datetime(2026, 8, 19, 5, 51, 2, tzinfo=datetime.UTC)
    assert task.due_date == datetime.datetime(2026, 8, 26, 12, 15, 0, tzinfo=datetime.UTC)


def test_backfill_decrypts_encrypted_payload_for_confidential_task(db_session: Session) -> None:
    settings = _settings()
    now = datetime.datetime.now(tz=datetime.UTC)
    full_payload = {"close_date": None, "due": "2026-09-01T00:00:00Z"}
    encrypted = crypto.encrypt_payload(full_payload, settings)

    task = PyrusTask(
        pyrus_task_id=uuid.uuid4().int % 900_000_000 + 1_000_000_000,
        form_id=1,
        normalized_payload={"_storage_mode": "redacted_safe_storage"},
        encrypted_raw_payload=encrypted,
        content_hash="h",
        first_seen_at=now,
        last_seen_at=now,
        close_date=None,
        due_date=None,
    )
    db_session.add(task)
    db_session.commit()
    db_session.refresh(task)

    result = task_status.backfill_task_status_fully(
        db_session, batch_size=10, dry_run=False, settings=settings
    )
    assert result.tasks_updated >= 1

    db_session.refresh(task)
    assert task.due_date == datetime.datetime(2026, 9, 1, 0, 0, 0, tzinfo=datetime.UTC)


def test_backfill_dry_run_changes_nothing(db_session: Session) -> None:
    now = datetime.datetime.now(tz=datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=uuid.uuid4().int % 900_000_000 + 1_000_000_000,
        form_id=1,
        normalized_payload={"due": "2026-09-01T00:00:00Z"},
        content_hash="h",
        first_seen_at=now,
        last_seen_at=now,
        due_date=None,
    )
    db_session.add(task)
    db_session.commit()
    db_session.refresh(task)

    settings = _settings()
    task_status.backfill_task_status_fully(
        db_session, batch_size=10, dry_run=True, settings=settings
    )
    db_session.refresh(task)
    assert task.due_date is None
