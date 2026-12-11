"""GATE C, раздел 5: backfill event_detail (approval_choice/reassigned_to)
для уже синхронизированных approval/reassignment комментариев.

only_task_ids используется во всех тестах для точечной изоляции от
реальных production-данных под тем же db_session (SAVEPOINT-обёрнутая
реальная БД, см. conftest.py) — та же причина, что monkeypatch
sources_for_tier в test_tier_sync_task.py."""

import base64
import datetime
import os
import uuid

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.models.task import PyrusComment, PyrusTask
from app.services import comment_backfill, crypto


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


def _make_task(db: Session, *, normalized_payload: dict | None = None, encrypted_raw_payload: bytes | None = None) -> PyrusTask:
    now = datetime.datetime.now(tz=datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=uuid.uuid4().int % 900_000_000 + 1_000_000_000,
        form_id=1,
        normalized_payload=normalized_payload or {},
        encrypted_raw_payload=encrypted_raw_payload,
        content_hash="h",
        first_seen_at=now,
        last_seen_at=now,
    )
    db.add(task)
    db.flush()
    return task


def _add_comment(db: Session, task: PyrusTask, *, pyrus_comment_id: int, event_type: str) -> PyrusComment:
    now = datetime.datetime.now(tz=datetime.UTC)
    comment = PyrusComment(
        pyrus_comment_id=pyrus_comment_id, task_id=task.id, create_date=now,
        author_ref={}, event_type=event_type, event_detail=None, created_at=now,
    )
    db.add(comment)
    db.flush()
    return comment


def test_backfill_fills_approval_choice_from_plaintext_payload(db_session: Session) -> None:
    task = _make_task(
        db_session,
        normalized_payload={"comments": [{"id": 501, "approval_choice": "rejected"}]},
    )
    _add_comment(db_session, task, pyrus_comment_id=501, event_type="approval")

    result = comment_backfill.backfill_comment_event_detail_fully(
        db_session, batch_size=200, dry_run=False, settings=_settings(), only_task_ids={task.id},
    )
    assert result == comment_backfill.CommentBackfillResult(
        tasks_scanned=1, comments_updated=1, tasks_decrypt_failed=0, last_task_id=task.id,
    )

    row = db_session.query(PyrusComment).filter_by(pyrus_comment_id=501).one()
    assert row.event_detail == {"approval_choice": "rejected"}


def test_backfill_fills_reassigned_to_from_encrypted_payload(db_session: Session) -> None:
    settings = _settings()
    raw = {
        "comments": [
            {"id": 502, "reassigned_to": {"id": 77, "first_name": "Иван", "last_name": "Петров", "email": "ip@example.com"}},
        ]
    }
    encrypted = crypto.encrypt_payload(raw, settings)
    task = _make_task(db_session, encrypted_raw_payload=encrypted)
    _add_comment(db_session, task, pyrus_comment_id=502, event_type="reassignment")

    result = comment_backfill.backfill_comment_event_detail_fully(
        db_session, batch_size=200, dry_run=False, settings=settings, only_task_ids={task.id},
    )
    assert result.comments_updated == 1

    row = db_session.query(PyrusComment).filter_by(pyrus_comment_id=502).one()
    assert row.event_detail == {
        "reassigned_to": {"id": 77, "first_name": "Иван", "last_name": "Петров", "email": "ip@example.com"}
    }


def test_backfill_dry_run_does_not_persist(db_session: Session) -> None:
    task = _make_task(
        db_session,
        normalized_payload={"comments": [{"id": 503, "approval_choice": "approved"}]},
    )
    _add_comment(db_session, task, pyrus_comment_id=503, event_type="approval")

    result = comment_backfill.backfill_comment_event_detail_fully(
        db_session, batch_size=200, dry_run=True, settings=_settings(), only_task_ids={task.id},
    )
    assert result.comments_updated == 1

    row = db_session.query(PyrusComment).filter_by(pyrus_comment_id=503).one()
    assert row.event_detail is None


