import datetime
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.security import hash_password
from app.db.models.task import PyrusTask
from app.db.models.user import User


def test_user_username_unique_constraint(db_session: Session) -> None:
    username = f"test_{uuid.uuid4().hex[:12]}"
    db_session.add(User(username=username, password_hash=hash_password("x"), is_admin=False))
    db_session.commit()

    db_session.add(User(username=username, password_hash=hash_password("y"), is_admin=False))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_pyrus_task_unique_by_pyrus_task_id(db_session: Session) -> None:
    now = datetime.datetime.now(tz=datetime.UTC)
    pyrus_task_id = uuid.uuid4().int % 1_000_000_000

    db_session.add(
        PyrusTask(
            pyrus_task_id=pyrus_task_id,
            normalized_payload={"fields": []},
            first_seen_at=now,
            last_seen_at=now,
        )
    )
    db_session.commit()

    stored = db_session.execute(
        select(PyrusTask).where(PyrusTask.pyrus_task_id == pyrus_task_id)
    ).scalar_one()
    assert stored.normalized_payload == {"fields": []}

    db_session.add(
        PyrusTask(
            pyrus_task_id=pyrus_task_id,
            normalized_payload={},
            first_seen_at=now,
            last_seen_at=now,
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
