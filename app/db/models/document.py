"""Этап G4, раздел 6: модель данных для документов Pyrus и Базы знаний.

Дедупликация (раздел 10) реализована через content-addressed storage:
storage_key детерминированно вычисляется из sha256 (см.
app/services/documents/storage.py), поэтому одинаковый бинарный контент
физически хранится один раз независимо от того, сколько строк `documents`
на него ссылаются. `document_sources` — авторитетная many-to-many связь
документ->место появления; `documents.task_id/comment_id/field_id` —
денормализованные "первое место обнаружения" для быстрого доступа.
"""

import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin
from app.db.enums import (
    DocumentExtractionStatus,
    DocumentPipelineStatus,
    DocumentScanStatus,
    DocumentSourceType,
    FragmentType,
    Sensitivity,
)


class Document(Base, TimestampMixin):
    """Одна строка на уникальный pyrus_file_id (раздел 4 — metadata-инвентарь
    уже строится по этому ключу). sha256/storage_key заполняются только
    после реального скачивания (G4B+) — до этого NULL, документ в статусе
    discovered/queued."""

    __tablename__ = "documents"
    __table_args__ = (UniqueConstraint("pyrus_file_id", name="uq_documents_pyrus_file_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # String, не BigInteger — раздел G4G продолжения: живым тестом
    # обнаружено, что вложения статей Базы знаний используют UUID-строку
    # (пример: "08b92009-117a-4fb7-b5a6-11cd1f2e1011"), а не числовой ID, как
    # вложения задач. Единое строковое поле хранит оба вида идентификаторов.
    pyrus_file_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # index=True — раздел G4F: точный поиск по имени файла без полного
    # Python-скана (search_index.py::search_documents).
    filename: Mapped[str | None] = mapped_column(String(500), nullable=True, index=True)
    safe_filename: Mapped[str | None] = mapped_column(String(500), nullable=True)
    mime_type_declared: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    mime_type_detected: Mapped[str | None] = mapped_column(String(255), nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Цепочка версий: root_file_id ведёт на первую версию (миграция
    # c9d31f6a2b48). У первой версии он пуст.
    root_file_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    pyrus_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pyrus_md5: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)

    source_type: Mapped[DocumentSourceType] = mapped_column(
        Enum(DocumentSourceType, name="document_source_type", native_enum=False, length=32),
        nullable=False,
    )
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("pyrus_sources.id", ondelete="SET NULL"), nullable=True, index=True
    )
    task_id: Mapped[int | None] = mapped_column(
        ForeignKey("pyrus_tasks.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # BigInteger — раздел G4/9: живым тестом обнаружено, что реальные Pyrus
    # comment_id превышают диапазон INT4 (пример: 7000000001 > 2^31-1), в
    # отличие от field_id (порядковый номер поля внутри формы, малый).
    comment_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    field_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    knowledge_article_id: Mapped[int | None] = mapped_column(
        ForeignKey("knowledge_articles.id", ondelete="SET NULL"), nullable=True
    )

    sensitivity: Mapped[Sensitivity] = mapped_column(
        Enum(Sensitivity, name="document_sensitivity", native_enum=False, length=32),
        default=Sensitivity.INTERNAL, nullable=False,
    )
    access_policy: Mapped[str | None] = mapped_column(String(64), nullable=True)
    download_status: Mapped[DocumentPipelineStatus] = mapped_column(
        Enum(DocumentPipelineStatus, name="document_pipeline_status", native_enum=False, length=32),
        default=DocumentPipelineStatus.DISCOVERED, nullable=False,
    )
    scan_status: Mapped[DocumentScanStatus] = mapped_column(
        Enum(DocumentScanStatus, name="document_scan_status", native_enum=False, length=32),
        default=DocumentScanStatus.NOT_SCANNED, nullable=False,
    )
    extraction_status: Mapped[DocumentExtractionStatus] = mapped_column(
        Enum(DocumentExtractionStatus, name="document_extraction_status", native_enum=False, length=32),
        default=DocumentExtractionStatus.NOT_STARTED, nullable=False,
    )
    storage_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    encryption_key_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mime_mismatch: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class DocumentVersion(Base):
    __tablename__ = "document_versions"
    __table_args__ = (UniqueConstraint("document_id", "version_number", name="uq_doc_version"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    storage_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    encryption_key_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DocumentSource(Base):
    """Many-to-many: где встречается документ (раздел 6/10 — "не терять
    связь с каждой задачей")."""

    __tablename__ = "document_sources"
    __table_args__ = (
        UniqueConstraint(
            "document_id", "task_id", "comment_id", "field_id", "knowledge_article_id",
            name="uq_document_source_location",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_type: Mapped[DocumentSourceType] = mapped_column(
        Enum(DocumentSourceType, name="document_source_type_ds", native_enum=False, length=32),
        nullable=False,
    )
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("pyrus_sources.id", ondelete="SET NULL"), nullable=True
    )
    task_id: Mapped[int | None] = mapped_column(
        ForeignKey("pyrus_tasks.id", ondelete="CASCADE"), nullable=True
    )
    comment_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    field_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    knowledge_article_id: Mapped[int | None] = mapped_column(
        ForeignKey("knowledge_articles.id", ondelete="CASCADE"), nullable=True
    )
    discovered_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DocumentDownload(Base):
    """История попыток скачивания — checkpoint/resume/retry (раздел 24)."""

    __tablename__ = "document_downloads"

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[DocumentPipelineStatus] = mapped_column(
        Enum(DocumentPipelineStatus, name="document_pipeline_status_dl", native_enum=False, length=32),
        nullable=False,
    )
    attempted_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bytes_downloaded: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class DocumentExtraction(Base):
    __tablename__ = "document_extractions"

    id: Mapped[int] = mapped_column(primary_key=True)
    document_version_id: Mapped[int] = mapped_column(
        ForeignKey("document_versions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[DocumentExtractionStatus] = mapped_column(
        Enum(DocumentExtractionStatus, name="document_extraction_status_ex", native_enum=False, length=32),
        nullable=False,
    )
    engine: Mapped[str | None] = mapped_column(String(64), nullable=True)
    engine_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    used_ocr: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    quality_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    started_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class DocumentFragment(Base):
    """Раздел 16: структурный фрагмент документа с сохранённой provenance."""

    __tablename__ = "document_fragments"

    id: Mapped[int] = mapped_column(primary_key=True)
    document_version_id: Mapped[int] = mapped_column(
        ForeignKey("document_versions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    fragment_type: Mapped[FragmentType] = mapped_column(
        Enum(FragmentType, name="fragment_type", native_enum=False, length=32), nullable=False
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    page: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sheet: Mapped[str | None] = mapped_column(String(255), nullable=True)
    row_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    row_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    column_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    column_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    text_redacted: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Раздел G4F: ОТДЕЛЬНЫЙ поисковый индекс от task_search_documents.search_vector
    # (не смешивается с задачами) — заполняется app/services/documents/search_index.py,
    # GIN-индекс добавлен отдельной миграцией.
    search_vector: Mapped[str | None] = mapped_column(TSVECTOR, nullable=True)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    token_estimate: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sensitivity: Mapped[Sensitivity] = mapped_column(
        Enum(Sensitivity, name="fragment_sensitivity", native_enum=False, length=32),
        default=Sensitivity.INTERNAL, nullable=False,
    )
    access_policy: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DocumentTable(Base):
    __tablename__ = "document_tables"

    id: Mapped[int] = mapped_column(primary_key=True)
    document_version_id: Mapped[int] = mapped_column(
        ForeignKey("document_versions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    sheet_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    page: Mapped[int | None] = mapped_column(Integer, nullable=True)
    table_index: Mapped[int] = mapped_column(Integer, nullable=False)
    row_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    column_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    detected_headers: Mapped[dict | list | None] = mapped_column(JSONB, nullable=True)
    hidden: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DocumentTableRow(Base):
    __tablename__ = "document_table_rows"

    id: Mapped[int] = mapped_column(primary_key=True)
    table_id: Mapped[int] = mapped_column(
        ForeignKey("document_tables.id", ondelete="CASCADE"), nullable=False, index=True
    )
    row_index: Mapped[int] = mapped_column(Integer, nullable=False)
    is_header: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class DocumentCell(Base):
    __tablename__ = "document_cells"

    id: Mapped[int] = mapped_column(primary_key=True)
    row_id: Mapped[int] = mapped_column(
        ForeignKey("document_table_rows.id", ondelete="CASCADE"), nullable=False, index=True
    )
    column_index: Mapped[int] = mapped_column(Integer, nullable=False)
    cell_address: Mapped[str | None] = mapped_column(String(16), nullable=True)
    raw_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    displayed_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    formula: Mapped[str | None] = mapped_column(Text, nullable=True)
    number_format: Mapped[str | None] = mapped_column(String(128), nullable=True)
    is_merged: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    currency: Mapped[str | None] = mapped_column(String(8), nullable=True)
    normalized_numeric_value: Mapped[float | None] = mapped_column(Float, nullable=True)


class KnowledgeSection(Base):
    __tablename__ = "knowledge_sections"
    __table_args__ = (UniqueConstraint("pyrus_topic_id", name="uq_knowledge_section_pyrus_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    pyrus_topic_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    parent_section_id: Mapped[int | None] = mapped_column(
        ForeignKey("knowledge_sections.id", ondelete="SET NULL"), nullable=True
    )
    access_right: Mapped[str | None] = mapped_column(String(32), nullable=True)
    is_open_for_organization: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_public: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    synced_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class KnowledgeArticle(Base, TimestampMixin):
    __tablename__ = "knowledge_articles"
    __table_args__ = (UniqueConstraint("pyrus_article_id", name="uq_knowledge_article_pyrus_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    pyrus_article_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    section_id: Mapped[int | None] = mapped_column(
        ForeignKey("knowledge_sections.id", ondelete="SET NULL"), nullable=True
    )
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    body_markdown: Mapped[str | None] = mapped_column(Text, nullable=True)
    author_ref: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    pyrus_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    access_right: Mapped[str | None] = mapped_column(String(32), nullable=True)
    is_open_for_organization: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_public: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Раздел G4/21: по умолчанию false, пока не проведён отдельный review —
    # НЕ путать с PyrusSource.chat_visible (это отдельный флаг для v2 draft
    # tools, раздел 19 — текущий ChatGPT App v1 документные tools не получает вовсе).
    document_chat_visible: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Продолжение Этапа G4, раздел 13: "не удаляй статью сразу, если она
    # перестала возвращаться API" — active/not_seen/possibly_deleted/
    # permission_changed. Пересчитывается на каждом полном sync_knowledge_base.
    sync_status: Mapped[str] = mapped_column(String(32), default="active", nullable=False)
    synced_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Раздел 14 продолжения G4: ОТДЕЛЬНЫЙ поисковый индекс БЗ — НЕ смешан с
    # document_fragments.search_vector (документы) или
    # task_search_documents.search_vector (задачи). См. kb_search.py.
    search_vector: Mapped[str | None] = mapped_column(TSVECTOR, nullable=True)


class KnowledgeArticleVersion(Base):
    """Раздел 5: Pyrus не предоставляет API истории версий статей
    (не подтверждено документацией) — локальный снапшот при каждом sync,
    если pyrus_version изменился."""

    __tablename__ = "knowledge_article_versions"
    __table_args__ = (UniqueConstraint("article_id", "pyrus_version", name="uq_kb_article_version"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    article_id: Mapped[int] = mapped_column(
        ForeignKey("knowledge_articles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    pyrus_version: Mapped[int] = mapped_column(Integer, nullable=False)
    body_markdown: Mapped[str | None] = mapped_column(Text, nullable=True)
    synced_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DocumentAccessPolicy(Base):
    __tablename__ = "document_access_policies"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    roles: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    min_sensitivity: Mapped[Sensitivity] = mapped_column(
        Enum(Sensitivity, name="policy_min_sensitivity", native_enum=False, length=32),
        default=Sensitivity.INTERNAL, nullable=False,
    )
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DocumentSyncRun(Base):
    """Аналог SyncRun для документного pipeline (раздел 24)."""

    __tablename__ = "document_sync_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    wave_label: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    started_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    files_discovered: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    files_downloaded: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    files_clean: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    files_infected: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    files_failed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
