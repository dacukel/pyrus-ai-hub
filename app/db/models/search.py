import datetime

from sqlalchemy import ARRAY, DateTime, Enum, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.enums import ChunkType


class SearchChunk(Base):
    __tablename__ = "search_chunks"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("pyrus_tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    chunk_type: Mapped[ChunkType] = mapped_column(
        Enum(ChunkType, name="chunk_type", native_enum=False), nullable=False
    )
    source_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer), default=list, nullable=False)
    text_redacted: Mapped[str] = mapped_column(Text, nullable=False)
    # Хранение embedding как ARRAY(REAL) — временное решение Этапа A.
    # pgvector будет подключён на Этапе F вместе с ENABLE_EMBEDDINGS.
    embedding: Mapped[list[float] | None] = mapped_column(ARRAY(Float), nullable=True)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
