"""GATE D: полная синхронизация справочников Pyrus (GET /catalogs + GET
/catalogs/{id}) в pyrus_catalogs/headers/items/versions — content-hash diff
(Pyrus не даёт modified_after для каталогов), удалённые справочники не
запрашиваются detail-эндпоинтом (живым тестом подтверждено: 403 даже с
include_deleted), исчезнувшие элементы помечаются removed_at, не удаляются."""

import httpx
import respx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clients.pyrus import PyrusClient
from app.core.config import Settings
from app.db.enums import CatalogAccessStatus, SyncStatus
from app.db.models.catalog import (
    PyrusCatalog,
    PyrusCatalogHeader,
    PyrusCatalogItem,
    PyrusCatalogVersion,
)
from app.services.sync import catalogs as catalogs_service

AUTH_URL = "https://accounts.pyrus.test/api/v4/auth"
API_URL = "https://api.pyrus.test"


def _settings() -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[arg-type]
        pyrus_auth_url=AUTH_URL,
        pyrus_login="bot@example.com",
        pyrus_security_key="secret",
    )


@respx.mock
async def _run(db: Session, listing: dict, details: dict[int, dict | httpx.Response]) -> catalogs_service.PyrusCatalogSyncRun:
    # @respx.mock на хелпере (не на test_*) — каждый вызов получает свежий
    # изолированный роутер, что нужно тестам, вызывающим _run дважды подряд
    # (повторный sync с другим ответом API) — см. тот же паттерн в
    # test_knowledge_sync.py::_run_sync_custom.
    respx.post(AUTH_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "api_url": API_URL})
    )
    respx.get(f"{API_URL}/catalogs").mock(return_value=httpx.Response(200, json=listing))
    for catalog_id, payload in details.items():
        response = payload if isinstance(payload, httpx.Response) else httpx.Response(200, json=payload)
        respx.get(f"{API_URL}/catalogs/{catalog_id}").mock(return_value=response)

    run = catalogs_service.create_sync_run(db)
    async with PyrusClient(_settings()) as client:
        return await catalogs_service.execute_sync_run(db, run.id, client)


async def test_sync_creates_catalog_headers_and_items(db_session: Session) -> None:
    listing = {
        "catalogs": [
            {"catalog_id": 900001, "name": "Тип договора", "source_type": "default", "version": 111, "deleted": False}
        ]
    }
    detail = {
        "catalog_id": 900001, "name": "Тип договора", "version": 111, "deleted": False,
        "catalog_headers": [{"name": "Код", "type": "text"}, {"name": "Название", "type": "text"}],
        "items": [
            {"item_id": 1, "values": ["1", "Аренда"]},
            {"item_id": 2, "values": ["2", "Подряд"]},
        ],
    }
    run = await _run(db_session, listing, {900001: detail})

    assert run.status == SyncStatus.SUCCESS
    assert run.catalogs_discovered == 1
    assert run.catalogs_synced == 1
    assert run.items_upserted == 2

    catalog = db_session.execute(
        select(PyrusCatalog).where(PyrusCatalog.catalog_id == 900001)
    ).scalar_one()
    assert catalog.access_status == CatalogAccessStatus.ACCESSIBLE
    assert catalog.content_hash is not None

    headers = db_session.execute(
        select(PyrusCatalogHeader).where(PyrusCatalogHeader.catalog_id == catalog.id).order_by(PyrusCatalogHeader.position)
    ).scalars().all()
    assert [h.name for h in headers] == ["Код", "Название"]

    items = db_session.execute(
        select(PyrusCatalogItem).where(PyrusCatalogItem.catalog_id == catalog.id)
    ).scalars().all()
    assert {i.pyrus_item_id for i in items} == {1, 2}
    assert all(i.removed_at is None for i in items)

    versions = db_session.execute(
        select(PyrusCatalogVersion).where(PyrusCatalogVersion.catalog_id == catalog.id)
    ).scalars().all()
    assert len(versions) == 1


