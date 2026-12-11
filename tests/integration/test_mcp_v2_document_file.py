"""fetch_document_file — выдача оригинала вложения временной ссылкой.

Главный инвариант: правило видимости ровно то же, что у чтения текста
(fetch_document / get_document_fragments). Невидимый документ не отдаёт
ссылку и не раскрывает факт своего существования — возвращается None, а
не отдельная ошибка доступа.

Второй инвариант: если документ виден, но файла нет, причина называется
прямо (FILE_NOT_READY / FILE_NOT_STORED / FILE_CONTENT_MISSING), а не
маскируется пустым ответом. Пустой ответ в этом месте читался бы как
«файла не существует», что неправда.
"""

import datetime
import hashlib
import uuid

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.enums import (
    DocumentExtractionStatus,
    DocumentPipelineStatus,
    DocumentSourceType,
    Sensitivity,
)
from app.db.models.document import Document
from app.integrations.mcp_v2 import tools
from app.services.artifacts import delivery
from app.services.documents import storage


def _make_document(
    db: Session,
    *,
    access_policy: str | None = "business",
    download_status: DocumentPipelineStatus = DocumentPipelineStatus.READY,
    storage_key: str | None = None,
    filename: str = "акт выполненных работ.pdf",
) -> Document:
    document = Document(
        pyrus_file_id=str(uuid.uuid4().int % 900_000_000 + 1_000_000_000),
        filename=filename,
        source_type=DocumentSourceType.TASK_FIELD,
        sensitivity=Sensitivity.INTERNAL,
        access_policy=access_policy,
        download_status=download_status,
        extraction_status=DocumentExtractionStatus.DONE,
        mime_type_declared="application/pdf",
        storage_key=storage_key,
    )
    db.add(document)
    db.flush()
    return document


def test_document_without_access_policy_returns_none(db_session: Session) -> None:
    document = _make_document(db_session, access_policy=None)
    assert tools.fetch_document_file_tool(db_session, document.id) is None


def test_secret_excluded_document_returns_none(db_session: Session) -> None:
    document = _make_document(db_session, access_policy="secret_excluded")
    assert tools.fetch_document_file_tool(db_session, document.id) is None


def test_quarantined_document_returns_none(db_session: Session) -> None:
    """Карантин блокирует выдачу файла даже при access_policy=business —
    то же правило, что у чтения текста."""
    document = _make_document(
        db_session, download_status=DocumentPipelineStatus.QUARANTINED
    )
    assert tools.fetch_document_file_tool(db_session, document.id) is None


def test_unknown_document_returns_none(db_session: Session) -> None:
    assert tools.fetch_document_file_tool(db_session, 2_000_000_000) is None


def test_visible_document_without_stored_file_names_the_reason(db_session: Session) -> None:
    document = _make_document(db_session, storage_key=None)
    result = tools.fetch_document_file_tool(db_session, document.id)
    assert result is not None
    assert result["error"] == "FILE_NOT_STORED"
    assert result["delivery_mode"] == "unavailable"
    assert "secure_download_url" not in result


def test_not_downloaded_yet_names_the_reason(db_session: Session) -> None:
    document = _make_document(
        db_session,
        download_status=DocumentPipelineStatus.DISCOVERED,
        storage_key="aa/bb/ещё-не-скачан",
    )
    result = tools.fetch_document_file_tool(db_session, document.id)
    assert result is not None
    assert result["error"] == "FILE_NOT_READY"
    assert "secure_download_url" not in result


def test_record_without_content_on_disk_names_the_reason(db_session: Session) -> None:
    document = _make_document(db_session, storage_key="aa/bb/такого-файла-нет")
    result = tools.fetch_document_file_tool(db_session, document.id)
    assert result is not None
    assert result["error"] == "FILE_CONTENT_MISSING"
    assert "secure_download_url" not in result


