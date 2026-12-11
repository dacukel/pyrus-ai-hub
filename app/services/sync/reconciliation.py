"""Сверка: сравнивает полный обход register с тем, что реально сохранено в БД.

Не удаляет данные автоматически — только помечает/докладывает расхождения
(см. SYNC_DESIGN.md, инструкция Этапа C п.43).
"""

import datetime
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clients.pyrus import PyrusClient
from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.db.enums import SourceType
from app.db.models.audit import AuditLog
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask, PyrusTaskSource
from app.services.sync.forms import UnresolvableSourceError
from app.services.sync.pagination import PaginationNoProgressError, process_page

logger = get_logger(__name__)


@dataclass
class ReconciliationReport:
    source_id: int
    pyrus_unique_ids: int = 0
    db_unique_ids: int = 0
    missing_locally: list[int] = field(default_factory=list)
    unexpected_locally: list[int] = field(default_factory=list)
    pagination_complete: bool = False

    @property
    def is_consistent(self) -> bool:
        return (
            self.pagination_complete
            and not self.missing_locally
            and not self.unexpected_locally
        )


async def reconcile(
    db: Session,
    source_id: int,
    *,
    include_archived: bool = True,
    page_size: int = 1000,
    settings: Settings | None = None,
    actor: str = "system",
) -> ReconciliationReport:
    settings = settings or get_settings()
    source = db.get(PyrusSource, source_id)
    if source is None or source.source_type != SourceType.FORM:
        raise UnresolvableSourceError(
            f"Источник id={source_id} не найден или не является формой"
        )

    pyrus_ids: set[int] = set()
    cursor: int | None = None
    pagination_complete = False

    async with PyrusClient(settings) as client:
        while True:
            response = await client.get_form_register(
                int(source.pyrus_source_id),
                item_count=page_size,
                include_archived=include_archived,
                id_gt=cursor,
                sort="id",
            )
            raw_tasks = response.get("tasks", [])
            try:
                outcome = process_page(raw_tasks, cursor_last_id=cursor, item_count=page_size)
            except PaginationNoProgressError:
                logger.warning("reconciliation_pagination_no_progress", source_id=source_id)
                break

            for entry in outcome.new_tasks:
                pyrus_ids.add(int(entry["id"]))
            cursor = outcome.next_cursor

            if outcome.is_last_page and not outcome.new_tasks:
                pagination_complete = True
                break
            if outcome.is_last_page and outcome.new_tasks and len(raw_tasks) < page_size:
                pagination_complete = True
                break

    db_rows = db.execute(
        select(PyrusTask.pyrus_task_id)
        .join(PyrusTaskSource, PyrusTaskSource.task_id == PyrusTask.id)
        .where(PyrusTaskSource.source_id == source_id)
    ).scalars().all()
    db_ids = set(db_rows)

    report = ReconciliationReport(
        source_id=source_id,
        pyrus_unique_ids=len(pyrus_ids),
        db_unique_ids=len(db_ids),
        missing_locally=sorted(pyrus_ids - db_ids),
        unexpected_locally=sorted(db_ids - pyrus_ids),
        pagination_complete=pagination_complete,
    )

    db.add(
        AuditLog(
            actor=actor,
            action="reconciliation_completed",
            entity_type="pyrus_source",
            entity_id=str(source_id),
            details_json={
                "pyrus_unique_ids": report.pyrus_unique_ids,
                "db_unique_ids": report.db_unique_ids,
                "missing_locally_count": len(report.missing_locally),
                "unexpected_locally_count": len(report.unexpected_locally),
                "pagination_complete": report.pagination_complete,
            },
            created_at=datetime.datetime.now(tz=datetime.UTC),
        )
    )
    db.commit()

    return report
