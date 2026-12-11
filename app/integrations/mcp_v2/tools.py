"""Этап G4H: реализация черновых MCP v2 инструментов. Чистые функции с
Session — тестируемы без поднятия MCP-сервера (сервер вообще не запускается
в Этапе G4, см. app/integrations/mcp_v2/__init__.py).

GATE D, раздел 4 (обновлено): раньше документ считался готовым к показу
ТОЛЬКО если access_policy назначен вручную через несуществующий Web UI
(раздел 25 Этапа G4H) — access_policy был NULL у всех документов, 0
видимых документов ни в одном инструменте, включая owner_full. Теперь
access_policy назначается автоматически, детерминированно, при
дискавери/backfill (app/services/documents/access_classification.py) —
business (видим) или secret_excluded (НЕ видим никому, даже owner_full).
Видимость требует ОБА условия: access_policy == business И документ не
помечен как заражённый/quarantined (раньше scan_status/download_status
не проверялись здесь вообще — реальный, отдельный от access_policy пробел,
найден при живой проверке видимости)."""

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.enums import DocumentPipelineStatus
from app.db.models.document import (
    Document,
    DocumentCell,
    DocumentExtraction,
    DocumentFragment,
    DocumentTable,
    DocumentTableRow,
    DocumentVersion,
    KnowledgeArticle,
    KnowledgeSection,
)
from app.db.models.task import PyrusTask
from app.services.artifacts import delivery
from app.services.auth.query_scope import ALL_ALLOWED, ScopeResult, get_allowed_source_ids
from app.services.documents import kb_search, storage
from app.services.documents.access_classification import ACCESS_POLICY_BUSINESS
from app.services.documents.search_index import search_documents as _search_documents_sql

from .schemas import (
    DocumentFragmentItem,
    DocumentSearchResultItem,
    DocumentTableCellItem,
    FetchDocumentOutput,
    FetchKnowledgeArticleOutput,
    GetDocumentFragmentsOutput,
    GetDocumentTableOutput,
    KnowledgeArticleSearchItem,
    SearchDocumentsOutput,
    SearchKnowledgeBaseOutput,
)

_SNIPPET_MAX_CHARS = 300
_QUARANTINE_STATUSES = frozenset(
    {DocumentPipelineStatus.QUARANTINED, DocumentPipelineStatus.INFECTED, DocumentPipelineStatus.BLOCKED}
)


def _resolve_scope(db: Session, role: str | None, external_identity_id: int | None) -> ScopeResult:
    """Раздел 2 Этапа G6.4: role=None — обратная совместимость. role задан
    — allowed_source_ids-scope применяется к document.source_id ДО
    возврата документа/фрагментов/таблицы (запрещённый документ = как
    несуществующий, не отдельная 403-ошибка — не раскрывает факт его
    существования)."""
    if role is None:
        return ALL_ALLOWED
    return get_allowed_source_ids(db, role, external_identity_id=external_identity_id)


def _task_ref(db: Session, document: Document, settings: Settings) -> tuple[int | None, str | None]:
    """(номер задачи в Pyrus, ссылка на неё).

    Document.task_id — внутренний id Hub, а не номер задачи Pyrus. Раньше
    он подставлялся в ссылку напрямую и та вела на другую задачу.
    """
    if document.task_id is None:
        return None, None
    pyrus_id = db.execute(
        select(PyrusTask.pyrus_task_id).where(PyrusTask.id == document.task_id)
    ).scalar_one_or_none()
    if pyrus_id is None:
        return None, None
    return int(pyrus_id), settings.pyrus_task_url(int(pyrus_id))


def _document_visible(document: Document, scope: ScopeResult) -> bool:
    """Раздел 4: видимость требует access_policy=business (не просто
    "назначен") И отсутствие карантина/заражения — оба условия проверяются
    здесь один раз, а не в каждом из 4 tool-функций по отдельности (раньше
    именно так и было, quarantine вообще не проверялся)."""
    if document.access_policy != ACCESS_POLICY_BUSINESS:
        return False
    if document.download_status in _QUARANTINE_STATUSES:
        return False
    if scope == ALL_ALLOWED:
        return True
    if not scope:
        return False
    return document.source_id in scope