def test_ready_file_without_public_artifact_url_names_delivery_blocker(
    db_session: Session,
) -> None:
    """Готовый бинарник не должен выдавать заведомо битую localhost-ссылку."""
    settings = get_settings()
    payload = b"ready but no public gateway"
    key = storage.write_to_quarantine(
        hashlib.sha256(payload).hexdigest(), payload, settings
    )
    storage.promote_to_clean(key, settings)
    document = _make_document(db_session, storage_key=key)

    try:
        result = tools.fetch_document_file_tool(
            db_session, document.id, settings=settings
        )
        assert result is not None
        assert result["delivery_mode"] == "unavailable"
        assert result["error"] == "ARTIFACT_PUBLIC_URL_NOT_CONFIGURED"
        assert "secure_download_url" not in result
    finally:
        (storage.clean_dir(settings) / key).unlink(missing_ok=True)


def test_real_file_is_delivered_by_one_time_link(db_session: Session) -> None:
    """Сквозной путь: зашифрованный файл в хранилище -> расшифровка ->
    одноразовая подписанная ссылка. Размер сверяется с исходным, чтобы
    ловить порчу при шифровании/расшифровке, а не только факт выдачи."""
    settings = get_settings().model_copy(
        update={"public_artifact_base_url": "https://artifacts.example.test"}
    )
    payload = b"%PDF-1.4 sample payload for fetch_document_file\n" * 32
    key = storage.write_to_quarantine(
        hashlib.sha256(payload).hexdigest(), payload, settings
    )
    storage.promote_to_clean(key, settings)
    document = _make_document(db_session, storage_key=key)

    artifact_id: str | None = None
    try:
        result = tools.fetch_document_file_tool(
            db_session, document.id, settings=settings
        )
        assert result is not None, "видимый документ с файлом обязан вернуть ссылку"
        assert "error" not in result, result.get("detail")
        assert result["delivery_mode"] == "signed_url"
        assert result["size_bytes"] == len(payload)
        assert result["one_time"] is True
        assert str(result["secure_download_url"]).startswith("http")
        assert result["filename"] == "акт выполненных работ.pdf"
        # expires_at обязан быть разбираемой датой, а не произвольной строкой
        datetime.datetime.fromisoformat(str(result["expires_at"]))
        artifact_id = str(result["artifact_id"])
    finally:
        if artifact_id:
            delivery.revoke(db_session, artifact_id, actor="pytest")
        (storage.clean_dir(settings) / key).unlink(missing_ok=True)


def test_metadata_tool_still_refuses_to_expose_binary(db_session: Session) -> None:
    """Страховка от регрессии: появление fetch_document_file не должно
    превратить fetch_document в выдачу файла."""
    document = _make_document(db_session, storage_key="aa/bb/cc")
    meta = tools.fetch_document_tool(db_session, document.id)
    assert meta is not None
    dumped = meta.model_dump()
    assert "storage_key" not in dumped
    assert "secure_download_url" not in dumped
    assert "content" not in dumped


def test_task_link_points_at_pyrus_task_not_internal_id(db_session: Session) -> None:
    """Регрессия: ссылка вела на ЧУЖУЮ задачу.

    Document.task_id — внутренний ключ Hub. Он подставлялся и в
    source_task_id, и в шаблон ссылки, из-за чего документ задачи
    7000000001 отдавал https://pyrus.com/t#id39222 — существующую, но
    другую задачу. Рабочая ссылка не туда хуже битой: её открывают и
    верят увиденному.
    """
    from app.db.models.task import PyrusTask

    now = datetime.datetime.now(datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=uuid.uuid4().int % 800_000_000 + 100_000_000,
        form_id=999123,
        create_date=now,
        normalized_payload={},
        first_seen_at=now,
        last_seen_at=now,
    )
    db_session.add(task)
    db_session.flush()

    document = _make_document(db_session, storage_key=None)
    document.task_id = task.id
    db_session.flush()

    meta = tools.fetch_document_tool(db_session, document.id)
    assert meta is not None
    assert meta.source_task_id == task.pyrus_task_id, "отдан внутренний id вместо номера Pyrus"
    assert meta.source_task_id != task.id
    if meta.internal_url:
        assert str(task.pyrus_task_id) in meta.internal_url
        assert f"id{task.id}" not in meta.internal_url

    filed = tools.fetch_document_file_tool(db_session, document.id)
    assert filed is not None
    assert filed["source_task_id"] == task.pyrus_task_id
