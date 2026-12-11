"""GATE E.4C, разделы 9/10/14: выдача файлов по временной подписанной ссылке.

ЗАЧЕМ. До этого XLSX возвращался только как content_base64 внутри ответа
инструмента. Это не канал доставки для человека: владелец видит стену
base64, а не файл, и «выгрузка готова» означало лишь, что байты собраны.

МОДЕЛЬ ДОСТУПА (раздел 10). Токен внутри ссылки И ЕСТЬ предъявляемый
секрет — вариант A: непредсказуемая временная ссылка. Иначе ChatGPT не
смог бы открыть файл, не заставив владельца вводить API-ключ в браузере,
что раздел 10 прямо запрещает. Следствия, принятые сознательно:

  * ссылка живёт минуты, не бессрочно;
  * ссылка одноразовая — повторное скачивание отклоняется;
  * если ключ ВСЁ ЖЕ предъявлен и он чужой — 403: явное несоответствие
    владельца это ошибка, а не «просто скачивание по ссылке»;
  * в БД лежит только SHA-256 токена.

ЧЕГО ЗДЕСЬ НЕТ. Постоянного публичного URL. Пути файловой системы
наружу. Учётных данных в метаданных артефакта.
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import os
import re
import secrets
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.metrics import (
    ARTIFACT_BYTES_STORED,
    ARTIFACT_CREATED_TOTAL,
    ARTIFACT_DOWNLOAD_SUCCESS_TOTAL,
    ARTIFACT_EXPIRED_TOTAL,
    ARTIFACT_MISSING_TOTAL,
    ARTIFACT_PERSISTENCE_FAILED_TOTAL,
    ARTIFACT_READY_TOTAL,
    ARTIFACT_REVOKED_TOTAL,
)
from app.db.models.artifact import ArtifactDownload
from app.db.models.audit import AuditLog

#: Длина токена в байтах до base64url. 32 байта = 256 бит энтропии:
#: перебор ссылки нереалистичен, а сама ссылка ещё и живёт минуты.
_TOKEN_BYTES = 32

_SAFE_FILENAME = re.compile(r"[^A-Za-z0-9._\-Ѐ-ӿ ]+")

# --- статусы артефакта (GATE E.4C.2, раздел 5) ---------------------------
STATUS_CREATING = "CREATING"
STATUS_READY = "READY"
STATUS_DOWNLOADED = "DOWNLOADED"
STATUS_EXPIRED = "EXPIRED"
STATUS_REVOKED = "REVOKED"
STATUS_MISSING = "MISSING"
STATUS_CORRUPT = "CORRUPT"
STATUS_FAILED = "FAILED"
STATUS_DELETED = "DELETED"

STORAGE_SHARED_VOLUME = "shared_volume"


class ArtifactError(RuntimeError):
    """Ошибка выдачи артефакта, о которой можно сказать вызывающему."""


class ArtifactPersistenceError(ArtifactError):
    """Содержимое не удалось сохранить или проверить.

    Отдельный класс, потому что ответ вызывающему принципиально другой:
    ссылку выдавать НЕЛЬЗЯ. Раздел 4 требует, чтобы export_dataset в этом
    случае завершался ARTIFACT_PERSISTENCE_FAILED, а не возвращал
    неработающий URL.
    """


class ArtifactAccessError(ArtifactError):
    """Отказ доступа: причина различима по коду."""

    def __init__(self, code: str, http_status: int) -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status


@dataclass(frozen=True)
class IssuedArtifact:
    artifact_id: str
    token: str
    file_name: str
    content_type: str
    size_bytes: int
    expires_at: datetime.datetime
    download_url: str


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def sanitize_file_name(raw: str, *, fallback: str = "export") -> str:
    """Имя файла без управляющих символов, путей и инъекций заголовка.

    Отдельная функция, потому что имя попадает в HTTP-заголовок
    Content-Disposition: перевод строки в нём — это внедрение заголовка,
    а «../» — попытка выйти из каталога.
    """
    value = unicodedata.normalize("NFC", raw or "")
    # Отсекаем всё до последнего разделителя пути: и POSIX, и Windows.
    value = value.replace("\\", "/").split("/")[-1]
    value = _SAFE_FILENAME.sub("_", value).strip(" ._")
    if not value:
        return fallback
    return value[:120]


def _storage_dir() -> Path:
    settings = get_settings()
    path = Path(settings.artifact_storage_dir)
    path.mkdir(parents=True, exist_ok=True)
    # Каталог может принадлежать другому пользователю в контейнере —
    # права уже выставлены при сборке образа, это не повод падать.
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)
    return path


def _fsync_dir(directory: Path) -> None:
    """fsync каталога: без него запись имени файла может пережить сбой не
    полностью, и после рестарта появится метаданная без содержимого."""
    fd = None
    try:
        fd = os.open(str(directory), os.O_RDONLY)
        os.fsync(fd)
    except OSError:
        pass
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)


def _resolve_storage_path(storage_name: str) -> Path:
    """Путь внутри каталога артефактов, с защитой от выхода за его пределы.

    Проверяется РЕЗУЛЬТАТ разрешения, а не входная строка: сравнивать
    подстроки («нет ли ..») ненадёжно, а resolve() даёт настоящий путь
    после раскрытия ссылок и относительных сегментов.
    """
    root = _storage_dir().resolve()
    candidate = (root / storage_name).resolve()
    if candidate != root and root not in candidate.parents:
        raise ArtifactAccessError("PATH_TRAVERSAL_DENIED", 403)
    return candidate


def create_artifact(
    db: Session,
    *,
    content: bytes,
    file_name: str,
    content_type: str,
    owner_identity: str,
    owner_key_id: int | None,
    purpose: str,
    details: dict[str, Any] | None = None,
    ttl_minutes: int | None = None,
    one_time: bool = True,
) -> IssuedArtifact:
    """Сохраняет файл и выдаёт одноразовую подписанную ссылку."""
    settings = get_settings()
    max_bytes = settings.artifact_max_size_mb * 1024 * 1024
    if len(content) > max_bytes:
        raise ArtifactError(
            f"артефакт {len(content)} байт превышает предел "
            f"{settings.artifact_max_size_mb} МБ"
        )
    if not content:
        raise ArtifactError("артефакт пуст — нечего отдавать")

    ttl = ttl_minutes if ttl_minutes is not None else settings.artifact_ttl_minutes
    ttl = max(10, min(30, int(ttl)))

    artifact_id = secrets.token_hex(16)
    token = secrets.token_urlsafe(_TOKEN_BYTES)
    safe_name = sanitize_file_name(file_name)
    storage_name = f"{artifact_id}.bin"

    # GATE E.4C.2, раздел 4: запись атомарна и ПРОВЕРЕНА до выдачи ссылки.
    #
    # Прежняя версия делала path.write_bytes() и сразу возвращала URL. Файл
    # при этом мог оказаться недоступен читателю (у mcp_v2 не было общего
    # тома), а владелец получал рабочий токен и ARTIFACT_CONTENT_MISSING.
    # Теперь: временный файл -> flush -> fsync -> размер и хэш -> атомарный
    # rename -> ЧТЕНИЕ обратно -> и только потом метаданные и токен.
    digest = hashlib.sha256(content).hexdigest()
    path = _resolve_storage_path(storage_name)
    tmp_path = _resolve_storage_path(f".{artifact_id}.tmp")
    try:
        with open(tmp_path, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        with contextlib.suppress(OSError):
            os.chmod(tmp_path, 0o600)
        # rename в пределах одного каталога атомарен: читатель никогда не
        # увидит файл half-written под финальным именем.
        os.replace(tmp_path, path)
        _fsync_dir(path.parent)

        written = path.read_bytes()
        if len(written) != len(content):
            raise ArtifactPersistenceError(
                f"размер записанного не совпал: {len(written)} != {len(content)}"
            )
        if hashlib.sha256(written).hexdigest() != digest:
            raise ArtifactPersistenceError("SHA-256 записанного не совпал с исходным")
    except ArtifactPersistenceError:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        ARTIFACT_PERSISTENCE_FAILED_TOTAL.labels(reason="verification").inc()
        raise
    except OSError as exc:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        ARTIFACT_PERSISTENCE_FAILED_TOTAL.labels(reason=type(exc).__name__).inc()
        raise ArtifactPersistenceError(f"не удалось сохранить артефакт: {exc}") from exc

    created = _now()
    expires = created + datetime.timedelta(minutes=ttl)
    row = ArtifactDownload(
        artifact_id=artifact_id,
        token_hash=token_hash(token),
        owner_key_id=owner_key_id,
        owner_identity=owner_identity,
        purpose=purpose,
        file_name=safe_name,
        content_type=content_type,
        size_bytes=len(content),
        storage_name=storage_name,
        one_time=one_time,
        download_count=0,
        max_downloads=1 if one_time else 0,
        created_at=created,
        expires_at=expires,
        details_json=details or {},
        # Статус ставится READY только здесь — после того, как файл записан,
        # синхронизирован и ПРОЧИТАН обратно с совпавшим хэшем.
        status=STATUS_READY,
        ready_at=created,
        storage_backend=STORAGE_SHARED_VOLUME,
        sha256=digest,
        query_hash=(details or {}).get("query_hash"),
        task_ids_hash=(details or {}).get("task_ids_hash"),
    )
    db.add(row)
    db.add(
        AuditLog(
            actor=owner_identity,
            action="artifact_issued",
            entity_type="artifact",
            entity_id=artifact_id,
            details_json={
                "purpose": purpose,
                "file_name": safe_name,
                "content_type": content_type,
                "size_bytes": len(content),
                "expires_at": expires.isoformat(),
                "one_time": one_time,
                "owner_key_id": owner_key_id,
            },
            created_at=created,
        )
    )
    db.flush()
    ARTIFACT_CREATED_TOTAL.labels(purpose=purpose).inc()
    ARTIFACT_READY_TOTAL.labels(purpose=purpose).inc()
    ARTIFACT_BYTES_STORED.inc(len(content))

    # GATE E.4C.3, раздел 12: сначала ПУБЛИЧНЫЙ адрес. app_base_url
    # остаётся запасным вариантом только для окружений, где публичный
    # шлюз не настроен вовсе (тесты, локальная разработка). In production,
    # set public_artifact_base_url explicitly.
    base = (
        settings.public_artifact_base_url or settings.app_base_url or ""
    ).rstrip("/")
    url = f"{base}/artifacts/{token}" if base else f"/artifacts/{token}"
    return IssuedArtifact(
        artifact_id=artifact_id,
        token=token,
        file_name=safe_name,
        content_type=content_type,
        size_bytes=len(content),
        expires_at=expires,
        download_url=url,
    )


def resolve_for_download(
    db: Session, token: str, *, presented_key_id: int | None = None
) -> tuple[ArtifactDownload, bytes]:
    """Проверяет токен и возвращает запись вместе с содержимым.

    GATE E.4C.2, раздел 6. Порядок проверок задан жёстко: срок -> отзыв ->
    статус -> лимит скачиваний -> владелец -> СОДЕРЖИМОЕ. Токен считается
    израсходованным только ПОСЛЕ успешного открытия и сверки файла
    (mark_downloaded вызывается отдельно) — неудачная попытка не должна
    сжигать одноразовую ссылку. Именно так владелец, получивший
    ARTIFACT_CONTENT_MISSING, сохранил возможность скачать файл повторно,
    если содержимое восстановится.
    """
    if not token or len(token) < 20:
        raise ArtifactAccessError("ARTIFACT_TOKEN_INVALID", 404)

    row = db.execute(
        select(ArtifactDownload).where(ArtifactDownload.token_hash == token_hash(token))
    ).scalar_one_or_none()
    if row is None:
        raise ArtifactAccessError("ARTIFACT_NOT_FOUND", 404)

    if row.revoked_at is not None:
        raise ArtifactAccessError("ARTIFACT_REVOKED", 410)
    if row.expires_at <= _now():
        raise ArtifactAccessError("ARTIFACT_EXPIRED", 410)
    if row.status not in (STATUS_READY, STATUS_DOWNLOADED):
        # Раздел 5: ссылка действительна только для готового артефакта.
        raise ArtifactAccessError(f"ARTIFACT_NOT_READY_{row.status}", 409)
    if row.max_downloads and row.download_count >= row.max_downloads:
        raise ArtifactAccessError("ARTIFACT_ALREADY_DOWNLOADED", 410)
    # Ключ предъявлять НЕ обязательно (раздел 10 E.4C, вариант A), но если
    # предъявлен чужой — это несоответствие владельца, а не анонимное
    # скачивание по ссылке.
    if (
        presented_key_id is not None
        and row.owner_key_id is not None
        and int(presented_key_id) != int(row.owner_key_id)
    ):
        raise ArtifactAccessError("ARTIFACT_OWNER_MISMATCH", 403)

    path = _resolve_storage_path(row.storage_name)
    if not path.exists():
        # Содержимое пропало — фиксируем это в самой записи, иначе следующий
        # диагност снова начнёт с догадок.
        _mark_broken(db, row, STATUS_MISSING, "ARTIFACT_CONTENT_MISSING")
        raise ArtifactAccessError("ARTIFACT_CONTENT_MISSING", 410)

    content = path.read_bytes()
    if row.sha256 and hashlib.sha256(content).hexdigest() != row.sha256:
        _mark_broken(db, row, STATUS_CORRUPT, "ARTIFACT_CONTENT_CORRUPT")
        raise ArtifactAccessError("ARTIFACT_CONTENT_CORRUPT", 410)
    if row.size_bytes and len(content) != row.size_bytes:
        _mark_broken(db, row, STATUS_CORRUPT, "ARTIFACT_SIZE_MISMATCH")
        raise ArtifactAccessError("ARTIFACT_CONTENT_CORRUPT", 410)

    return row, content


def _mark_broken(db: Session, row: ArtifactDownload, status: str, reason: str) -> None:
    """Фиксирует утрату/порчу содержимого. Скачивание НЕ засчитывается."""
    row.status = status
    row.reason_code = reason
    row.last_error = reason
    ARTIFACT_MISSING_TOTAL.labels(reason=reason).inc()
    db.add(
        AuditLog(
            actor=row.owner_identity,
            action="artifact_content_unavailable",
            entity_type="artifact",
            entity_id=row.artifact_id,
            details_json={
                "reason": reason,
                "status": status,
                "storage_backend": row.storage_backend,
                "size_bytes": row.size_bytes,
                # download_count намеренно НЕ увеличивается: неудачная
                # попытка не расходует одноразовую ссылку.
                "download_count": row.download_count,
            },
            created_at=_now(),
        )
    )
    with contextlib.suppress(Exception):
        db.commit()


def mark_downloaded(db: Session, row: ArtifactDownload, *, ip_hash: str | None = None) -> None:
    """Засчитывает СОСТОЯВШЕЕСЯ скачивание.

    GATE E.4C.2, раздел 7: содержимое здесь БОЛЬШЕ НЕ УДАЛЯЕТСЯ. Раньше
    файл стирался сразу после первого запроса — а первым запросом вполне
    может оказаться предпросмотр ссылки браузером или сканером
    безопасности, и тогда владелец, кликнув, получал пустоту. Удаление
    выполняет только уборщик по истечении TTL.
    """
    now = _now()
    row.download_count += 1
    row.downloaded_at = now
    row.status = STATUS_DOWNLOADED
    ARTIFACT_DOWNLOAD_SUCCESS_TOTAL.inc()
    db.add(
        AuditLog(
            actor=row.owner_identity,
            action="artifact_downloaded",
            entity_type="artifact",
            entity_id=row.artifact_id,
            details_json={
                "file_name": row.file_name,
                "size_bytes": row.size_bytes,
                "download_count": row.download_count,
                "max_downloads": row.max_downloads,
            },
            ip_address=ip_hash,
            created_at=now,
        )
    )


def _delete_content(row: ArtifactDownload) -> None:
    try:
        path = _resolve_storage_path(row.storage_name)
        if path.exists():
            path.unlink()
    except (OSError, ArtifactAccessError):
        # Не удалось удалить — не повод рушить скачивание; файл всё равно
        # станет недоступен по истечении срока.
        pass


def revoke(db: Session, artifact_id: str, *, actor: str) -> bool:
    row = db.execute(
        select(ArtifactDownload).where(ArtifactDownload.artifact_id == artifact_id)
    ).scalar_one_or_none()
    if row is None or row.revoked_at is not None:
        return False
    now = _now()
    row.revoked_at = now
    row.status = STATUS_REVOKED
    ARTIFACT_REVOKED_TOTAL.inc()
    _delete_content(row)
    db.add(
        AuditLog(
            actor=actor,
            action="artifact_revoked",
            entity_type="artifact",
            entity_id=artifact_id,
            details_json={"file_name": row.file_name},
            created_at=now,
        )
    )
    return True


def purge_expired(db: Session, *, older_than_minutes: int = 0) -> dict[str, int]:
    """Уборка просроченных артефактов (GATE E.4C.2, раздел 14).

    Идемпотентна: повторный прогон ничего не портит и ничего не удаляет
    заново. READY до истечения TTL не трогает — именно поэтому удаление
    убрано из пути скачивания.
    """
    cutoff = _now() - datetime.timedelta(minutes=older_than_minutes)
    rows = db.execute(
        select(ArtifactDownload).where(
            ArtifactDownload.expires_at < cutoff,
            ArtifactDownload.deleted_at.is_(None),
        )
    ).scalars().all()

    stats = {"examined": len(rows), "content_removed": 0, "marked_expired": 0}
    for row in rows:
        try:
            path = _resolve_storage_path(row.storage_name)
        except ArtifactAccessError:
            continue
        if path.exists():
            with contextlib.suppress(OSError):
                path.unlink()
                stats["content_removed"] += 1
                ARTIFACT_EXPIRED_TOTAL.inc()
        row.deleted_at = _now()
        if row.status not in (STATUS_REVOKED, STATUS_MISSING, STATUS_CORRUPT):
            row.status = STATUS_EXPIRED
        stats["marked_expired"] += 1
    return stats


def reconcile_storage(db: Session) -> dict[str, list[str]]:
    """Сверка «метаданные <-> файлы» (раздел 14).

    Находит обе асимметрии: запись без содержимого и файл-сироту без
    записи. Ни то, ни другое не должно оставаться незамеченным — именно
    первая асимметрия и была причиной ARTIFACT_CONTENT_MISSING.
    """
    result: dict[str, list[str]] = {"metadata_without_content": [], "orphan_files": []}
    known: set[str] = set()
    rows = db.execute(
        select(ArtifactDownload).where(ArtifactDownload.deleted_at.is_(None))
    ).scalars().all()
    for row in rows:
        known.add(row.storage_name)
        try:
            path = _resolve_storage_path(row.storage_name)
        except ArtifactAccessError:
            continue
        if row.status == STATUS_READY and not path.exists():
            result["metadata_without_content"].append(row.artifact_id)
            row.status = STATUS_MISSING
            row.reason_code = "ARTIFACT_CONTENT_MISSING"

    directory = _storage_dir()
    for entry in directory.iterdir():
        if entry.is_file() and entry.name not in known and not entry.name.startswith("."):
            result["orphan_files"].append(entry.name)
    return result


def content_disposition(file_name: str) -> str:
    """Заголовок с UTF-8 именем по RFC 5987.

    ASCII-запасное имя обязательно: клиенты, не понимающие filename*,
    иначе получат имя вида «=?utf-8?B?…» или вовсе пустое.
    """
    safe = sanitize_file_name(file_name)
    ascii_name = safe.encode("ascii", "replace").decode("ascii").replace("?", "_")
    quoted = "".join(
        f"%{b:02X}" for b in safe.encode("utf-8")
    )
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quoted}"
