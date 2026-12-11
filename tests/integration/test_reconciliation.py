import datetime
import uuid

import httpx
import pytest
import respx
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.enums import SourceType
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask, PyrusTaskSource
from app.services.sync.reconciliation import reconcile

AUTH_URL = "https://accounts.pyrus.test/api/v4/auth"
API_URL = "https://api.pyrus.test"


def _settings() -> Settings:
    return Settings(
        _env_file=None, pyrus_auth_url=AUTH_URL, pyrus_login="bot", pyrus_security_key="key"
    )


def _mock_auth() -> None:
    respx.post(AUTH_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "api_url": API_URL})
    )


def _unique_id_base() -> int:
    """pyrus_task_id уникален глобально (как в реальном Pyrus) — свой диапазон на тест."""
    return uuid.uuid4().int % 900_000_000 + 1_000_000_000


@pytest.fixture
def source(db_session: Session) -> PyrusSource:
    form_id = uuid.uuid4().int % 1_000_000
    s = PyrusSource(
        source_type=SourceType.FORM, pyrus_source_id=str(form_id), name="Reconcile test", enabled=True
    )
    db_session.add(s)
    db_session.commit()
    db_session.refresh(s)
    return s


def _add_local_task(db: Session, source_id: int, pyrus_task_id: int) -> None:
    now = datetime.datetime.now(tz=datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=pyrus_task_id,
        normalized_payload={},
        first_seen_at=now,
        last_seen_at=now,
    )
    db.add(task)
    db.flush()
    db.add(PyrusTaskSource(task_id=task.id, source_id=source_id))
    db.commit()


@respx.mock
async def test_reconciliation_reports_consistent_when_matching(
    db_session: Session, source: PyrusSource
) -> None:
    _mock_auth()
    form_id = int(source.pyrus_source_id)
    b = _unique_id_base()
    ids = [b + 1, b + 2, b + 3]
    respx.get(f"{API_URL}/forms/{form_id}/register").mock(
        return_value=httpx.Response(200, json={"tasks": [{"id": i} for i in ids]})
    )
    for tid in ids:
        _add_local_task(db_session, source.id, tid)

    report = await reconcile(db_session, source.id, settings=_settings(), actor="test")

    assert report.pyrus_unique_ids == 3
    assert report.db_unique_ids == 3
    assert report.missing_locally == []
    assert report.unexpected_locally == []
    assert report.is_consistent is True


@respx.mock
async def test_reconciliation_detects_missing_and_unexpected(
    db_session: Session, source: PyrusSource
) -> None:
    _mock_auth()
    form_id = int(source.pyrus_source_id)
    b = _unique_id_base()
    i1, i2, i3, i4 = b + 1, b + 2, b + 3, b + 4
    # В Pyrus есть i1,i2,i3 — локально есть только i1 и i4 (i4 отсутствует в Pyrus-обходе).
    respx.get(f"{API_URL}/forms/{form_id}/register").mock(
        return_value=httpx.Response(
            200, json={"tasks": [{"id": i1}, {"id": i2}, {"id": i3}]}
        )
    )
    _add_local_task(db_session, source.id, i1)
    _add_local_task(db_session, source.id, i4)

    report = await reconcile(db_session, source.id, settings=_settings(), actor="test")

    assert report.missing_locally == [i2, i3]
    assert report.unexpected_locally == [i4]
    assert report.is_consistent is False


@respx.mock
async def test_reconciliation_does_not_delete_unexpected_rows(
    db_session: Session, source: PyrusSource
) -> None:
    _mock_auth()
    form_id = int(source.pyrus_source_id)
    b = _unique_id_base()
    orphan_id = b + 1
    respx.get(f"{API_URL}/forms/{form_id}/register").mock(
        return_value=httpx.Response(200, json={"tasks": []})
    )
    _add_local_task(db_session, source.id, orphan_id)

    report = await reconcile(db_session, source.id, settings=_settings(), actor="test")

    assert report.unexpected_locally == [orphan_id]
    # Задача не удалена — reconcile только докладывает, не изменяет данные.
    still_there = db_session.execute(
        PyrusTask.__table__.select().where(PyrusTask.pyrus_task_id == orphan_id)
    ).first()
    assert still_there is not None
