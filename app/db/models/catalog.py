import datetime

from sqlalchemy import (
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
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin
from app.db.enums import CatalogAccessStatus, Completeness, SyncStatus


class PyrusCatalog(Base, TimestampMixin):
    """GATE D: справочник Pyrus (Контрагенты/Юр.лица/Статьи расходов/...),
    обнаруживается через GET /catalogs, headers+items — через GET
    /catalogs/{id}. Никогда не заполняется вручную из XLSX/CSV — это
    production-источник, ручные выгрузки только для сверки."""

    __tablename__ = "pyrus_catalogs"

    id: Mapped[int] = mapped_column(primary_key=True)
    catalog_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    source_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    pyrus_version: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    last_change_date: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    supervisors: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    column_settings: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    # sha256 по стабильно сериализованным headers+items — единственный
    # способ обнаружить изменение содержимого: Pyrus не даёт modified_after
    # для каталогов (raw_version растёт даже без изменений items, live
    # проверено не годится как единственный триггер diff'а).
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    access_status: Mapped[CatalogAccessStatus] = mapped_column(
        Enum(CatalogAccessStatus, name="catalog_access_status", native_enum=False, length=24),
        default=CatalogAccessStatus.ACCESSIBLE,
        nullable=False,
    )
    access_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_synced_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class PyrusCatalogHeader(Base, TimestampMixin):
    __tablename__ = "pyrus_catalog_headers"
    __table_args__ = (UniqueConstraint("catalog_id", "position", name="uq_catalog_header_position"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    catalog_id: Mapped[int] = mapped_column(
        ForeignKey("pyrus_catalogs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    header_type: Mapped[str | None] = mapped_column(String(32), nullable=True)


class PyrusCatalogItem(Base, TimestampMixin):
    """Строка справочника. Удалённые из Pyrus элементы НЕ удаляются физически
    (owner-требование — сохранить историю) — при пропаже элемента из ответа
    API проставляется removed_at, не DELETE."""

    __tablename__ = "pyrus_catalog_items"
    __table_args__ = (
        UniqueConstraint("catalog_id", "pyrus_item_id", name="uq_catalog_item"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    catalog_id: Mapped[int] = mapped_column(
        ForeignKey("pyrus_catalogs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    pyrus_item_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    values: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    first_seen_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    removed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PyrusCatalogItemAlias(Base, TimestampMixin):
    """Верифицированные syntheticы (напр. другое написание контрагента) —
    используются enrichment-слоем ТОЛЬКО как дополнительный, явно
    подтверждённый сигнал, никогда как самостоятельное совпадение по имени
    (owner-требование: не объединять контрагентов по похожести названия)."""

    __tablename__ = "pyrus_catalog_item_aliases"

    id: Mapped[int] = mapped_column(primary_key=True)
    catalog_item_id: Mapped[int] = mapped_column(
        ForeignKey("pyrus_catalog_items.id", ondelete="CASCADE"), nullable=False, index=True
    )
    alias_text: Mapped[str] = mapped_column(Text, nullable=False)
    alias_source: Mapped[str] = mapped_column(String(32), nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class PyrusCatalogVersion(Base, TimestampMixin):
    """Снапшот содержимого при каждом РЕАЛЬНОМ изменении content_hash — не на
    каждый sync-прогон (иначе версий было бы 24/день без изменений)."""

    __tablename__ = "pyrus_catalog_versions"

    id: Mapped[int] = mapped_column(primary_key=True)
    catalog_id: Mapped[int] = mapped_column(
        ForeignKey("pyrus_catalogs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    pyrus_version: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    headers_snapshot: Mapped[dict] = mapped_column(JSONB, default=list, nullable=False)
    item_count: Mapped[int] = mapped_column(Integer, nullable=False)
    captured_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PyrusCatalogLink(Base, TimestampMixin):
    """Провенанс связи поля задачи с элементом справочника — раздел
    "автоматическая связь каталогов с задачами". Заполняется отдельным
    enrichment-проходом (не этим sync), таблица создаётся заранее, чтобы
    enrichment мог начать писать в неё без новой миграции."""

    __tablename__ = "pyrus_catalog_links"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("pyrus_tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_id: Mapped[int] = mapped_column(
        ForeignKey("pyrus_sources.id", ondelete="CASCADE"), nullable=False, index=True
    )
    field_id: Mapped[str] = mapped_column(String(64), nullable=False)
    canonical_field: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    catalog_id: Mapped[int] = mapped_column(
        ForeignKey("pyrus_catalogs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    catalog_item_id: Mapped[int | None] = mapped_column(
        ForeignKey("pyrus_catalog_items.id", ondelete="SET NULL"), nullable=True, index=True
    )
    raw_value: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    mapping_method: Mapped[str] = mapped_column(String(32), nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)


class PyrusCatalogSyncRun(Base):
    """По образцу SyncRun (app/db/models/sync.py) — но не per-source: справочники
    общие на весь аккаунт, отдельного FK на pyrus_sources нет."""

    __tablename__ = "pyrus_catalog_sync_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    status: Mapped[SyncStatus] = mapped_column(
        Enum(SyncStatus, name="catalog_sync_status", native_enum=False, length=16),
        default=SyncStatus.RUNNING,
        nullable=False,
    )
    completeness: Mapped[Completeness] = mapped_column(
        Enum(Completeness, name="catalog_sync_completeness", native_enum=False),
        default=Completeness.UNKNOWN,
        nullable=False,
    )
    catalogs_discovered: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    catalogs_synced: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    catalogs_skipped_deleted: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    catalogs_unchanged: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    catalogs_failed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    items_upserted: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    items_removed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    started_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_heartbeat_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
