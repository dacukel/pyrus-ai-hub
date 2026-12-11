"""Этап G4, разделы 4/8/9/12/13: единый конвейер обработки ОДНОГО документа —
discovered -> download -> verify -> quarantine(+encrypt) -> scan -> clean/
infected/blocked -> extract -> fragment/table/cell -> ready.

Ошибка одного файла НЕ поднимается наружу как исключение вызывающему коду —
записывается в Document.error + FAILED, чтобы один плохой файл не обрушивал
всю волну синхронизации (раздел 8: "one-file-error must not abort source
sync"). Единственное исключение — DocumentProcessingBlocked для случаев,
явно перечисленных как легитимная внешняя блокировка (раздел 33): защищённый
паролем документ.
"""

import contextlib
import datetime
import hashlib
import mimetypes as _mimetypes
import signal
from collections.abc import Iterator
from typing import Any, Protocol

import magic
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clients.pyrus import PyrusClient
from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.core.metrics import (
    DOCUMENT_PROCESSING_DURATION_SECONDS,
    DOCUMENTS_BLOCKED_TOTAL,
    DOCUMENTS_DOWNLOADED_TOTAL,
    DOCUMENTS_DUPLICATE_TOTAL,
    DOCUMENTS_EXTRACTED_TOTAL,
    DOCUMENTS_FAILED_TOTAL,
    DOCUMENTS_OCR_TOTAL,
    DOCUMENTS_SCAN_CLEAN_TOTAL,
    DOCUMENTS_SCAN_INFECTED_TOTAL,
)
from app.db.enums import (
    DocumentExtractionStatus,
    DocumentPipelineStatus,
    DocumentScanStatus,
    FragmentType,
    Sensitivity,
)
from app.db.models.audit import AuditLog
from app.db.models.document import (
    Document,
    DocumentCell,
    DocumentDownload,
    DocumentExtraction,
    DocumentFragment,
    DocumentTable,
    DocumentTableRow,
    DocumentVersion,
)
from app.services.documents import scan, storage
from app.services.documents.extract import docx as docx_extract
from app.services.documents.extract import ocr as ocr_extract
from app.services.documents.extract import pdf as pdf_extract
from app.services.documents.extract import pptx as pptx_extract
from app.services.documents.extract import text as text_extract
from app.services.documents.extract import xls as xls_extract
from app.services.documents.extract import xlsx as xlsx_extract
from app.services.documents.extract.errors import (
    CorruptedDocumentError,
    EmptyDocumentError,
    PasswordProtectedError,
)
from app.services.documents.inventory import has_suspicious_extension
from app.services.documents.search_index import reindex_document_version

logger = get_logger(__name__)

_EXT_ROUTES: dict[str, str] = {
    ".pdf": "pdf",
    ".docx": "docx",
    ".xlsx": "xlsx",
    ".xls": "xls",
    ".csv": "csv",
    ".txt": "text",
    ".html": "html",
    ".htm": "html",
    ".rtf": "rtf",
    ".pptx": "pptx",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".tiff": "image",
    ".tif": "image",
}


class _SpreadsheetSheetLike(Protocol):
    """XlsxSheet и XlsSheet (extract/xlsx.py, extract/xls.py) — структурно
    совместимы по name/hidden/max_row/max_col/cells; cells типизирован как
    Any, т.к. XlsxCell/XlsCell — разные dataclass'ы с разным набором полей
    (formula/is_merged есть только у XlsxCell) и list[] инвариантен."""

    name: str
    hidden: bool
    max_row: int
    max_col: int
    cells: list[Any]


class DocumentProcessingBlocked(Exception):
    """Легитимная внешняя блокировка (раздел 33 мастер-промпта: пароль на
    документе и т.п.) — не баг, вызывающий код продолжает со следующим файлом."""


def _extension(filename: str | None) -> str:
    if not filename or "." not in filename:
        return ""
    return "." + filename.rsplit(".", 1)[-1].lower()


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _audit(db: Session, action: str, document: Document, details: dict | None = None) -> None:
    """Раздел 26 продолжения G4: НЕ логирует content/PII/secrets — только
    id/статусы/счётчики (details ограничен вызывающим кодом)."""
    db.add(
        AuditLog(
            actor="document_pipeline",
            action=action,
            entity_type="document",
            entity_id=str(document.id),
            details_json=details or {},
            created_at=_now(),
        )
    )


