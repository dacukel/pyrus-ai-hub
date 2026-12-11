"""Этап G3, раздел G3B-9: preview/dry-run для GET /inbox текущей технической
учётной записи Pyrus.

Назначение — оперативный список входящих технической учётной записи, НЕ
полная история организации (в отличие от form-источников). Полная
постоянная синхронизация НЕ включается этим модулем — только preview/
dry-run, как явно предписано (раздел G3B-9: "После тестов можно включить
периодическую локальную синхронизацию, но не ChatGPT visibility").
"""

import dataclasses
import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clients.pyrus import PyrusClient
from app.db.models.audit import AuditLog
from app.db.models.task import PyrusTask

_PREVIEW_LIMIT = 5


@dataclasses.dataclass
class InboxPreviewItem:
    pyrus_task_id: int
    last_modified_date: str | None
    already_synced_via_form: bool


@dataclasses.dataclass
class InboxPreviewResult:
    total_returned: int
    items: list[InboxPreviewItem]


async def preview_inbox(db: Session, client: PyrusClient) -> InboxPreviewResult:
    """Read-only: GET /inbox, максимум _PREVIEW_LIMIT задач. Не скачивает
    вложения, не вызывает OpenAI, не сохраняет ничего в БД. Проверяет
    dedup (pyrus_task_id) против уже синхронизированных form-задач —
    раздел G3B-9: "дедуплицировать по pyrus_task_id", "не смешивать inbox
    membership с form membership"."""
    response = await client._request("GET", "/inbox")  # noqa: SLF001 - нет отдельного публичного метода, /inbox не задокументирован как отдельный ресурс клиента
    tasks = (response.get("tasks") or [])[:_PREVIEW_LIMIT]

    items: list[InboxPreviewItem] = []
    for task in tasks:
        pyrus_task_id = task.get("id")
        if pyrus_task_id is None:
            continue
        existing = db.execute(
            select(PyrusTask.id).where(PyrusTask.pyrus_task_id == pyrus_task_id)
        ).scalar_one_or_none()
        items.append(
            InboxPreviewItem(
                pyrus_task_id=int(pyrus_task_id),
                last_modified_date=task.get("last_modified_date"),
                already_synced_via_form=existing is not None,
            )
        )

    db.add(
        AuditLog(
            actor="cli",
            action="inbox_previewed",
            entity_type="inbox",
            entity_id=None,
            # Только счётчики — не PII (раздел G3B-16: не логировать payload/PII).
            details_json={"total_returned": len(tasks)},
            created_at=datetime.datetime.now(tz=datetime.UTC),
        )
    )
    db.commit()
    return InboxPreviewResult(total_returned=len(tasks), items=items)
