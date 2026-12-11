"""GATE E.4D.1C.2, раздел 5: хранение снимков шаблонов и событий дрейфа.

Снимок нужен, чтобы вообще было с чем сравнивать: без сохранённого
шаблона «форма изменилась» — утверждение без доказательства. Событие
дрейфа живёт отдельно от снимка, потому что у него своя судьба: его
разбирает человек, и разбор не должен переписывать историю снимков.
"""

import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin


class FormSchemaSnapshot(Base, TimestampMixin):
    """Последний известный шаблон формы Pyrus."""

    __tablename__ = "form_schema_snapshots"
    __table_args__ = (
        UniqueConstraint("form_id", name="uq_form_schema_snapshot_form_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    form_id: Mapped[str] = mapped_column(String(32), nullable=False)
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("pyrus_sources.id", ondelete="SET NULL"), nullable=True
    )
    form_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    template_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    snapshot_version: Mapped[str] = mapped_column(String(64), nullable=False)
    field_count: Mapped[int] = mapped_column(nullable=False, default=0)
    snapshot_json: Mapped[dict] = mapped_column(JSONB, nullable=False)
    captured_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    #: Когда шаблон в последний раз подтверждался живым чтением без
    #: изменений — отличает «не менялось» от «давно не смотрели».
    last_verified_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class SchemaDriftEvent(Base, TimestampMixin):
    """Одно расхождение живого шаблона с сохранённым."""

    __tablename__ = "schema_drift_events"
    __table_args__ = (
        Index("ix_schema_drift_events_form", "form_id", "detected_at"),
        Index("ix_schema_drift_events_status", "review_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    form_id: Mapped[str] = mapped_column(String(32), nullable=False)
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("pyrus_sources.id", ondelete="SET NULL"), nullable=True
    )
    drift_class: Mapped[str] = mapped_column(String(32), nullable=False)
    field_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    field_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    before_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    after_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    detected_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    #: open — увиден и ждёт разбора; mapping_validated — маппинг проверен
    #: человеком; acknowledged — принят как ожидаемый.
    review_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="open"
    )
    #: Пока False, поле не участвует в canonical-фактах и метриках.
    mapping_validated: Mapped[bool] = mapped_column(nullable=False, default=False)