async def process_discovered_document(
    db: Session,
    *,
    document: Document,
    client: PyrusClient,
    settings: Settings | None = None,
) -> Document:
    settings = settings or get_settings()
    try:
        await _run_pipeline(db, document, client, settings)
    except DocumentProcessingBlocked as exc:
        # Раздел 11 продолжения G4: password_required — легитимный терминальный
        # статус, УЖЕ корректно проставлен внутри _run_pipeline (CLEAN +
        # extraction_status=PASSWORD_REQUIRED) до re-raise; здесь только
        # логируем факт блокировки для агрегации волны, статус НЕ трогаем
        # (раньше здесь ошибочно перезаписывался в FAILED — реальный баг).
        db.flush()
        logger.warning("document_processing_blocked", document_id=document.id, reason=str(exc))
    except Exception as exc:  # noqa: BLE001 - раздел 8: изоляция ошибки одного файла
        # A database error (for example a parser returning a NUL byte) leaves
        # the SQLAlchemy transaction in a failed state. Updating the same
        # object would then raise PendingRollbackError and abort the batch.
        # Roll back only this document's transaction, reload the row, and
        # persist a terminal per-file error.
        db.rollback()
        failed_document = db.get(Document, document.id)
        if failed_document is None:
            logger.error(
                "document_processing_failed_row_missing",
                document_id=document.id,
                error=f"{type(exc).__name__}: {exc}"[:2000],
            )
            return document
        failed_document.download_status = DocumentPipelineStatus.FAILED
        failed_document.error = f"{type(exc).__name__}: {exc}"[:2000]
        db.flush()
        logger.error(
            "document_processing_failed",
            document_id=failed_document.id,
            error=failed_document.error,
        )
        return failed_document
    return document


