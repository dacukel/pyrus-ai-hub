"""Discovery/preview против реальной тестовой БД, но с полностью замоканным Pyrus API."""

import uuid

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.enums import SourceType
from app.db.models.source import PyrusSource
from app.services import discovery
from app.services.preview import SourceNotFoundError, preview_source

AUTH_URL = "https://accounts.pyrus.test/api/v4/auth"
API_URL = "https://api.pyrus.test"


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        pyrus_auth_url=AUTH_URL,
        pyrus_login="bot@example.com",
        pyrus_security_key="secret",
    )


def _mock_auth() -> None:
    respx.post(AUTH_URL).mock(
        return_value=httpx.Response(
            200, json={"access_token": "tok", "api_url": API_URL}
        )
    )


@respx.mock
async def test_discover_creates_sources_disabled_by_default(db_session: Session) -> None:
    _mock_auth()
    form_id = uuid.uuid4().int % 1_000_000
    list_id = uuid.uuid4().int % 1_000_000
    respx.get(f"{API_URL}/forms").mock(
        return_value=httpx.Response(
            200, json={"forms": [{"id": form_id, "name": "Тестовая форма"}]}
        )
    )
    respx.get(f"{API_URL}/lists").mock(
        return_value=httpx.Response(
            200, json={"lists": [{"id": list_id, "name": "Тестовый список"}]}
        )
    )

    result = await discovery.discover(db_session, actor="test", settings=_settings())

    assert result["forms_new"] == 1
    assert result["lists_new"] == 1

    form_source = db_session.execute(
        select(PyrusSource).where(
            PyrusSource.source_type == SourceType.FORM,
            PyrusSource.pyrus_source_id == str(form_id),
        )
    ).scalar_one()
    assert form_source.enabled is False
    assert form_source.name == "Тестовая форма"

    list_source = db_session.execute(
        select(PyrusSource).where(
            PyrusSource.source_type == SourceType.LIST,
            PyrusSource.pyrus_source_id == str(list_id),
        )
    ).scalar_one()
    assert list_source.enabled is False


@respx.mock
async def test_discover_is_idempotent_on_rerun(db_session: Session) -> None:
    _mock_auth()
    form_id = uuid.uuid4().int % 1_000_000
    respx.get(f"{API_URL}/forms").mock(
        return_value=httpx.Response(200, json={"forms": [{"id": form_id, "name": "Форма"}]})
    )
    respx.get(f"{API_URL}/lists").mock(return_value=httpx.Response(200, json={"lists": []}))

    first = await discovery.discover(db_session, actor="test", settings=_settings())
    second = await discovery.discover(db_session, actor="test", settings=_settings())

    assert first["forms_new"] == 1
    assert second["forms_new"] == 0
    assert second["forms_discovered"] == 1

    count = db_session.execute(
        select(PyrusSource).where(
            PyrusSource.source_type == SourceType.FORM,
            PyrusSource.pyrus_source_id == str(form_id),
        )
    ).scalars().all()
    assert len(count) == 1


@respx.mock
async def test_preview_returns_up_to_five_tasks(db_session: Session) -> None:
    _mock_auth()
    form_id = uuid.uuid4().int % 1_000_000
    source = PyrusSource(
        source_type=SourceType.FORM,
        pyrus_source_id=str(form_id),
        name="Форма превью",
        enabled=False,
    )
    db_session.add(source)
    db_session.commit()
    db_session.refresh(source)

    respx.get(f"{API_URL}/forms/{form_id}/register").mock(
        return_value=httpx.Response(
            200,
            json={
                "tasks": [
                    {
                        "id": i,
                        "create_date": "2026-01-01T00:00:00Z",
                        "last_modified_date": "2026-01-02T00:00:00Z",
                        "fields": [{"id": 1, "value": "x"}],
                    }
                    for i in range(1, 8)
                ]
            },
        )
    )

    result = await preview_source(db_session, source.id, actor="test", settings=_settings())

    assert result["task_count"] == 5
    assert all("id" in task for task in result["tasks"])


async def test_preview_unknown_source_raises_not_found(db_session: Session) -> None:
    with pytest.raises(SourceNotFoundError):
        await preview_source(db_session, source_id=-1, actor="test", settings=_settings())
