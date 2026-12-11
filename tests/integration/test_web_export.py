import csv
import datetime
import io

import openpyxl
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.audit import AuditLog
from app.db.models.search_document import TaskSearchDocument
from app.db.models.task import PyrusTask


def _seed_task(db: Session, pyrus_task_id: int, title: str) -> None:
    now = datetime.datetime.now(tz=datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=pyrus_task_id,
        form_id=999998,
        normalized_payload={},
        first_seen_at=now,
        last_seen_at=now,
        last_modified_date=now,
        is_archived=False,
    )
    db.add(task)
    db.flush()
    doc = TaskSearchDocument(
        task_id=task.id,
        pyrus_task_id=pyrus_task_id,
        form_id=999998,
        is_archived=False,
        create_date=now,
        last_modified_date=now,
        current_step=1,
        title=title,
        text_content=title,
        has_analysis=False,
        analysis_is_stale=False,
        risk_flags=[],
        indexed_at=now,
    )
    db.add(doc)
    db.commit()


def test_export_csv_contains_expected_columns(authed_client: TestClient, db_session: Session) -> None:
    _seed_task(db_session, 810001, "обычная задача экспорта")
    response = authed_client.get("/export?format=csv&form_id=999998")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    text = response.content.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    assert reader.fieldnames is not None
    assert "task_id" in reader.fieldnames
    rows = list(reader)
    assert any(r["task_id"] == "810001" for r in rows)


def test_export_xlsx_is_valid_workbook(authed_client: TestClient, db_session: Session) -> None:
    _seed_task(db_session, 810002, "xlsx задача")
    response = authed_client.get("/export?format=xlsx&form_id=999998")
    assert response.status_code == 200
    workbook = openpyxl.load_workbook(io.BytesIO(response.content))
    assert workbook.active is not None


def test_export_json_is_valid(authed_client: TestClient, db_session: Session) -> None:
    import json

    _seed_task(db_session, 810003, "json задача")
    response = authed_client.get("/export?format=json&form_id=999998")
    assert response.status_code == 200
    data = json.loads(response.content)
    assert any(row["task_id"] == 810003 for row in data)


def test_export_neutralizes_formula_injection_in_title(
    authed_client: TestClient, db_session: Session
) -> None:
    _seed_task(db_session, 810004, "=cmd|'/C calc'!A0")
    response = authed_client.get("/export?format=csv&form_id=999998")
    text = response.content.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    row = next(r for r in reader if r["task_id"] == "810004")
    assert row["summary"].startswith("'=")


def test_export_writes_audit_log_entry(authed_client: TestClient, db_session: Session) -> None:
    _seed_task(db_session, 810005, "аудит экспорта")
    authed_client.get("/export?format=csv&form_id=999998")
    entry = db_session.execute(
        select(AuditLog).where(AuditLog.action == "export").order_by(AuditLog.id.desc())
    ).scalars().first()
    assert entry is not None
    assert entry.details_json["format"] == "csv"


def test_export_requires_authentication(client: TestClient) -> None:
    response = client.get("/export?format=csv", follow_redirects=False)
    assert response.status_code == 303