async def _run_pipeline(
    db: Session, document: Document, client: PyrusClient, settings: Settings
) -> None:
    processing_started_at = datetime.datetime.now(datetime.UTC)

    if has_suspicious_extension(document.filename):
        document.download_status = DocumentPipelineStatus.BLOCKED
        document.error = "Подозрительное расширение файла — заблокировано без скачивания"
        DOCUMENTS_BLOCKED_TOTAL.inc()
        _audit(db, "document_blocked", document, {"reason": "suspicious_extension"})
        db.flush()
        return

    if document.size_bytes and document.size_bytes > settings.document_max_size_mb * 1024 * 1024:
        document.download_status = DocumentPipelineStatus.FAILED
        document.error = (
            f"Размер {document.size_bytes} байт превышает DOCUMENT_MAX_SIZE_MB="
            f"{settings.document_max_size_mb}"
        )
        db.flush()
        return

    if not document.pyrus_file_id.isdigit():
        # Раздел G4G продолжения: вложения статей Базы знаний используют
        # UUID-идентификатор (не числовой, как у вложений задач) — совместимость
        # GET /files/download/{id} с UUID-формой НЕ подтверждена документацией
        # или живым тестом (не выдумываем endpoint). Честный статус вместо
        # попытки скачать по непроверенному пути.
        document.download_status = DocumentPipelineStatus.FAILED
        document.error = (
            "pyrus_file_id не числовой (вероятно, вложение статьи Базы знаний) — "
            "скачивание через /files/download/{id} не подтверждено для этой формы ID"
        )
        db.flush()
        return

    document.download_status = DocumentPipelineStatus.DOWNLOADING
    _audit(db, "document_download_started", document)
    db.flush()

    download_record = DocumentDownload(
        document_id=document.id,
        status=DocumentPipelineStatus.DOWNLOADING,
        attempted_at=_now(),
    )
    db.add(download_record)
    db.flush()

    try:
        data = await client.download_file(int(document.pyrus_file_id))
    except Exception as exc:  # noqa: BLE001 - фиксируем причину в DocumentDownload и пробрасываем
        download_record.status = DocumentPipelineStatus.FAILED
        download_record.completed_at = _now()
        download_record.error = str(exc)[:2000]
        document.download_status = DocumentPipelineStatus.FAILED
        document.error = f"Ошибка скачивания: {exc}"[:2000]
        DOCUMENTS_FAILED_TOTAL.labels(stage="download").inc()
        db.flush()
        return

    if len(data) > settings.document_max_size_mb * 1024 * 1024:
        download_record.status = DocumentPipelineStatus.FAILED
        download_record.completed_at = _now()
        download_record.bytes_downloaded = len(data)
        document.download_status = DocumentPipelineStatus.FAILED
        document.error = (
            f"Фактический размер {len(data)} байт превышает DOCUMENT_MAX_SIZE_MB="
            f"{settings.document_max_size_mb}"
        )
        db.flush()
        return

    sha256 = hashlib.sha256(data).hexdigest()
    detected_mime = magic.from_buffer(data, mime=True)
    declared_mime = document.mime_type_declared or _mimetypes.guess_type(document.filename or "")[0]

    document.sha256 = sha256
    document.size_bytes = len(data)
    document.mime_type_detected = detected_mime
    document.mime_mismatch = _is_mime_mismatch(declared_mime, detected_mime)

    download_record.status = DocumentPipelineStatus.DOWNLOADED
    download_record.completed_at = _now()
    download_record.http_status = 200
    download_record.bytes_downloaded = len(data)

    document.download_status = DocumentPipelineStatus.DOWNLOADED
    _audit(db, "document_downloaded", document, {"size_bytes": len(data)})
    _audit(db, "document_hash_verified", document, {"sha256": sha256})
    DOCUMENTS_DOWNLOADED_TOTAL.labels(sensitivity=document.sensitivity.value).inc()
    is_duplicate = (
        db.execute(select(Document.id).where(Document.sha256 == sha256, Document.id != document.id)).first()
        is not None
    )
    if is_duplicate:
        DOCUMENTS_DUPLICATE_TOTAL.inc()
    storage_key = storage.write_to_quarantine(sha256, data, settings)
    document.storage_key = storage_key
    document.encryption_key_version = settings.document_encryption_key_version
    document.download_status = DocumentPipelineStatus.QUARANTINED
    _audit(db, "document_encrypted", document, {"key_version": settings.document_encryption_key_version})
    _audit(db, "document_quarantined", document)
    db.flush()

    version = DocumentVersion(
        document_id=document.id,
        version_number=1,
        sha256=sha256,
        size_bytes=len(data),
        storage_key=storage_key,
        encryption_key_version=settings.document_encryption_key_version,
        created_at=_now(),
    )
    db.add(version)
    db.flush()

    document.download_status = DocumentPipelineStatus.SCANNING
    db.flush()
    scan_result = scan.scan_bytes(data, settings)
    document.scan_status = scan_result.status

    if scan_result.status == DocumentScanStatus.INFECTED:
        document.download_status = DocumentPipelineStatus.INFECTED
        document.error = f"ClamAV: {scan_result.detail}"
        DOCUMENTS_SCAN_INFECTED_TOTAL.inc()
        _audit(db, "document_scan_infected", document)
        storage.delete_from_quarantine(storage_key, settings)
        db.flush()
        return

    if scan_result.status != DocumentScanStatus.CLEAN:
        # SCAN_UNAVAILABLE — раздел 8: файл НИКОГДА не считается безопасным
        # автоматически. Остаётся в quarantine (не удаляется — может быть
        # пересканирован позже, если malware_scan_required=false намеренно
        # допускает работу без сканера, документ просто не продвигается
        # дальше QUARANTINED).
        document.download_status = DocumentPipelineStatus.QUARANTINED
        document.error = "Сканирование недоступно — файл остаётся в карантине"
        db.flush()
        return

    storage.promote_to_clean(storage_key, settings)
    document.download_status = DocumentPipelineStatus.CLEAN
    DOCUMENTS_SCAN_CLEAN_TOTAL.inc()
    _audit(db, "document_scan_clean", document)
    db.flush()

    if document.mime_mismatch:
        document.error = (
            f"MIME mismatch: declared={declared_mime!r} detected={detected_mime!r} — "
            "автоматическое извлечение пропущено, требуется проверка"
        )
        db.flush()
        return

    document.download_status = DocumentPipelineStatus.EXTRACTING
    _audit(db, "document_extraction_started", document)
    db.flush()

    extraction = DocumentExtraction(
        document_version_id=version.id,
        status=DocumentExtractionStatus.IN_PROGRESS,
        started_at=_now(),
    )
    db.add(extraction)
    db.flush()

    file_kind = _EXT_ROUTES.get(_extension(document.filename), "unknown")
    try:
        with _stage_timeout(settings.document_extraction_timeout_seconds):
            _extract_and_persist(db, document, version, extraction, data, settings)
        db.flush()
        reindex_document_version(db, version.id)
        extraction.status = DocumentExtractionStatus.DONE
        extraction.completed_at = _now()
        document.extraction_status = DocumentExtractionStatus.DONE
        document.download_status = DocumentPipelineStatus.READY
        DOCUMENTS_EXTRACTED_TOTAL.labels(format=file_kind).inc()
        _audit(db, "document_extraction_completed", document, {"format": file_kind})
        if extraction.used_ocr:
            DOCUMENTS_OCR_TOTAL.inc(extraction.page_count or 1)
            _audit(db, "document_ocr_completed", document, {"pages": extraction.page_count or 1})
        _audit(db, "document_indexed", document)
    except PasswordProtectedError as exc:
        extraction.status = DocumentExtractionStatus.PASSWORD_REQUIRED
        extraction.completed_at = _now()
        extraction.error = str(exc)
        document.extraction_status = DocumentExtractionStatus.PASSWORD_REQUIRED
        document.download_status = DocumentPipelineStatus.CLEAN
        document.error = str(exc)
        DOCUMENTS_FAILED_TOTAL.labels(stage="extraction_password").inc()
        raise DocumentProcessingBlocked(str(exc)) from exc
    except CorruptedDocumentError as exc:
        extraction.status = DocumentExtractionStatus.CORRUPTED
        extraction.completed_at = _now()
        extraction.error = str(exc)
        document.extraction_status = DocumentExtractionStatus.CORRUPTED
        document.download_status = DocumentPipelineStatus.CLEAN
        document.error = str(exc)
        DOCUMENTS_FAILED_TOTAL.labels(stage="extraction_corrupted").inc()
    except EmptyDocumentError as exc:
        extraction.status = DocumentExtractionStatus.EMPTY
        extraction.completed_at = _now()
        extraction.error = str(exc)
        document.extraction_status = DocumentExtractionStatus.EMPTY
        document.download_status = DocumentPipelineStatus.CLEAN
        document.error = str(exc)
        DOCUMENTS_FAILED_TOTAL.labels(stage="extraction_empty").inc()
    except _UnsupportedFormat as exc:
        extraction.status = DocumentExtractionStatus.UNSUPPORTED_FORMAT
        extraction.completed_at = _now()
        document.extraction_status = DocumentExtractionStatus.UNSUPPORTED_FORMAT
        document.download_status = DocumentPipelineStatus.CLEAN
        document.error = str(exc)
        DOCUMENTS_FAILED_TOTAL.labels(stage="extraction_unsupported").inc()
    except Exception as exc:  # noqa: BLE001 - раздел 8: не обрушивать волну целиком
        extraction.status = DocumentExtractionStatus.FAILED
        extraction.completed_at = _now()
        extraction.error = f"{type(exc).__name__}: {exc}"[:2000]
        document.extraction_status = DocumentExtractionStatus.FAILED
        document.download_status = DocumentPipelineStatus.CLEAN
        document.error = extraction.error
        DOCUMENTS_FAILED_TOTAL.labels(stage="extraction_error").inc()
        _audit(db, "document_extraction_failed", document, {"error_type": type(exc).__name__})
    db.flush()
    DOCUMENT_PROCESSING_DURATION_SECONDS.observe(
        (datetime.datetime.now(datetime.UTC) - processing_started_at).total_seconds()
    )


