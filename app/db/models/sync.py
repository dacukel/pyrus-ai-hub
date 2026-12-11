import datetime

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.enums import Completeness, SyncStatus, SyncType


class SyncRun(Base):
    __tablename__ = "sync_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(
        ForeignKey("pyrus_sources.id", ondelete="CASCADE"), nullable=False, index=True
    )
    sync_type: Mapped[SyncType] = mapped_column(
        Enum(SyncType, name="sync_type", native_enum=False), nullable=False
    )
    window_start: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    window_end: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cursor_last_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    page_size: Mapped[int] = mapped_column(Integer, default=1000, nullable=False)
    include_archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    max_tasks: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[SyncStatus] = mapped_column(
        # length=16 явный (не auto-sized) — QUEUED/STALLED сейчас умещаются в
        # исходный VARCHAR(7), но следующий член enum молча бы не поместился
        # без явной ширины (тот же класс бага, что нашёлся на sensitivity —
        # StringDataRightTruncation, Этап G2).
        Enum(SyncStatus, name="sync_status", native_enum=False, length=16),
        default=SyncStatus.RUNNING,
        nullable=False,
    )
    completeness: Mapped[Completeness] = mapped_column(
        Enum(Completeness, name="sync_completeness", native_enum=False),
        default=Completeness.UNKNOWN,
        nullable=False,
    )
    received_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    skipped_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    started_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    finished_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Раздел G3B-5 Этапа G3: обновляется на каждой странице execute_run().
    # Watchdog (app/tasks/maintenance_tasks.py::detect_stalled_syncs)
    # помечает RUNNING-запуски без свежего heartbeat как STALLED и снимает
    # связанную Redis-блокировку — найдено живым инцидентом (обрыв
    # SSH-сессии оставил зависший процесс и неосвобождённую блокировку,
    # источник 69).
    last_heartbeat_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class SyncWatermark(Base):
    __tablename__ = "sync_watermarks"

    source_id: Mapped[int] = mapped_column(
        ForeignKey("pyrus_sources.id", ondelete="CASCADE"), primary_key=True
    )
    last_successful_cutoff: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