def search_documents_tool(
    db: Session, query: str, *, limit: int = 20, settings: Settings | None = None,
    role: str | None = None, external_identity_id: int | None = None,
) -> SearchDocumentsOutput:
    settings = settings or get_settings()
    scope = _resolve_scope(db, role, external_identity_id)
    raw_results = _search_documents_sql(db, query_text=query, limit=limit * 3)  # запас на post-filter по access_policy/scope

    items: list[DocumentSearchResultItem] = []
    seen_document_ids: set[int] = set()
    for row in raw_results:
        if row.document_id in seen_document_ids:
            continue
        document = db.get(Document, row.document_id)
        if document is None or not _document_visible(document, scope):
            continue
        seen_document_ids.add(row.document_id)
        items.append(
            DocumentSearchResultItem(
                document_id=document.id,
                filename=document.filename,
                mime_type=document.mime_type_declared,
                sensitivity=document.sensitivity.value,
                page=row.page,
                sheet=row.sheet,
                snippet=row.snippet[:_SNIPPET_MAX_CHARS],
                source_task_id=_task_ref(db, document, settings)[0],
                internal_url=_task_ref(db, document, settings)[1],
            )
        )
        if len(items) >= limit:
            break

    return SearchDocumentsOutput(query=query, results=items, total_count=len(items))


def fetch_document_tool(
    db: Session, document_id: int, *, settings: Settings | None = None,
    role: str | None = None, external_identity_id: int | None = None,
) -> FetchDocumentOutput | None:
    settings = settings or get_settings()
    scope = _resolve_scope(db, role, external_identity_id)
    document = db.get(Document, document_id)
    if document is None or not _document_visible(document, scope):
        return None
    version = db.execute(
        select(DocumentVersion).where(DocumentVersion.document_id == document.id)
    ).scalar_one_or_none()

    page_count = None
    if version is not None:
        extraction = db.execute(
            select(DocumentExtraction).where(DocumentExtraction.document_version_id == version.id)
        ).scalar_one_or_none()
        page_count = extraction.page_count if extraction else None

    return FetchDocumentOutput(
        document_id=document.id,
        filename=document.filename,
        mime_type=document.mime_type_declared,
        sensitivity=document.sensitivity.value,
        access_policy=document.access_policy,
        download_status=document.download_status.value,
        extraction_status=document.extraction_status.value,
        page_count=page_count,
        source_task_id=_task_ref(db, document, settings)[0],
        internal_url=_task_ref(db, document, settings)[1],
    )


def get_document_fragments_tool(
    db: Session, document_id: int, *, limit: int = 50,
    role: str | None = None, external_identity_id: int | None = None,
) -> GetDocumentFragmentsOutput | None:
    scope = _resolve_scope(db, role, external_identity_id)
    document = db.get(Document, document_id)
    if document is None or not _document_visible(document, scope):
        return None
    version = db.execute(
        select(DocumentVersion).where(DocumentVersion.document_id == document.id)
    ).scalar_one_or_none()
    if version is None:
        return GetDocumentFragmentsOutput(document_id=document.id, fragments=[])

    fragments = db.execute(
        select(DocumentFragment)
        .where(DocumentFragment.document_version_id == version.id)
        .order_by(DocumentFragment.sequence)
        .limit(limit)
    ).scalars().all()
    return GetDocumentFragmentsOutput(
        document_id=document.id,
        fragments=[
            DocumentFragmentItem(
                fragment_id=f.id,
                fragment_type=f.fragment_type.value,
                page=f.page,
                sheet=f.sheet,
                row_start=f.row_start,
                row_end=f.row_end,
                column_start=f.column_start,
                column_end=f.column_end,
                text=(f.text or "")[:_SNIPPET_MAX_CHARS],
            )
            for f in fragments
        ],
    )