class _UnsupportedFormat(Exception):
    pass


class ExtractionStageTimeoutError(Exception):
    """GATE D: тот же класс риска, что и живой инцидент с зависшим tesseract
    (см. app/services/documents/extract/ocr.py::OcrTimeoutError), но для
    ЛЮБОЙ стадии _extract_and_persist — pdf/docx/xlsx/xls/pptx-парсеры тоже
    чистый Python без встроенного timeout и могут зависнуть на повреждённом
    файле. Ловится тем же generic `except Exception` в _run_pipeline, что и
    OcrTimeoutError — чистый reason-coded FAILED, не тихое зависание."""


def _sanitize_text(value: str | None) -> str | None:
    """Remove NUL characters that PostgreSQL text/jsonb cannot store."""
    return value.replace("\x00", "") if value is not None else None


def _sanitize_value(value: Any) -> Any:
    """Sanitize text-shaped parser output while preserving numeric values."""
    return _sanitize_text(value) if isinstance(value, str) else value


@contextlib.contextmanager
def _stage_timeout(seconds: int) -> Iterator[None]:
    """signal.alarm — процесс-широкий, поэтому только для однопоточного
    контекста (Celery prefork worker / CLI-процесс, оба — да). Не прерывает
    вызовы, которые долго блокируются в C-коде без освобождения GIL — это
    известное ограничение SIGALRM-подхода (тот же trade-off, что и у
    большинства timeout-декораторов на Unix), но принципиально лучше
    отсутствия таймаута вовсе."""
    if seconds <= 0:
        yield
        return

    def _on_alarm(signum: int, frame: Any) -> None:
        raise ExtractionStageTimeoutError(f"стадия извлечения не завершилась за {seconds}с")

    previous_handler = signal.signal(signal.SIGALRM, _on_alarm)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous_handler)