def test_backfill_skips_comment_already_backfilled(db_session: Session) -> None:
    task = _make_task(
        db_session,
        normalized_payload={"comments": [{"id": 504, "approval_choice": "approved"}]},
    )
    comment = _add_comment(db_session, task, pyrus_comment_id=504, event_type="approval")
    comment.event_detail = {"approval_choice": "approved"}
    db_session.commit()

    result = comment_backfill.backfill_comment_event_detail_fully(
        db_session, batch_size=200, dry_run=False, settings=_settings(), only_task_ids={task.id},
    )
    assert result == comment_backfill.CommentBackfillResult(
        tasks_scanned=0, comments_updated=0, tasks_decrypt_failed=0, last_task_id=None,
    )


def test_backfill_counts_decrypt_failure(db_session: Session) -> None:
    settings = _settings()
    raw = {"comments": [{"id": 505, "approval_choice": "approved"}]}
    encrypted = crypto.encrypt_payload(raw, settings)
    task = _make_task(db_session, encrypted_raw_payload=encrypted)
    _add_comment(db_session, task, pyrus_comment_id=505, event_type="approval")

    wrong_key_settings = _settings(raw_payload_encryption_key=_b64_key())
    result = comment_backfill.backfill_comment_event_detail_fully(
        db_session, batch_size=200, dry_run=False, settings=wrong_key_settings, only_task_ids={task.id},
    )
    assert result == comment_backfill.CommentBackfillResult(
        tasks_scanned=1, comments_updated=0, tasks_decrypt_failed=1, last_task_id=task.id,
    )

    row = db_session.query(PyrusComment).filter_by(pyrus_comment_id=505).one()
    assert row.event_detail is None


def test_backfill_event_type_reclassifies_returned_to_step(db_session: Session) -> None:
    """GATE D.2, раздел 7: живая форма (задача 7000000001) — комментарий с
    reset_to_step изначально засинхронизирован как event_type="comment"
    (старая классификация: text побеждал структурный сигнал). Backfill
    должен исправить и event_type, и event_detail."""
    task = _make_task(
        db_session,
        normalized_payload={
            "comments": [
                {
                    "id": 601, "text": "Не найден согласованный бюджет...",
                    "changed_step": 2, "reset_to_step": 1,
                }
            ]
        },
    )
    _add_comment(db_session, task, pyrus_comment_id=601, event_type="comment")

    result = comment_backfill.backfill_comment_event_type_fully(
        db_session, batch_size=200, dry_run=False, settings=_settings(), only_task_ids={task.id},
    )
    assert result.comments_updated == 1

    row = db_session.query(PyrusComment).filter_by(pyrus_comment_id=601).one()
    assert row.event_type == "returned_to_step"
    assert row.event_detail == {"reset_to_step": 1}


def test_backfill_event_type_reclassifies_reopened_as_decision_revoked(db_session: Session) -> None:
    task = _make_task(
        db_session,
        normalized_payload={"comments": [{"id": 602, "action": "reopened"}]},
    )
    _add_comment(db_session, task, pyrus_comment_id=602, event_type="system_event")

    result = comment_backfill.backfill_comment_event_type_fully(
        db_session, batch_size=200, dry_run=False, settings=_settings(), only_task_ids={task.id},
    )
    assert result.comments_updated == 1

    row = db_session.query(PyrusComment).filter_by(pyrus_comment_id=602).one()
    assert row.event_type == "decision_revoked"
    assert row.event_detail == {"action": "reopened"}


def test_backfill_event_type_skips_correctly_classified_comments(db_session: Session) -> None:
    """Обычный комментарий без структурных полей — не трогается."""
    task = _make_task(
        db_session,
        normalized_payload={"comments": [{"id": 603, "text": "обычный комментарий"}]},
    )
    _add_comment(db_session, task, pyrus_comment_id=603, event_type="comment")

    result = comment_backfill.backfill_comment_event_type_fully(
        db_session, batch_size=200, dry_run=False, settings=_settings(), only_task_ids={task.id},
    )
    assert result.comments_updated == 0