def get_document_table_tool(
    db: Session, document_id: int, table_index: int, *, limit_rows: int = 200,
    role: str | None = None, external_identity_id: int | None = None,
) -> GetDocumentTableOutput | None:
    scope = _resolve_scope(db, role, external_identity_id)
    document = db.get(Document, document_id)
    if document is None or not _document_visible(document, scope):
        return None
    version = db.execute(
        select(DocumentVersion).where(DocumentVersion.document_id == document.id)
    ).scalar_one_or_none()
    if version is None:
        return None
    table = db.execute(
        select(DocumentTable).where(
            DocumentTable.document_version_id == version.id, DocumentTable.table_index == table_index
        )
    ).scalar_one_or_none()
    if table is None:
        return None
    if table.hidden:
        # Раздел 20: "hidden sheets без разрешения" — черновик v2 без ролевой
        # модели ещё не умеет проверять "разрешение", поэтому скрытые листы
        # не отдаются вообще (безопасный default, не частичный доступ).
        return GetDocumentTableOutput(
            document_id=document.id, table_index=table_index, sheet_name=table.sheet_name,
            row_count=table.row_count, column_count=table.column_count, hidden=True, cells=[],
            note="Скрытый лист — недоступен без явной ролевой проверки (не реализована в черновике G4H)",
        )

    row_ids_and_index = db.execute(
        select(DocumentTableRow.id, DocumentTableRow.row_index)
        .where(DocumentTableRow.table_id == table.id)
        .order_by(DocumentTableRow.row_index)
        .limit(limit_rows)
    ).all()
    row_index_by_id: dict[int, int] = {}
    for row_id, row_index in row_ids_and_index:
        row_index_by_id[row_id] = row_index
    cells = db.execute(
        select(DocumentCell).where(DocumentCell.row_id.in_(row_index_by_id.keys()))
    ).scalars().all()

    return GetDocumentTableOutput(
        document_id=document.id,
        table_index=table_index,
        sheet_name=table.sheet_name,
        row_count=table.row_count,
        column_count=table.column_count,
        hidden=False,
        cells=[
            DocumentTableCellItem(
                row_index=row_index_by_id[c.row_id],
                column_index=c.column_index,
                cell_address=c.cell_address,
                displayed_value=c.displayed_value,
            )
            for c in cells
        ],
    )


def search_knowledge_base_tool(db: Session, query: str, *, limit: int = 10) -> SearchKnowledgeBaseOutput:
    """Раздел 14 продолжения G4: использует ОТДЕЛЬНЫЙ FTS-индекс БЗ
    (kb_search.py), только document_chat_visible=true (раздел 25)."""
    rows = kb_search.search_knowledge_base(db, query_text=query, only_visible=True, limit=limit)
    items: list[KnowledgeArticleSearchItem] = []
    for row in rows:
        article = db.get(KnowledgeArticle, row.article_id)
        section = db.get(KnowledgeSection, article.section_id) if article and article.section_id else None
        items.append(
            KnowledgeArticleSearchItem(
                article_id=row.article_id,
                pyrus_article_id=row.pyrus_article_id,
                title=row.title,
                section_title=section.title if section else None,
                snippet=row.snippet,
            )
        )
    return SearchKnowledgeBaseOutput(query=query, results=items)


def fetch_knowledge_article_tool(db: Session, article_id: int) -> FetchKnowledgeArticleOutput | None:
    article = db.get(KnowledgeArticle, article_id)
    if article is None or not article.document_chat_visible:
        return None
    section = db.get(KnowledgeSection, article.section_id) if article.section_id else None
    return FetchKnowledgeArticleOutput(
        article_id=article.id,
        pyrus_article_id=article.pyrus_article_id,
        title=article.title,
        body_markdown=article.body_markdown,
        section_title=section.title if section else None,
        pyrus_version=article.pyrus_version,
    )


# --- Выдача самого файла вложения -------------------------------------
#
# fetch_document_tool сознательно отдаёт только метаданные ("не бинарное
# содержимое файла" в его coverage_note) — и это остаётся так. Отдельный
# инструмент ниже нужен для случая, когда нужен сам оригинал: скан счёта,
# подписанный договор. Файл не уходит в ответ инструмента байтами — вместо
# этого переиспользуется тот же механизм временной одноразовой ссылки, что
# и у export_dataset (app/services/artifacts/delivery.py): ссылка живёт
# минуты, срабатывает один раз и привязана к ключу, который её запросил.
#
# Видимость проверяется тем же _document_visible, что и у чтения текста:
# если документ нельзя прочитать, его нельзя и скачать. Отдельного, более
# слабого правила для бинарника не вводится сознательно.

_DOWNLOADABLE_STATUSES = frozenset(
    {DocumentPipelineStatus.CLEAN, DocumentPipelineStatus.READY}
)


