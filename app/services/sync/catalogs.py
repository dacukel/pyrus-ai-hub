"""GATE D, доп. подэтап "Pyrus API account, catalogs and event ingestion":
полная синхронизация справочников Pyrus (GET /catalogs + GET /catalogs/{id})
в pyrus_catalogs/headers/items/versions. Никогда не используется как замена
production-Pyrus ручной выгрузкой XLSX/CSV — та только для контрольной сверки.

Pyrus не даёт modified_after для каталогов (raw "version" растёт даже без
изменения items — живым тестом подтверждено), поэтому единственный надёжный
способ обнаружить изменение — content_hash по стабильно сериализованным
headers+items, сравниваемый на каждом sync-прогоне.
"""

import datetime
import hashlib
import json
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.clients.pyrus import PyrusClient
from app.core.exceptions import PyrusAccessDeniedError
from app.core.logging import get_logger
from app.db.enums import CatalogAccessStatus, Completeness, SyncStatus
from app.db.models.audit import AuditLog
from app.db.models.catalog import (
    PyrusCatalog,
    PyrusCatalogHeader,
    PyrusCatalogItem,
    PyrusCatalogSyncRun,
    PyrusCatalogVersion,
)

logger = get_logger(__name__)


def _parse_dt(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))


def _content_hash(headers: list[dict[str, Any]], items: list[dict[str, Any]]) -> str:
    payload = json.dumps(
        {"headers": headers, "items": items}, sort_keys=True, ensure_ascii=False, default=str
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _item_hash(values: list[Any]) -> str:
    payload = json.dumps(values, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def create_sync_run(db: Session) -> PyrusCatalogSyncRun:
    now = datetime.datetime.now(tz=datetime.UTC)
    run = PyrusCatalogSyncRun(
        status=SyncStatus.RUNNING,
        completeness=Completeness.UNKNOWN,
        started_at=now,
        last_heartbeat_at=now,
    )
    db.add(run)
    db.add(
        AuditLog(
            actor="system",
            action="catalog_sync_started",
            entity_type="catalog_sync_run",
            entity_id=None,
            details_json={},
            created_at=now,
        )
    )
    db.commit()
    db.refresh(run)
    return run


def _upsert_catalog_metadata(db: Session, entry: dict[str, Any]) -> PyrusCatalog:
    catalog_id = entry["catalog_id"]
    catalog = db.execute(
        select(PyrusCatalog).where(PyrusCatalog.catalog_id == catalog_id)
    ).scalar_one_or_none()
    if catalog is None:
        catalog = PyrusCatalog(catalog_id=catalog_id, name=entry.get("name", ""))
        db.add(catalog)
        db.flush()

    catalog.name = entry.get("name", catalog.name)
    catalog.source_type = entry.get("source_type")
    catalog.pyrus_version = entry.get("version")
    catalog.deleted = bool(entry.get("deleted", False))
    catalog.last_change_date = _parse_dt(entry.get("last_change_date"))
    catalog.supervisors = entry.get("supervisors")
    catalog.column_settings = entry.get("column_settings")
    return catalog


def _sync_catalog_content(
    db: Session, catalog: PyrusCatalog, detail: dict[str, Any], run: PyrusCatalogSyncRun, now: datetime.datetime
) -> bool:
    """Возвращает True, если содержимое реально изменилось (content_hash)."""
    headers = detail.get("catalog_headers", [])
    items = detail.get("items", [])
    content_hash = _content_hash(headers, items)

    if content_hash == catalog.content_hash:
        return False

    db.execute(delete(PyrusCatalogHeader).where(PyrusCatalogHeader.catalog_id == catalog.id))
    for position, header in enumerate(headers):
        db.add(
            PyrusCatalogHeader(
                catalog_id=catalog.id,
                position=position,
                name=header.get("name", ""),
                header_type=header.get("type"),
            )
        )

    existing_items = {
        item.pyrus_item_id: item
        for item in db.execute(
            select(PyrusCatalogItem).where(PyrusCatalogItem.catalog_id == catalog.id)
        ).scalars().all()
    }
    seen_pyrus_item_ids: set[int] = set()
    for item_entry in items:
        pyrus_item_id = item_entry["item_id"]
        seen_pyrus_item_ids.add(pyrus_item_id)
        values = item_entry.get("values", [])
        item_hash = _item_hash(values)
        existing = existing_items.get(pyrus_item_id)
        if existing is None:
            db.add(
                PyrusCatalogItem(
                    catalog_id=catalog.id,
                    pyrus_item_id=pyrus_item_id,
                    values=values,
                    content_hash=item_hash,
                    first_seen_at=now,
                    last_seen_at=now,
                    removed_at=None,
                )
            )
            run.items_upserted += 1
        else:
            existing.last_seen_at = now
            existing.removed_at = None
            if existing.content_hash != item_hash:
                existing.values = values
                existing.content_hash = item_hash
                run.items_upserted += 1

    # Раздел "не удалять физически" — пропавший из ответа API элемент
    # помечается removed_at, а не удаляется строкой.
    for pyrus_item_id, item in existing_items.items():
        if pyrus_item_id not in seen_pyrus_item_ids and item.removed_at is None:
            item.removed_at = now
            run.items_removed += 1

    db.add(
        PyrusCatalogVersion(
            catalog_id=catalog.id,
            pyrus_version=catalog.pyrus_version,
            content_hash=content_hash,
            headers_snapshot=headers,
            item_count=len(items),
            captured_at=now,
        )
    )
    catalog.content_hash = content_hash
    return True


async def execute_sync_run(db: Session, run_id: int, client: PyrusClient) -> PyrusCatalogSyncRun:
    """`client` передаётся вызывающим кодом (см. sync_knowledge_base) — не
    создаётся внутри, чтобы respx-моки в тестах могли перехватывать вызовы
    через уже сконфигурированный тестовый PyrusClient/Settings."""
    run = db.get(PyrusCatalogSyncRun, run_id)
    if run is None:
        raise ValueError(f"catalog sync run id={run_id} не найден")

    try:
        listing = await client.get_catalogs()
    except Exception as exc:
        run.status = SyncStatus.FAILED
        run.completeness = Completeness.INCOMPLETE
        run.error = str(exc)
        run.finished_at = datetime.datetime.now(tz=datetime.UTC)
        db.commit()
        raise

    catalogs = listing.get("catalogs", [])
    run.catalogs_discovered = len(catalogs)
    db.commit()

    for entry in catalogs:
        now = datetime.datetime.now(tz=datetime.UTC)
        catalog = _upsert_catalog_metadata(db, entry)

        if catalog.deleted:
            # Живым тестом подтверждено (2026-08-27): GET /catalogs/{id}
            # отвечает 403 для справочников с deleted=True даже с
            # include_deleted=true — не тратим вызов, метаданные списка
            # уже сохранены выше.
            catalog.access_status = CatalogAccessStatus.DELETED_INACCESSIBLE
            catalog.access_error = None
            catalog.last_synced_at = now
            run.catalogs_skipped_deleted += 1
            run.last_heartbeat_at = now
            db.commit()
            continue

        try:
            detail = await client.get_catalog(catalog.catalog_id, include_deleted=True)
        except PyrusAccessDeniedError as exc:
            catalog.access_status = CatalogAccessStatus.DELETED_INACCESSIBLE
            catalog.access_error = str(exc)
            catalog.last_synced_at = now
            run.catalogs_skipped_deleted += 1
            run.last_heartbeat_at = now
            db.commit()
            continue
        except Exception as exc:  # noqa: BLE001 — единичный каталог не должен обрывать весь run
            catalog.access_status = CatalogAccessStatus.ERROR
            catalog.access_error = str(exc)
            run.catalogs_failed += 1
            run.last_heartbeat_at = now
            db.commit()
            logger.warning(
                "catalog_sync_item_failed", catalog_id=catalog.catalog_id, error=str(exc)
            )
            continue

        catalog.access_status = CatalogAccessStatus.ACCESSIBLE
        catalog.access_error = None
        catalog.last_synced_at = now
        changed = _sync_catalog_content(db, catalog, detail, run, now)
        if changed:
            run.catalogs_synced += 1
        else:
            run.catalogs_unchanged += 1
        run.last_heartbeat_at = now
        db.commit()

    run.status = SyncStatus.SUCCESS if run.catalogs_failed == 0 else SyncStatus.PARTIAL
    run.completeness = Completeness.COMPLETE if run.catalogs_failed == 0 else Completeness.PARTIAL
    run.finished_at = datetime.datetime.now(tz=datetime.UTC)
    db.add(
        AuditLog(
            actor="system",
            action="catalog_sync_completed" if run.status == SyncStatus.SUCCESS else "catalog_sync_partial",
            entity_type="catalog_sync_run",
            entity_id=run.id,
            details_json={
                "catalogs_discovered": run.catalogs_discovered,
                "catalogs_synced": run.catalogs_synced,
                "catalogs_unchanged": run.catalogs_unchanged,
                "catalogs_skipped_deleted": run.catalogs_skipped_deleted,
                "catalogs_failed": run.catalogs_failed,
                "items_upserted": run.items_upserted,
                "items_removed": run.items_removed,
            },
            created_at=run.finished_at,
        )
    )
    db.commit()
    db.refresh(run)
    return run
