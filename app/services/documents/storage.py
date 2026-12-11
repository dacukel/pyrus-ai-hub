"""Этап G4, раздел 4: защищённое хранение бинарных тел документов.

НЕ в PostgreSQL JSONB, НЕ в Git, НЕ в публичном static-каталоге Web UI, НЕ в
неочищенном /tmp — отдельный каталог на VM (`document_storage_dir`,
рекомендуется отдельный Docker volume), права 700 на каталог, 600 на файлы.
Все тела шифруются AES-256-GCM через app.services.documents.crypto (ОТДЕЛЬНЫЙ
ключ от payload задач) независимо от чувствительности источника — единый
код-путь проще и безопаснее двух параллельных (plaintext/encrypted).

Адресация по содержимому (sha256): одинаковый бинарник хранится один раз,
даже если на него ссылаются несколько document_sources/задач — дедупликация
на уровне storage_key = f(sha256), а не на уровне отдельных Document-строк
(раздел 4: "one binary stored once, multiple document_sources").

Файл до прохождения scan лежит в quarantine/, после CLEAN — перемещается в
clean/ (раздел 8: "файл непригоден для использования до scan_status=clean").
"""

import os
import shutil
from pathlib import Path

from app.core.config import Settings, get_settings
from app.services.documents.crypto import decrypt_bytes, encrypt_bytes


class DocumentQuotaExceededError(Exception):
    """Хранилище документов заполнено — раздел 8: НЕ удалять существующие
    документы автоматически, только останавливать новые загрузки."""


def _base_dir(settings: Settings) -> Path:
    return Path(settings.document_storage_dir)


def quarantine_dir(settings: Settings | None = None) -> Path:
    return _base_dir(settings or get_settings()) / "quarantine"


def clean_dir(settings: Settings | None = None) -> Path:
    return _base_dir(settings or get_settings()) / "clean"


def ensure_storage_dirs(settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    for d in (quarantine_dir(settings), clean_dir(settings)):
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)


def storage_key_for_sha256(sha256_hex: str) -> str:
    """Двухуровневая раскладка по первым 4 hex-символам (как в git objects) —
    избегает десятков тысяч файлов в одном плоском каталоге."""
    sha256_hex = sha256_hex.lower()
    return f"{sha256_hex[:2]}/{sha256_hex[2:4]}/{sha256_hex}.enc"


def _directory_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def storage_usage_bytes(settings: Settings | None = None) -> int:
    settings = settings or get_settings()
    return _directory_size_bytes(clean_dir(settings))


def quarantine_usage_bytes(settings: Settings | None = None) -> int:
    settings = settings or get_settings()
    return _directory_size_bytes(quarantine_dir(settings))


def check_storage_quota(additional_bytes: int, settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    limit = settings.document_storage_quota_gb * 1024**3
    used = storage_usage_bytes(settings)
    if used + additional_bytes > limit:
        raise DocumentQuotaExceededError(
            f"Квота хранилища документов исчерпана: {used} + {additional_bytes} > {limit} байт"
        )


def check_quarantine_quota(additional_bytes: int, settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    limit = settings.document_quarantine_quota_gb * 1024**3
    used = quarantine_usage_bytes(settings)
    if used + additional_bytes > limit:
        raise DocumentQuotaExceededError(
            f"Квота карантина документов исчерпана: {used} + {additional_bytes} > {limit} байт"
        )


def check_min_free_disk_space(settings: Settings | None = None) -> None:
    """Раздел 5 продолжения G4: живая проверка df -h (не только настроенная
    квота — та может быть устаревшей/неверно настроенной). Проверяет
    файловую систему, на которой физически лежит document_storage_dir."""
    settings = settings or get_settings()
    ensure_storage_dirs(settings)
    usage = shutil.disk_usage(_base_dir(settings))
    min_free_bytes = settings.document_min_free_space_gb * 1024**3
    if usage.free < min_free_bytes:
        raise DocumentQuotaExceededError(
            f"Свободного места на диске недостаточно: {usage.free} < "
            f"{min_free_bytes} байт (DOCUMENT_MIN_FREE_SPACE_GB="
            f"{settings.document_min_free_space_gb})"
        )


def write_to_quarantine(
    sha256_hex: str, plaintext: bytes, settings: Settings | None = None
) -> str:
    """Шифрует и пишет в quarantine/. Возвращает storage_key (относительный путь)."""
    settings = settings or get_settings()
    ensure_storage_dirs(settings)
    check_quarantine_quota(len(plaintext), settings)
    key = storage_key_for_sha256(sha256_hex)
    dest = quarantine_dir(settings) / key
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(dest.parent, 0o700)
    blob = encrypt_bytes(plaintext, settings)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_bytes(blob)
    os.chmod(tmp, 0o600)
    tmp.replace(dest)
    return key


def promote_to_clean(storage_key: str, settings: Settings | None = None) -> None:
    """После CLEAN scan_status — перемещает из quarantine/ в clean/ (тот же
    относительный storage_key, файл остаётся зашифрован тем же ключом)."""
    settings = settings or get_settings()
    src = quarantine_dir(settings) / storage_key
    dest = clean_dir(settings) / storage_key
    if not src.exists():
        if dest.exists():
            return  # уже перенесено (идемпотентность повторного запуска задачи)
        raise FileNotFoundError(f"Файл не найден в карантине: {storage_key}")
    check_storage_quota(src.stat().st_size, settings)
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(dest.parent, 0o700)
    shutil.move(str(src), str(dest))
    os.chmod(dest, 0o600)


def read_decrypted(
    storage_key: str, *, quarantined: bool = False, settings: Settings | None = None
) -> bytes:
    settings = settings or get_settings()
    base = quarantine_dir(settings) if quarantined else clean_dir(settings)
    blob = (base / storage_key).read_bytes()
    return decrypt_bytes(blob, settings)


def delete_from_quarantine(storage_key: str, settings: Settings | None = None) -> None:
    """Только для INFECTED/BLOCKED файлов — не используется для CLEAN
    документов (раздел 8: существующие чистые документы не удаляются
    автоматически)."""
    settings = settings or get_settings()
    path = quarantine_dir(settings) / storage_key
    if path.exists():
        path.unlink()
