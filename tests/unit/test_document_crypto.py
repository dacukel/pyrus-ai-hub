"""Этап G4: encryption roundtrip для документного ключа — ОТДЕЛЬНОГО от
app/services/crypto.py (payload задач). Копирует паттерн test_crypto.py."""

import base64
import os

import pytest

from app.core.config import Settings
from app.services.documents import crypto as document_crypto


def _b64_key(seed: bytes = b"") -> str:
    raw = (seed + os.urandom(32))[:32]
    return base64.b64encode(raw).decode()


def _settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "_env_file": None,
        "pyrus_auth_url": "https://accounts.pyrus.test/api/v4/auth",
        "pyrus_login": "bot@example.com",
        "pyrus_security_key": "secret",
        "document_encryption_key": "",
        "document_encryption_key_version": 1,
        "document_encryption_previous_keys": "",
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def test_document_encryption_configured_false_without_key() -> None:
    assert document_crypto.document_encryption_configured(_settings()) is False


def test_document_encryption_configured_true_with_key() -> None:
    assert document_crypto.document_encryption_configured(_settings(document_encryption_key=_b64_key())) is True


def test_encrypt_decrypt_roundtrip() -> None:
    settings = _settings(document_encryption_key=_b64_key())
    data = b"\x00\x01binary document bytes\xff\xfe"
    blob = document_crypto.encrypt_bytes(data, settings)
    assert blob != data
    assert document_crypto.decrypt_bytes(blob, settings) == data


def test_decrypt_wrong_key_raises() -> None:
    key_a = _settings(document_encryption_key=_b64_key(b"a"))
    key_b = _settings(document_encryption_key=_b64_key(b"b"))
    blob = document_crypto.encrypt_bytes(b"secret bytes", key_a)
    with pytest.raises(document_crypto.DocumentEncryptionKeyError):
        document_crypto.decrypt_bytes(blob, key_b)


def test_rotation_old_version_still_decryptable() -> None:
    old_key = _b64_key(b"old")
    new_key = _b64_key(b"new")
    settings_v1 = _settings(document_encryption_key=old_key, document_encryption_key_version=1)
    blob = document_crypto.encrypt_bytes(b"payload under v1", settings_v1)

    settings_v2 = _settings(
        document_encryption_key=new_key,
        document_encryption_key_version=2,
        document_encryption_previous_keys=f'{{"1": "{old_key}"}}',
    )
    assert document_crypto.decrypt_bytes(blob, settings_v2) == b"payload under v1"


def test_document_key_never_appears_in_settings_repr() -> None:
    settings = _settings(document_encryption_key=_b64_key())
    assert "***MASKED***" in repr(settings)
    assert settings.document_encryption_key not in repr(settings)
