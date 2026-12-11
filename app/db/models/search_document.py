import datetime

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class TaskSearchDocument(Base):
    """Один документ полнотекстового поиска на задачу (не embeddings — см.
    docs/ARCHITECTURE.md, Этап E: search_chunks зарезервирована под будущие
    embeddings Этапа F и не подходит под одну FTS-запись на задачу).

    Денормализованные поля (source_id/form_id/даты/request_type/...) не
    являются источником истины — источник истины: pyrus_tasks, analysis_results.
    Документ пересобирается services.search_index.reindex_task() при
    изменении задачи/комментариев/результата анализа.
    """

    __tablename__ = "task_search_documents"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("pyrus_tasks.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    pyrus_task_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    primary_source_id: Mapped[int | None] = mapped_column(
        ForeignKey("pyrus_sources.id", ondelete="SET NULL"), nullable=True, index=True
    )
    form_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    create_date: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_modified_date: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    current_step: Mapped[int | None] = mapped_column(Integer, nullable=True)

    title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    text_content: Mapped[str] = mapped_column(Text, nullable=False, default="")

    has_analysis: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    analysis_job_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    analysis_is_stale: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    request_type: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    category: Mapped[str | None] = mapped_column(String(255), nullable=True)
    priority: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    status: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    risk_flags: Mapped[list[str]] = mapped_column(ARRAY(String(32)), default=list, nullable=False)
    data_sufficient: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)

    search_vector: Mapped[str | None] = mapped_column(TSVECTOR, nullable=True)

    indexed_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
