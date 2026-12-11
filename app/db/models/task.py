import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin


class PyrusTask(Base, TimestampMixin):
    __tablename__ = "pyrus_tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    pyrus_task_id: Mapped[int] = mapped_column(
        BigInteger, unique=True, index=True, nullable=False
    )
    form_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    create_date: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_modified_date: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    close_date: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Этап G3, раздел G3B-7: соответствует полю Pyrus "due" (единственное
    # поле дедлайна на верхнем уровне task detail, подтверждено live-тестом
    # 2026-08-23 — форма "Согласование текущих затрат", задача 7000000001).
    due_date: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    current_step: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Автор задачи вынесен из payload отдельными колонками (миграция
    # b7e2f91a4c05): у redacted-источников он есть только внутри
    # зашифрованного сырого payload, и фильтровать по нему запросом
    # было невозможно.
    author_id: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True, index=True
    )
    author_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    normalized_payload: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    encrypted_raw_payload: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    first_seen_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    last_seen_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    # Раздел G3B-7: это фактическое Pyrus is_closed (не AI-статус — тот
    # хранится отдельно в TaskSearchDocument.status из AnalysisResult).
    # Pyrus API не предоставляет отдельный "is_archived" флаг на task detail
    # (подтверждено — раздел G3B-7 явно запрещает выдумывать отсутствующие
    # значения); include_archived в register управляет только видимостью
    # закрытых задач в выдаче, а не отдельным атрибутом самой задачи. Поэтому
    # is_archived здесь синонимичен is_closed — см.
    # app/services/task_status.py::compute_task_status для канонических имён
    # pyrus_is_closed/pyrus_is_archived (оба читают это же значение).
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_deleted_or_inaccessible: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )


class PyrusTaskSource(Base):
    __tablename__ = "pyrus_task_sources"
    __table_args__ = (UniqueConstraint("task_id", "source_id", name="uq_task_source"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("pyrus_tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_id: Mapped[int] = mapped_column(
        ForeignKey("pyrus_sources.id", ondelete="CASCADE"), nullable=False, index=True
    )


class PyrusTaskVersion(Base):
    __tablename__ = "pyrus_task_versions"
    __table_args__ = (
        UniqueConstraint(
            "task_id", "last_modified_date", "content_hash", name="uq_task_version"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("pyrus_tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    last_modified_date: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    normalized_payload: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class PyrusComment(Base):
    __tablename__ = "pyrus_comments"
    __table_args__ = (
        UniqueConstraint("task_id", "pyrus_comment_id", name="uq_task_comment"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    pyrus_comment_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("pyrus_tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    create_date: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    author_ref: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    text_redacted: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Этап G3, раздел G3B-1: для restricted/highly_restricted источников
    # оригинальный текст комментария хранится ТОЛЬКО здесь (AES-256-GCM),
    # text_redacted остаётся NULL. Для confidential — ни то ни другое (текст
    # не сохраняется вообще, только структура/событие).
    encrypted_text: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # GATE C, раздел 5: структурная деталь события (не текст комментария —
    # тот же принцип, что author_ref уже хранится в открытом виде вне
    # зависимости от sensitivity источника). Для event_type=approval:
    # {"approval_choice": "approved"|"rejected"|...} — сырое значение
    # Pyrus, без придумывания дополнительной классификации. Для
    # event_type=reassignment: {"reassigned_to": {id/first_name/last_name/
    # email}} — person-объект, кому переназначена задача (раньше терялся:
    # использовался только для классификации event_type, значение никуда
    # не сохранялось). Прочие event_type — NULL, не выдумываем структуру
    # для типов, где реального сигнала нет.
    #
    # none_as_null=True: известная особенность SQLAlchemy JSONB — Python
    # None, переданный ЯВНО (а не просто пропущенный аргумент), по
    # умолчанию сериализуется в JSON-скаляр null, а не SQL NULL. .is_(None)
    # генерирует "IS NULL" в SQL и не находит такие строки — найдено живым
    # тестом backfill (запрос "task_id IN (...) AND event_detail IS NULL"
    # не находил только что вставленную строку с event_detail=None, хотя
    # 356961 старых строк, где event_detail вообще не передавался в
    # конструктор, матчились верно). none_as_null=True делает оба пути
    # эквивалентными — Python None всегда означает SQL NULL для этой колонки.
    event_detail: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
