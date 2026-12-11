"""GATE E.4C, раздел 9: учёт выгружаемых артефактов и подписанных ссылок.

Хранится ХЭШ токена, не сам токен. Утечка дампа таблицы не должна давать
возможность скачать файл — ровно та же причина, по которой не хранятся
пароли: строка в БД не должна быть предъявляемым секретом.
"""

import datetime

from sqlalchemy import Boolean, DateTime, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ArtifactDownload(Base):
    """Один сгенерированный файл и его временная ссылка."""

    __tablename__ = "artifact_downloads"

    id: Mapped[int] = mapped_column(primary_key=True)
    #: Публичный идентификатор артефакта (не последовательный).
    artifact_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    #: SHA-256 от токена ссылки. Сам токен не хранится нигде.
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)

    #: Кому принадлежит артефакт. Для MCP — integration_api_keys.id.
    owner_key_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    owner_identity: Mapped[str] = mapped_column(String(255), nullable=False)

    purpose: Mapped[str] = mapped_column(String(64), nullable=False)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(128), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    #: Имя файла внутри каталога артефактов. НЕ полный путь: наружу путь
    #: файловой системы не отдаётся, а хранить его целиком незачем.
    storage_name: Mapped[str] = mapped_column(String(255), nullable=False)

    one_time: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    download_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # --- GATE E.4C.2, раздел 5 -------------------------------------------
    #
    # Живой дефект: ссылка выдавалась ДО того, как содержимое становилось
    # доступным читателю. Метаданные лежат в общей БД, а файл оставался в
    # контейнере-писателе — владелец получал рабочий токен и
    # ARTIFACT_CONTENT_MISSING. Поэтому у артефакта появился явный статус:
    # ссылку разрешено отдавать ТОЛЬКО в состоянии READY.
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="CREATING")
    #: Где лежит содержимое. Сейчас общий Docker volume; поле существует,
    #: чтобы смена бэкенда не требовала гадать по формату storage_key.
    storage_backend: Mapped[str] = mapped_column(String(32), nullable=False, default="shared_volume")
    #: SHA-256 записанного файла. Считается ПОСЛЕ fsync и сверяется при
    #: выдаче: несовпадение означает повреждение, а не просто «нет файла».
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ready_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    deleted_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    max_downloads: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    last_error: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: Отпечатки выборки — чтобы артефакт можно было сопоставить с реестром
    #: без разбора details_json.
    query_hash: Mapped[str | None] = mapped_column(String(32), nullable=True)
    task_ids_hash: Mapped[str | None] = mapped_column(String(32), nullable=True)

    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    downloaded_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    revoked_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    #: Метаданные выгрузки (query_hash, row_count, фильтры). Секретов тут
    #: быть не должно — содержимое возвращается владельцу в ответе.
    details_json: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
