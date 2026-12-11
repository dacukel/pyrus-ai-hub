"""Обнаружение форм и списков Pyrus. Только чтение — не изменяет Pyrus.

discover() сохраняет найденные формы/списки в pyrus_sources с enabled=False:
ни один источник не становится активным автоматически.
"""

import datetime
import hashlib
import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clients.pyrus import PyrusClient
from app.core.config import Settings
from app.core.logging import get_logger
from app.db.enums import SourceType
from app.db.models.audit import AuditLog
from app.db.models.source import PyrusSource

logger = get_logger(__name__)


async def test_connection(settings: Settings | None = None) -> dict[str, Any]:
    """Авторизация + минимальный read-only запрос. Не возвращает credentials/token."""
    async with PyrusClient(settings) as client:
        await client.authenticate()
        await client.get_forms()
    return {"status": "ok", "authenticated": True}


def _structure_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _upsert_source(
    db: Session,
    *,
    source_type: SourceType,
    pyrus_source_id: str,
    name: str,
    payload: dict[str, Any],
    now: datetime.datetime,
) -> bool:
    """Возвращает True, если источник новый."""
    existing = db.execute(
        select(PyrusSource).where(
            PyrusSource.source_type == source_type,
            PyrusSource.pyrus_source_id == pyrus_source_id,
        )
    ).scalar_one_or_none()
    structure_hash = _structure_hash(payload)

    if existing is None:
        db.add(
            PyrusSource(
                source_type=source_type,
                pyrus_source_id=pyrus_source_id,
                name=name,
                enabled=False,
                structure_hash=structure_hash,
                last_discovered_at=now,
                # Повторное открытие GATE B: смена Pyrus API identity подняла
                # видимость со 106 форм до 141, и вновь обнаруженные формы
                # создавались со всеми четырьмя флагами в False — то есть
                # без raw sync и без доступа владельца, молча оставаясь
                # пустыми источниками.
                #
                # Действующее решение владельца: сырьё синхронизируется и
                # доступно владельцу для ВСЕХ источников; в KPI по умолчанию
                # попадают только канонические, и это решается отдельно по
                # фактической активности (app/services/source_activity.py),
                # а не в момент обнаружения. Проставляется ТОЛЬКО при
                # создании — осознанные решения владельца по уже
                # существующим источникам ветка обновления не трогает.
                raw_sync_enabled=True,
                owner_access_enabled=True,
                ai_analysis_enabled=True,
                default_metrics_included=False,
            )
        )
        return True

    if existing.structure_hash != structure_hash:
        logger.info(
            "pyrus_source_structure_changed",
            source_type=source_type.value,
            pyrus_source_id=pyrus_source_id,
        )
    existing.name = name
    existing.structure_hash = structure_hash
    existing.last_discovered_at = now
    return False


async def discover(
    db: Session, actor: str, settings: Settings | None = None
) -> dict[str, Any]:
    async with PyrusClient(settings) as client:
        forms_response = await client.get_forms()
        lists_response = await client.get_lists()

    forms = forms_response.get("forms", [])
    lists = lists_response.get("lists", [])
    now = datetime.datetime.now(tz=datetime.UTC)

    new_forms = 0
    for form in forms:
        pyrus_source_id = str(form["id"])
        is_new = _upsert_source(
            db,
            source_type=SourceType.FORM,
            pyrus_source_id=pyrus_source_id,
            name=str(form.get("name", f"Форма {pyrus_source_id}")),
            payload=form,
            now=now,
        )
        new_forms += int(is_new)

    new_lists = 0
    for pyrus_list in lists:
        pyrus_source_id = str(pyrus_list["id"])
        is_new = _upsert_source(
            db,
            source_type=SourceType.LIST,
            pyrus_source_id=pyrus_source_id,
            name=str(pyrus_list.get("name", f"Список {pyrus_source_id}")),
            payload=pyrus_list,
            now=now,
        )
        new_lists += int(is_new)

    db.add(
        AuditLog(
            actor=actor,
            action="pyrus_discover",
            entity_type="pyrus_source",
            entity_id=None,
            details_json={
                "forms_seen": len(forms),
                "forms_new": new_forms,
                "lists_seen": len(lists),
                "lists_new": new_lists,
            },
            created_at=now,
        )
    )
    db.commit()

    return {
        "forms_discovered": len(forms),
        "forms_new": new_forms,
        "lists_discovered": len(lists),
        "lists_new": new_lists,
    }
