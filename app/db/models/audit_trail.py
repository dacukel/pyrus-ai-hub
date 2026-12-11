"""Sprint 1, разделы 7–8: неизменяемый журнал изменений задачи.

ЗАЧЕМ ОТДЕЛЬНАЯ ТАБЛИЦА. Хронология согласований строилась живым запросом
к комментариям и этого хватало, пока вопрос звучал «кто и когда». Вопрос
владельца в сценарии 27 другой: «что было и что стало». Ответ на него
нельзя пересчитать из текущего состояния — прежнее значение существует
только в момент изменения, и если его не записать, оно исчезает навсегда.

ПОЧЕМУ ДВЕ ТАБЛИЦЫ. События говорят, ЧТО изменилось. Снимок говорит, КАКОЙ
задача была целиком. Событий достаточно, чтобы восстановить предыдущее
значение поля, менявшегося дважды; для первого изменения нужен снимок —
иначе прежнее значение честно неизвестно, и выдумывать его запрещено.
"""

from __future__ import annotations

import datetime

from sqlalchemy import (
    BigInteger,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin


class TaskAuditEvent(Base, TimestampMixin):
    """Одно доказанное изменение задачи."""

    __tablename__ = "task_audit_events"
    __table_args__ = (
        # Событие идентифицируется задачей, комментарием и полем: один
        # комментарий Pyrus может менять несколько полей сразу, и каждое
        # изменение обязано быть отдельной строкой.
        UniqueConstraint("task_id", "source_comment_id", "event_type",
                         "field_id", name="uq_task_audit_event"),
        Index("ix_task_audit_events_task", "task_id", "event_at"),
        Index("ix_task_audit_events_type", "event_type", "event_at"),
        Index("ix_task_audit_events_field", "task_id", "field_id", "event_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    task_id: Mapped[int] = mapped_column(Integer, nullable=False)
    pyrus_task_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    event_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False)

    actor_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    actor_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    actor_role: Mapped[str | None] = mapped_column(String(128), nullable=True)

    event_type: Mapped[str] = mapped_column(String(48), nullable=False)

    field_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    field_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    old_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Разделены сознательно: null в old_value означает «не знаем», а не
    #: «было пусто». Без этого флага два разных факта выглядят одинаково.
    old_value_available: Mapped[bool] = mapped_column(nullable=False, default=False)
    new_value_available: Mapped[bool] = mapped_column(nullable=False, default=False)

    step_before: Mapped[int | None] = mapped_column(Integer, nullable=True)
    step_after: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status_before: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status_after: Mapped[str | None] = mapped_column(String(64), nullable=True)
    approval_before: Mapped[str | None] = mapped_column(String(64), nullable=True)
    approval_after: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # id комментария Pyrus выходит за пределы INTEGER: живое значение
    # 7000000001 при пределе 7000000001. Тип здесь — свойство данных.
    source_comment_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    source_event_type: Mapped[str | None] = mapped_column(String(48), nullable=True)
    payload_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    provenance: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[str | None] = mapped_column(String(16), nullable=True)
    reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)


class TaskFieldSnapshot(Base, TimestampMixin):
    """Состояние задачи на момент времени — основа будущих diff.

    Историю снимками не восстановить: они начинаются с момента внедрения.
    Поэтому покрытие прошлого и будущего показывается раздельно, и снимок
    никогда не выдаётся за доказательство прежнего значения задним числом.
    """

    __tablename__ = "task_field_snapshots"
    __table_args__ = (
        UniqueConstraint("task_id", "raw_hash", name="uq_task_snapshot_hash"),
        Index("ix_task_field_snapshots_task", "task_id", "captured_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    snapshot_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    task_id: Mapped[int] = mapped_column(Integer, nullable=False)
    pyrus_task_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    captured_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False)
    source_modified_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    raw_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    typed_field_values: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    attachments: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    route_state: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    payment_facts: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
