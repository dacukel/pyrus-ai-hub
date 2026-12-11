"""Этап G4: storage.py — карантин/clean, дедупликация по sha256, квоты.
Использует tmp_path (pytest) — НЕ трогает реальный document_storage_dir VM."""

import base64
import hashlib
import os
from pathlib import Path

import pytest

from app.core.config import Settings
from app.services.documents import storage


def _b64_key() -> str:
    return base64.b64encode(os.urandom(32)).decode()


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    base: dict[str, object] = {
        "_env_file": None,
        "pyrus_auth_url": "https://accounts.pyrus.test/api/v4/auth",
        "pyrus_login": "bot@example.com",
        "pyrus_security_key": "secret",
        "document_encryption_key": _b64_key(),
        "document_storage_dir": str(tmp_path / "documents"),
        "document_storage_quota_gb": 1,
        "document_quarantine_quota_gb": 1,
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def test_write_quarantine_then_promote_and_read_back(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    data = b"plain content of a fake document"
    sha256 = hashlib.sha256(data).hexdigest()

    key = storage.write_to_quarantine(sha256, data, settings)
    assert storage.read_decrypted(key, quarantined=True, settings=settings) == data

    storage.promote_to_clean(key, settings)
    assert storage.read_decrypted(key, quarantined=False, settings=settings) == data
    assert not (storage.quarantine_dir(settings) / key).exists()


def test_storage_key_deterministic_by_content(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    data = b"identical binary content"
    sha256 = hashlib.sha256(data).hexdigest()
    key1 = storage.write_to_quarantine(sha256, data, settings)
    key2 = storage.storage_key_for_sha256(sha256)
    assert key1 == key2


def test_files_on_disk_are_encrypted_not_plaintext(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    data = b"sensitive contract text that must never appear on disk in plaintext"
    sha256 = hashlib.sha256(data).hexdigest()
    key = storage.write_to_quarantine(sha256, data, settings)
    raw_bytes_on_disk = (storage.quarantine_dir(settings) / key).read_bytes()
    assert data not in raw_bytes_on_disk


def test_quarantine_quota_exceeded_raises(tmp_path: Path) -> None:
    settings = _settings(tmp_path, document_quarantine_quota_gb=1)
    # Квота считается в GB — переопределяем на побайтовую проверку напрямую.
    with pytest.raises(storage.DocumentQuotaExceededError):
        storage.check_quarantine_quota(2 * 1024**3, settings)


def test_promote_missing_file_raises(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    with pytest.raises(FileNotFoundError):
        storage.promote_to_clean("ab/cd/nonexistent.enc", settings)


def test_promote_is_idempotent_if_already_clean(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    data = b"idempotency check content"
    sha256 = hashlib.sha256(data).hexdigest()
    key = storage.write_to_quarantine(sha256, data, settings)
    storage.promote_to_clean(key, settings)
    storage.promote_to_clean(key, settings)  # второй вызов не должен падать
    assert storage.read_decrypted(key, quarantined=False, settings=settings) == data