def fetch_document_file_tool(
    db: Session,
    document_id: int,
    *,
    settings: Settings | None = None,
    role: str | None = None,
    external_identity_id: int | None = None,
    owner_identity: str = "mcp_v2",
    owner_key_id: int | None = None,
) -> dict[str, Any] | None:
    """Временная одноразовая ссылка на оригинал вложения.

    None — документ не существует или не виден этой роли (так же, как у
    остальных документных инструментов: запрещённый документ неотличим от
    несуществующего). Словарь с ключом "error" — документ виден, но файла
    сейчас нет: причина называется прямо, а не маскируется пустым ответом.
    """
    settings = settings or get_settings()
    scope = _resolve_scope(db, role, external_identity_id)
    document = db.get(Document, document_id)
    if document is None or not _document_visible(document, scope):
        return None

    base: dict[str, Any] = {
        "document_id": document.id,
        "filename": document.filename,
        "mime_type": document.mime_type_detected or document.mime_type_declared,
        "sensitivity": document.sensitivity.value,
        "download_status": document.download_status.value,
        "extraction_status": document.extraction_status.value,
        "source_task_id": _task_ref(db, document, settings)[0],
        "internal_url": _task_ref(db, document, settings)[1],
    }

    if document.download_status not in _DOWNLOADABLE_STATUSES:
        return {
            **base,
            "delivery_mode": "unavailable",
            "error": "FILE_NOT_READY",
            "detail": (
                "Файл ещё не скачан и не проверен антивирусом "
                f"(состояние: {document.download_status.value})."
            ),
        }
    if not document.storage_key:
        return {
            **base,
            "delivery_mode": "unavailable",
            "error": "FILE_NOT_STORED",
            "detail": "Метаданные есть, самого файла в хранилище Hub нет.",
        }

    try:
        content = storage.read_decrypted(document.storage_key, settings=settings)
    except FileNotFoundError:
        return {
            **base,
            "delivery_mode": "unavailable",
            "error": "FILE_CONTENT_MISSING",
            "detail": "Запись о файле есть, но содержимое в хранилище отсутствует.",
        }
    except Exception as exc:  # noqa: BLE001 — причину обязаны назвать, а не проглотить
        return {
            **base,
            "delivery_mode": "unavailable",
            "error": "FILE_READ_FAILED",
            "detail": str(exc)[:200],
        }

    # Secure MCP Tunnel переносит только MCP-транспорт. Он не делает
    # произвольный HTTP /artifacts/{token} доступным ChatGPT. Поэтому
    # внутренний app_base_url (обычно 127.0.0.1) нельзя использовать как
    # внешнюю ссылку: такая ссылка выглядела бы готовой, но гарантированно
    # закончилась бы Connection refused у вызывающего клиента.
    #
    # Проверка содержимого намеренно выполняется раньше этой проверки: если
    # файл уже потерян из локального хранилища, вызывающий должен получить
    # конкретный FILE_CONTENT_MISSING, а не менее информативную ошибку
    # конфигурации внешнего шлюза.
    if not settings.public_artifact_base_url.strip():
        return {
            **base,
            "delivery_mode": "unavailable",
            "error": "ARTIFACT_PUBLIC_URL_NOT_CONFIGURED",
            "detail": (
                "Для выдачи оригинала нужен публичный HTTPS-адрес gateway "
                "/artifacts/. Secure MCP Tunnel передаёт только MCP-запросы; "
                "локальный app_base_url не подходит. Настройте "
                "PUBLIC_ARTIFACT_BASE_URL и artifact gateway."
            ),
        }

    try:
        issued = delivery.create_artifact(
            db,
            content=content,
            file_name=document.filename or f"document_{document.id}",
            content_type=(
                document.mime_type_detected
                or document.mime_type_declared
                or "application/octet-stream"
            ),
            owner_identity=owner_identity,
            owner_key_id=owner_key_id,
            purpose="document_file",
            details={
                "document_id": document.id,
                "task_id": document.task_id,
                "sensitivity": document.sensitivity.value,
            },
        )
        # Тот же урок, что и у export_dataset: create_artifact только
        # flush-ит. Без commit строка откатится при закрытии сессии, файл
        # останется на диске, а вызывающий получит рабочую на вид ссылку,
        # отдающую ARTIFACT_NOT_FOUND.
        db.commit()
    except delivery.ArtifactError as exc:
        db.rollback()
        return {
            **base,
            "delivery_mode": "unavailable",
            "error": "ARTIFACT_PERSISTENCE_FAILED",
            "detail": str(exc)[:200],
        }

    return {
        **base,
        "delivery_mode": "signed_url",
        "size_bytes": issued.size_bytes,
        "artifact_id": issued.artifact_id,
        "secure_download_url": issued.download_url,
        "expires_at": issued.expires_at.isoformat(),
        "one_time": True,
        "note": (
            "Ссылка одноразовая и живёт несколько минут. Отдаётся оригинал "
            "файла из хранилища Hub, без изменений."
        ),
    }
