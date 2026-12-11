"""Обнаружение версий вложений и цепочек root_id.

Форма payload взята с живой задачи 7000000001: файл «Заявка кассы.docx»
заменили, и Pyrus оставил в текущем значении поля только версию 2
(7000000001, root_id=7000000001), а версию 1 (7000000001) показывает лишь
в comments[].field_updates[] того комментария, которым замена сделана.

Прежний дискавери туда не заглядывал: для Hub первой версии не
существовало вовсе, хотя она лежала в том же самом сохранённом payload.
"""

import datetime
import uuid

from sqlalchemy.orm import Session

from app.db.models.document import Document
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask
from app.services.documents.discovery_sync import sync_documents_for_task
from app.services.documents.inventory import discover_files_in_task_payload

# Synthetic IDs intentionally remain distinct: Pyrus uses a new file_id for a
# replacement, while root_id links the replacement back to the first file.
V1 = 7000000001
V2 = 7000000002
ATTACHMENT = 7000000003


def _payload(v1: int = V1, v2: int = V2, att: int = ATTACHMENT) -> dict:
    """Payload той же формы, что отдаёт Pyrus у задачи с заменённым файлом."""
    return {
        "id": 7000000001,
        "form_id": 700004,
        "fields": [
            {
                "id": 4,
                "name": "Исходный Бланк заказа",
                "type": "file",
                "value": [
                    {
                        "id": v2,
                        "root_id": v1,
                        "name": "Заявка кассы.docx",
                        "size": 13749,
                        "md5": "F1C22C48D6FA796C156CE3985B580DC7",
                        "version": 2,
                    }
                ],
            }
        ],
        "attachments": [
            {
                "id": att,
                "name": "2_7000000001.pdf",
                "size": 377707,
                "md5": "99BC8D777049BF7A2D8A943BC5543CA3",
                "version": 1,
            }
        ],
        "comments": [
            {
                "id": 7000000001,
                "field_updates": [
                    {
                        "id": 4,
                        "name": "Исходный Бланк заказа",
                        "type": "file",
                        "value": [
                            {
                                "id": v1,
                                "name": "Заявка кассы.docx",
                                "size": 13705,
                                "md5": "FDD8A04354E38A75198240A8CDD09DD9",
                                "version": 1,
                            }
                        ],
                    }
                ],
            },
            {
                "id": 7000000001,
                "attachments": [
                    {
                        "id": att,
                        "name": "2_7000000001.pdf",
                        "size": 377707,
                        "md5": "99BC8D777049BF7A2D8A943BC5543CA3",
                        "version": 1,
                    }
                ],
            },
        ],
    }


def test_previous_version_is_found_in_field_updates() -> None:
    found = {f.pyrus_file_id: f for f in discover_files_in_task_payload(_payload())}
    assert V1 in found, "первая версия файла потеряна — именно этот пробел и чинился"
    assert V2 in found
    assert found[V1].pyrus_version == 1
    assert found[V1].size_bytes == 13705
    assert found[V1].md5 == "FDD8A04354E38A75198240A8CDD09DD9"


def test_version_chain_is_linked_by_root_id() -> None:
    found = {f.pyrus_file_id: f for f in discover_files_in_task_payload(_payload())}
    assert found[V2].root_id == V1, "цепочка версий не связана"
    assert found[V1].root_id is None, "у первой версии root_id быть не должно"
    assert found[V2].pyrus_version == 2


def test_same_file_is_not_duplicated_and_richer_record_wins() -> None:
    """Один file_id — одна запись, но с сохранённым root_id.

    Одна и та же версия встречается и в значении поля, и в field_updates.
    Если бы побеждала первая встреченная, связь терялась бы из-за порядка
    обхода.
    """
    payload = _payload()
    payload["comments"].append(
        {
            "id": 7000000001,
            "field_updates": [
                {
                    "id": 4,
                    "name": "Исходный Бланк заказа",
                    "type": "file",
                    "value": [
                        {"id": V2, "name": "Заявка кассы.docx",
                         "size": 13749, "version": 2}
                    ],
                }
            ],
        }
    )
    files = discover_files_in_task_payload(payload)
    ids = [f.pyrus_file_id for f in files]
    assert ids.count(V2) == 1, "версия задвоилась"
    v2 = next(f for f in files if f.pyrus_file_id == V2)
    assert v2.root_id == V1, "root_id потерян при дедупликации"


def test_task_level_attachments_are_collected() -> None:
    files = discover_files_in_task_payload(_payload())
    assert any(f.pyrus_file_id == ATTACHMENT for f in files)


def test_field_update_location_is_marked() -> None:
    """Историческая версия должна быть отличима от текущей."""
    found = {f.pyrus_file_id: f for f in discover_files_in_task_payload(_payload())}
    assert found[V1].location == "field_update"
    assert found[V2].location == "field"
    assert found[V1].comment_id == 7000000001


def _make_task(db: Session, payload: dict) -> tuple[PyrusTask, PyrusSource]:
    now = datetime.datetime.now(datetime.UTC)
    source = db.execute(
        PyrusSource.__table__.select().where(
            PyrusSource.__table__.c.source_type == "FORM"
        ).limit(1)
    ).mappings().first()
    src = db.get(PyrusSource, source["id"])
    task = PyrusTask(
        pyrus_task_id=uuid.uuid4().int % 800_000_000 + 100_000_000,
        form_id=int(src.pyrus_source_id) if str(src.pyrus_source_id).isdigit() else 1,
        create_date=now,
        normalized_payload=payload,
        first_seen_at=now,
        last_seen_at=now,
    )
    db.add(task)
    db.flush()
    return task, src


def test_new_version_never_deletes_the_previous_row(db_session: Session) -> None:
    """Append-only: появление версии 2 не трогает строку версии 1."""
    base = uuid.uuid4().int % 700_000_000 + 200_000_000
    v1, v2, att = base, base + 1, base + 2
    payload = _payload(v1=v1, v2=v2, att=att)
    payload["id"] = uuid.uuid4().int % 800_000_000 + 100_000_000
    task, src = _make_task(db_session, payload)

    created = sync_documents_for_task(db_session, task, src)
    db_session.flush()
    assert created >= 2

    rows = db_session.execute(
        Document.__table__.select().where(Document.__table__.c.task_id == task.id)
    ).mappings().all()
    by_file = {int(r["pyrus_file_id"]): r for r in rows}
    assert v1 in by_file and v2 in by_file, "обе версии обязаны существовать"
    assert by_file[v2]["root_file_id"] == v1
    assert by_file[v2]["pyrus_version"] == 2
    assert by_file[v1]["pyrus_version"] == 1
    assert by_file[v1]["size_bytes"] == 13705
    assert by_file[v2]["size_bytes"] == 13749

    # Повторный проход идемпотентен и ничего не удаляет.
    again = sync_documents_for_task(db_session, task, src)
    db_session.flush()
    assert again == 0, "повторное обнаружение создало дубли"
    rows2 = db_session.execute(
        Document.__table__.select().where(Document.__table__.c.task_id == task.id)
    ).mappings().all()
    assert len(rows2) == len(rows), "строки версий изменились при повторном проходе"