def _is_mime_mismatch(declared: str | None, detected: str | None) -> bool:
    if not declared or not detected:
        return False
    # Сравниваем верхнеуровневый тип (application/text/image) — достаточно
    # строго для раздела 9 ("declared vs detected vs magic bytes"), не
    # требуя побайтового совпадения полной MIME-строки (Office-форматы
    # нередко определяются magic как более общий "application/zip", что не
    # является реальным несоответствием типа).
    return declared.split("/")[0] != detected.split("/")[0]


def _add_fragment(
    db: Session,
    *,
    document_version_id: int,
    fragment_type: FragmentType,
    sequence: int,
    text: str,
    sensitivity: Sensitivity,
    page: int | None = None,
    sheet: str | None = None,
    row_start: int | None = None,
    row_end: int | None = None,
    column_start: int | None = None,
    column_end: int | None = None,
) -> None:
    text = _sanitize_text(text) or ""
    if not text.strip():
        return
    db.add(
        DocumentFragment(
            document_version_id=document_version_id,
            fragment_type=fragment_type,
            sequence=sequence,
            page=page,
            sheet=sheet,
            row_start=row_start,
            row_end=row_end,
            column_start=column_start,
            column_end=column_end,
            text=text,
            sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
            token_estimate=max(1, len(text) // 4),
            sensitivity=sensitivity,
            created_at=_now(),
        )
    )


def _persist_grid_as_table(
    db: Session,
    *,
    document_version_id: int,
    rows: list[list[str]],
    sheet_name: str | None,
    page: int | None,
    table_index: int,
    hidden: bool = False,
) -> None:
    if not rows:
        return
    clean_rows = [[_sanitize_value(cell) for cell in row] for row in rows]
    table = DocumentTable(
        document_version_id=document_version_id,
        sheet_name=sheet_name,
        page=page,
        table_index=table_index,
        row_count=len(rows),
        column_count=max((len(r) for r in rows), default=0),
        detected_headers=clean_rows[0] if clean_rows else None,
        hidden=hidden,
        created_at=_now(),
    )
    db.add(table)
    db.flush()
    for row_idx, row in enumerate(clean_rows):
        row_obj = DocumentTableRow(table_id=table.id, row_index=row_idx, is_header=(row_idx == 0))
        db.add(row_obj)
        db.flush()
        for col_idx, cell_text in enumerate(row):
            db.add(
                DocumentCell(
                    row_id=row_obj.id,
                    column_index=col_idx,
                    cell_address=None,
                    raw_value=_sanitize_value(cell_text),
                    displayed_value=_sanitize_value(cell_text),
                )
            )


def _persist_spreadsheet_sheet(
    db: Session,
    document_version_id: int,
    table_index: int,
    sheet: _SpreadsheetSheetLike,
    sensitivity: Sensitivity,
) -> None:
    """Общая логика для XlsxSheet и XlsSheet (extract/xlsx.py, extract/xls.py)
    — те же поля кроме formula/is_merged, которых xlrd не даёт (getattr с
    default=None/False ниже)."""
    _add_fragment(
        db,
        document_version_id=document_version_id,
        fragment_type=FragmentType.SHEET_TABLE,
        sequence=table_index,
        sheet=_sanitize_text(sheet.name),
        row_start=1,
        row_end=sheet.max_row,
        column_start=1,
        column_end=sheet.max_col,
        text=f"Лист {sheet.name}: {len(sheet.cells)} непустых ячеек",
        sensitivity=sensitivity,
    )
    doc_table = DocumentTable(
        document_version_id=document_version_id,
        sheet_name=_sanitize_text(sheet.name),
        page=None,
        table_index=table_index,
        row_count=sheet.max_row,
        column_count=sheet.max_col,
        detected_headers=None,
        hidden=sheet.hidden,
        created_at=_now(),
    )
    db.add(doc_table)
    db.flush()
    rows_by_index: dict[int, DocumentTableRow] = {}
    for cell in sheet.cells:
        row_obj = rows_by_index.get(cell.row)
        if row_obj is None:
            row_obj = DocumentTableRow(table_id=doc_table.id, row_index=cell.row, is_header=(cell.row == 1))
            db.add(row_obj)
            db.flush()
            rows_by_index[cell.row] = row_obj
        db.add(
            DocumentCell(
                row_id=row_obj.id,
                column_index=cell.col,
                cell_address=cell.address,
                raw_value=_sanitize_value(cell.raw_value),
                displayed_value=_sanitize_value(cell.displayed_value),
                formula=_sanitize_text(getattr(cell, "formula", None)),
                number_format=_sanitize_text(cell.number_format),
                is_merged=getattr(cell, "is_merged", False),
            )
        )


def _extract_and_persist(
    db: Session,
    document: Document,
    version: DocumentVersion,
    extraction: DocumentExtraction,
    data: bytes,
    settings: Settings,
) -> None:
    kind = _EXT_ROUTES.get(_extension(document.filename))
    sensitivity = document.sensitivity
    vid = version.id

    if kind == "pdf":
        result = pdf_extract.extract_pdf(data, ocr_enabled=settings.ocr_enabled)
        extraction.engine = "pypdf+pymupdf+tesseract" if result.ocr_pages_attempted else "pypdf"
        extraction.page_count = result.page_count
        extraction.used_ocr = result.ocr_pages_attempted > 0
        ocr_confidences = [p.ocr.confidence for p in result.pages if p.ocr and p.ocr.confidence is not None]
        if ocr_confidences:
            extraction.quality_score = sum(ocr_confidences) / len(ocr_confidences)
        for page in result.pages:
            _add_fragment(
                db,
                document_version_id=vid,
                fragment_type=FragmentType.PAGE,
                sequence=page.page_number,
                page=page.page_number,
                text=page.text,
                sensitivity=sensitivity,
            )
        notes = []
        if result.needs_ocr:
            notes.append("часть страниц без текстового слоя осталась без OCR (OCR_ENABLED=false или недоступен)")
        if result.ocr_pages_skipped_over_limit:
            notes.append(
                f"{result.ocr_pages_skipped_over_limit} страниц пропущены OCR — превышен MAX_OCR_PAGES"
            )
        if notes:
            extraction.error = ((extraction.error or "") + "; " + "; ".join(notes)).strip("; ")

    elif kind == "docx":
        docx_result = docx_extract.extract_docx(data)
        extraction.engine = "python-docx"
        seq = 0
        for p in docx_result.paragraphs:
            _add_fragment(
                db,
                document_version_id=vid,
                fragment_type=FragmentType.HEADING if p.is_heading else FragmentType.PARAGRAPH,
                sequence=seq,
                text=p.text,
                sensitivity=sensitivity,
            )
            seq += 1
        for header_text in docx_result.headers + docx_result.footers:
            _add_fragment(
                db,
                document_version_id=vid,
                fragment_type=FragmentType.PARAGRAPH,
                sequence=seq,
                text=header_text,
                sensitivity=sensitivity,
            )
            seq += 1
        for ti, table in enumerate(docx_result.tables):
            _persist_grid_as_table(
                db, document_version_id=vid, rows=table.rows, sheet_name=None, page=None, table_index=ti
            )
            _add_fragment(
                db,
                document_version_id=vid,
                fragment_type=FragmentType.TABLE,
                sequence=seq,
                text=" | ".join(table.rows[0]) if table.rows else "",
                sensitivity=sensitivity,
            )
            seq += 1

    elif kind == "xlsx":
        xlsx_result = xlsx_extract.extract_xlsx(data)
        extraction.engine = "openpyxl"
        for ti, sheet in enumerate(xlsx_result.sheets):
            _persist_spreadsheet_sheet(db, vid, ti, sheet, sensitivity)

    elif kind == "xls":
        xls_result = xls_extract.extract_xls(data)
        extraction.engine = "xlrd"
        extraction.error = (
            (extraction.error or "")
            + "; legacy .xls: формулы недоступны (xlrd отдаёт только вычисленное значение)"
        ).strip("; ")
        for ti, xls_sheet in enumerate(xls_result.sheets):
            _persist_spreadsheet_sheet(db, vid, ti, xls_sheet, sensitivity)

    elif kind == "pptx":
        pptx_result = pptx_extract.extract_pptx(data)
        extraction.engine = "python-pptx"
        for slide in pptx_result.slides:
            text_parts = list(slide.text_boxes)
            if slide.notes:
                text_parts.append(f"[заметки] {slide.notes}")
            _add_fragment(
                db,
                document_version_id=vid,
                fragment_type=FragmentType.SLIDE,
                sequence=slide.index,
                page=slide.index,
                text="\n".join(text_parts),
                sensitivity=sensitivity,
            )
            for ti, table_rows in enumerate(slide.tables):
                _persist_grid_as_table(
                    db,
                    document_version_id=vid,
                    rows=table_rows,
                    sheet_name=None,
                    page=slide.index,
                    table_index=ti,
                )

    elif kind == "csv":
        rows = text_extract.extract_csv_rows(data)
        extraction.engine = "stdlib-csv"
        _persist_grid_as_table(db, document_version_id=vid, rows=rows, sheet_name=None, page=None, table_index=0)
        _add_fragment(
            db,
            document_version_id=vid,
            fragment_type=FragmentType.TABLE,
            sequence=0,
            text=" | ".join(rows[0]) if rows else "",
            sensitivity=sensitivity,
        )

    elif kind == "text":
        extraction.engine = "stdlib-text"
        _add_fragment(
            db,
            document_version_id=vid,
            fragment_type=FragmentType.PARAGRAPH,
            sequence=0,
            text=text_extract.extract_text_plain(data),
            sensitivity=sensitivity,
        )

    elif kind == "html":
        extraction.engine = "stdlib-html-parser"
        _add_fragment(
            db,
            document_version_id=vid,
            fragment_type=FragmentType.PARAGRAPH,
            sequence=0,
            text=text_extract.extract_html_text(data),
            sensitivity=sensitivity,
        )

    elif kind == "rtf":
        extraction.engine = "regex-rtf-stripper"
        _add_fragment(
            db,
            document_version_id=vid,
            fragment_type=FragmentType.PARAGRAPH,
            sequence=0,
            text=text_extract.extract_rtf_text(data),
            sensitivity=sensitivity,
        )

    elif kind == "image":
        if not settings.ocr_enabled:
            raise _UnsupportedFormat("OCR отключён (OCR_ENABLED=false) — изображение не распознано")
        ocr_result = ocr_extract.ocr_image(data)
        extraction.engine = ocr_result.engine
        extraction.engine_version = ocr_result.engine_version
        extraction.used_ocr = True
        extraction.quality_score = ocr_result.confidence
        _add_fragment(
            db,
            document_version_id=vid,
            fragment_type=FragmentType.PAGE,
            sequence=1,
            page=1,
            text=ocr_result.text,
            sensitivity=sensitivity,
        )

    else:
        raise _UnsupportedFormat(
            f"Формат не поддержан в Этапе G4 (расширение "
            f"{_extension(document.filename) or '?'})"
        )
