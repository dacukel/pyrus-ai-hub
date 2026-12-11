"""Preview источника Pyrus: до 5 задач, без сохранения, без OpenAI, без записи в Pyrus."""

import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.clients.pyrus import PyrusClient
from app.core.config import Settings
from app.core.exceptions import AppError
from app.db.enums import SourceType
from app.db.models.audit import AuditLog
from app.db.models.source import PyrusSource

PREVIEW_LIMIT = 5


class SourceNotFoundError(AppError):
    """Источник Pyrus с указанным id не найден в pyrus_sources."""


async def preview_source(
    db: Session, source_id: int, actor: str, settings: Settings | None = None
) -> dict[str, Any]:
    source = db.get(PyrusSource, source_id)
    if source is None:
        raise SourceNotFoundError(f"Источник id={source_id} не найден")

    async with PyrusClient(settings) as client:
        if source.source_type == SourceType.FORM:
            response = await client.get_form_register(
                int(source.pyrus_source_id), item_count=PREVIEW_LIMIT
            )
        elif source.source_type == SourceType.LIST:
            response = await client.get_list_tasks(
                int(source.pyrus_source_id), item_count=PREVIEW_LIMIT
            )
        else:
            raise AppError(
                f"Preview для source_type={source.source_type.value} не поддерживается"
            )

    tasks = response.get("tasks", [])[:PREVIEW_LIMIT]
    preview_tasks = [
        {
            "id": task.get("id"),
            "create_date": task.get("create_date"),
            "last_modified_date": task.get("last_modified_date"),
            "field_count": len(task.get("fields", [])),
        }
        for task in tasks
    ]

    db.add(
        AuditLog(
            actor=actor,
            action="pyrus_preview",
            entity_type="pyrus_source",
            entity_id=str(source_id),
            details_json={"task_count": len(preview_tasks)},
            created_at=datetime.datetime.now(tz=datetime.UTC),
        )
    )
    db.commit()

    return {
        "source_id": source_id,
        "task_count": len(preview_tasks),
        "tasks": preview_tasks,
    }
