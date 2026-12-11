"""Этап G3, раздел G3B-15: страница /sources рендерится без ошибок с новыми
колонками (governance, safe storage, field mapping) — regression на реальный
HTTP-запрос, не только на сборку контекста вручную."""

import datetime
import uuid

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db.enums import Sensitivity, SourceGovernanceStatus, SourceType
from app.db.models.field_mapping import FieldMapping
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask, PyrusTaskSource


def test_sources_page_renders_with_governance_and_safe_storage_columns(
    authed_client: TestClient, db_session: Session
) -> None:
    form_id = uuid.uuid4().int % 1_000_000
    source = PyrusSource(
        source_type=SourceType.FORM, pyrus_source_id=str(form_id), name="Web UI test source",
        enabled=True, sensitivity=Sensitivity.CONFIDENTIAL,
        governance_status=SourceGovernanceStatus.APPROVED_ACTIVE,
    )
    db_session.add(source)
    db_session.commit()
    db_session.refresh(source)

    now = datetime.datetime.now(tz=datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=uuid.uuid4().int % 900_000_000 + 1_000_000_000, form_id=form_id,
        normalized_payload={"_storage_mode": "redacted_safe_storage"},
        encrypted_raw_payload=b"\x01" + b"0" * 40,
        content_hash="h", first_seen_at=now, last_seen_at=now,
    )
    db_session.add(task)
    db_session.flush()
    db_session.add(PyrusTaskSource(task_id=task.id, source_id=source.id))
    db_session.add(
        FieldMapping(
            source_id=source.id, pyrus_field_id=1, pyrus_field_name="ИНН",
            pyrus_field_type="text", canonical_field="counterparty_inn", transformation="direct",
        )
    )
    db_session.commit()

    response = authed_client.get("/sources")

    assert response.status_code == 200
    assert "Web UI test source" in response.text
    assert "approved_active" in response.text
    assert "encrypted: 1" in response.text
