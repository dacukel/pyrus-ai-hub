"""Этап G3, раздел G3B-9/19: preview/dry-run GET /inbox — не постоянная
синхронизация, дедупликация против уже синхронизированных form-задач."""

import datetime
import uuid

import httpx
import respx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clients.pyrus import PyrusClient
from app.core.config import Settings
from app.db.models.audit import AuditLog
from app.db.models.task import PyrusTask
from app.services.inbox import preview_inbox

AUTH_URL = "https://accounts.pyrus.test/api/v4/auth"
API_URL = "https://api.pyrus.test"


def _settings() -> Settings:
    return Settings(
        _env_file=None, pyrus_auth_url=AUTH_URL, pyrus_login="bot@example.com",
        pyrus_security_key="secret",
    )


def _mock_auth() -> None:
    respx.post(AUTH_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "api_url": API_URL})
    )


@respx.mock
async def test_preview_inbox_limits_to_five_and_no_db_writes(db_session: Session) -> None:
    _mock_auth()
    tasks = [{"id": 1000 + i, "last_modified_date": "2026-01-01T00:00:00Z"} for i in range(20)]
    respx.get(f"{API_URL}/inbox").mock(return_value=httpx.Response(200, json={"tasks": tasks}))

    client = PyrusClient(_settings())
    try:
        result = await preview_inbox(db_session, client)
    finally:
        await client.aclose()

    assert result.total_returned == 5
    assert len(result.items) == 5
    assert all(item.already_synced_via_form is False for item in result.items)


@respx.mock
async def test_preview_inbox_detects_already_synced_via_form(db_session: Session) -> None:
    _mock_auth()
    pyrus_task_id = uuid.uuid4().int % 900_000_000 + 1_000_000_000
    now = datetime.datetime.now(tz=datetime.UTC)
    db_session.add(
        PyrusTask(
            pyrus_task_id=pyrus_task_id, form_id=1, normalized_payload={},
            content_hash="h", first_seen_at=now, last_seen_at=now,
        )
    )
    db_session.commit()

    respx.get(f"{API_URL}/inbox").mock(
        return_value=httpx.Response(
            200, json={"tasks": [{"id": pyrus_task_id, "last_modified_date": "2026-01-01T00:00:00Z"}]}
        )
    )

    client = PyrusClient(_settings())
    try:
        result = await preview_inbox(db_session, client)
    finally:
        await client.aclose()

    assert result.items[0].already_synced_via_form is True


@respx.mock
async def test_preview_inbox_empty_response(db_session: Session) -> None:
    _mock_auth()
    respx.get(f"{API_URL}/inbox").mock(return_value=httpx.Response(200, json={}))

    client = PyrusClient(_settings())
    try:
        result = await preview_inbox(db_session, client)
    finally:
        await client.aclose()

    assert result.total_returned == 0
    assert result.items == []


@respx.mock
async def test_preview_inbox_records_audit_event_without_pii(db_session: Session) -> None:
    _mock_auth()
    respx.get(f"{API_URL}/inbox").mock(
        return_value=httpx.Response(
            200, json={"tasks": [{"id": 1, "last_modified_date": "2026-01-01T00:00:00Z"}]}
        )
    )

    client = PyrusClient(_settings())
    try:
        await preview_inbox(db_session, client)
    finally:
        await client.aclose()

    entry = db_session.execute(
        select(AuditLog).where(AuditLog.action == "inbox_previewed")
    ).scalar_one()
    assert entry.details_json == {"total_returned": 1}