async def test_deleted_catalog_skips_detail_call_and_marks_inaccessible(db_session: Session) -> None:
    listing = {
        "catalogs": [
            {"catalog_id": 900002, "name": "Старый справочник", "version": 5, "deleted": True}
        ]
    }
    # Намеренно НЕ регистрируем respx-мок для GET /catalogs/900002 — если код
    # всё же его вызовет, respx поднимет AllMockedAssertionError и тест упадёт,
    # что и доказывает "не тратим вызов".
    run = await _run(db_session, listing, {})

    assert run.status == SyncStatus.SUCCESS
    assert run.catalogs_skipped_deleted == 1
    assert run.catalogs_synced == 0

    catalog = db_session.execute(
        select(PyrusCatalog).where(PyrusCatalog.catalog_id == 900002)
    ).scalar_one()
    assert catalog.access_status == CatalogAccessStatus.DELETED_INACCESSIBLE
    assert catalog.deleted is True


async def test_unchanged_content_does_not_create_new_version(db_session: Session) -> None:
    listing = {
        "catalogs": [{"catalog_id": 700020, "name": "ЦФО", "version": 1, "deleted": False}]
    }
    detail = {
        "catalog_id": 700020, "name": "ЦФО", "version": 1, "deleted": False,
        "catalog_headers": [{"name": "Код", "type": "text"}],
        "items": [{"item_id": 10, "values": ["A"]}],
    }
    run1 = await _run(db_session, listing, {700020: detail})
    assert run1.catalogs_synced == 1

    # version в списке выросла (Pyrus увеличивает version даже без изменения
    # items — живым тестом подтверждено), но headers/items идентичны.
    listing2 = {
        "catalogs": [{"catalog_id": 700020, "name": "ЦФО", "version": 2, "deleted": False}]
    }
    run2 = await _run(db_session, listing2, {700020: detail})
    assert run2.catalogs_unchanged == 1
    assert run2.catalogs_synced == 0

    versions = db_session.execute(
        select(PyrusCatalogVersion).where(PyrusCatalogVersion.catalog_id.in_(
            select(PyrusCatalog.id).where(PyrusCatalog.catalog_id == 700020)
        ))
    ).scalars().all()
    assert len(versions) == 1  # не 2 — контент не менялся


async def test_item_disappearing_is_marked_removed_not_deleted(db_session: Session) -> None:
    listing = {
        "catalogs": [{"catalog_id": 700021, "name": "Объекты", "version": 1, "deleted": False}]
    }
    detail_v1 = {
        "catalog_id": 700021, "name": "Объекты", "version": 1, "deleted": False,
        "catalog_headers": [{"name": "Название", "type": "text"}],
        "items": [{"item_id": 20, "values": ["Склад А"]}, {"item_id": 21, "values": ["Склад Б"]}],
    }
    await _run(db_session, listing, {700021: detail_v1})

    detail_v2 = {
        "catalog_id": 700021, "name": "Объекты", "version": 2, "deleted": False,
        "catalog_headers": [{"name": "Название", "type": "text"}],
        "items": [{"item_id": 20, "values": ["Склад А"]}],  # item_id=21 пропал
    }
    listing2 = {
        "catalogs": [{"catalog_id": 700021, "name": "Объекты", "version": 2, "deleted": False}]
    }
    run2 = await _run(db_session, listing2, {700021: detail_v2})
    assert run2.items_removed == 1

    catalog = db_session.execute(
        select(PyrusCatalog).where(PyrusCatalog.catalog_id == 700021)
    ).scalar_one()
    items = {
        i.pyrus_item_id: i
        for i in db_session.execute(
            select(PyrusCatalogItem).where(PyrusCatalogItem.catalog_id == catalog.id)
        ).scalars().all()
    }
    assert len(items) == 2  # обе строки всё ещё в БД — не удалены физически
    assert items[20].removed_at is None
    assert items[21].removed_at is not None
