"""Этап G3, раздел 4/19: encryption roundtrip, версии ключей, ротация,
обнаружение повреждения (AEAD tag)."""

import base64
import os

import pytest

from app.core.config import Settings
from app.services import crypto


def _b64_key(seed: bytes = b"") -> str:
    raw = (seed + os.urandom(32))[:32]
    return base64.b64encode(raw).decode()


def _settings(**overrides: object) -> Settings:
    # raw_payload_encryption_* явно обнуляются по умолчанию: Settings() читает
    # реальные переменные окружения процесса (docker env_file: .env), поэтому
    # "пустой" объект в контейнере с реально настроенным ключом иначе унаследует
    # боевой ключ — тест перестаёт быть изолированным.
    base: dict[str, object] = {
        "_env_file": None,
        "pyrus_auth_url": "https://accounts.pyrus.test/api/v4/auth",
        "pyrus_login": "bot@example.com",
        "pyrus_security_key": "secret",
        "raw_payload_encryption_key": "",
        "raw_payload_encryption_key_version": 1,
        "raw_payload_encryption_previous_keys": "",
        "store_raw_pyrus_payload": False,
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def _with_settings(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    monkeypatch.setattr(crypto, "get_settings", lambda: settings)


def test_encryption_configured_false_without_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_settings(monkeypatch, _settings())
    assert crypto.encryption_configured() is False


def test_encryption_configured_false_without_global_flag_even_with_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # store_raw_pyrus_payload — явный глобальный выключатель (раздел 4):
    # наличия одного лишь ключа недостаточно.
    settings = _settings(raw_payload_encryption_key=_b64_key(), store_raw_pyrus_payload=False)
    _with_settings(monkeypatch, settings)
    assert crypto.encryption_configured() is False


def test_encryption_configured_true_with_flag_and_key(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(raw_payload_encryption_key=_b64_key(), store_raw_pyrus_payload=True)
    _with_settings(monkeypatch, settings)
    assert crypto.encryption_configured() is True


def test_encrypt_requires_configured_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_settings(monkeypatch, _settings())
    with pytest.raises(crypto.EncryptionKeyError):
        crypto.encrypt_payload({"a": 1})


def test_encrypt_decrypt_roundtrip(monkeypatch: pytest.MonkeyPatch) -> None:
    key = _b64_key()
    settings = _settings(
        raw_payload_encryption_key=key,
        raw_payload_encryption_key_version=1,
        store_raw_pyrus_payload=True,
    )
    _with_settings(monkeypatch, settings)
    assert crypto.encryption_configured() is True

    data = {"id": 42, "fields": [{"name": "ИНН", "value": "7000000001"}], "unicode": "проверка"}
    blob = crypto.encrypt_payload(data)
    assert isinstance(blob, bytes)
    assert blob[0] == 1  # key version в конверте

    decrypted = crypto.decrypt_payload(blob)
    assert decrypted == data


def test_ciphertext_does_not_contain_plaintext_values(monkeypatch: pytest.MonkeyPatch) -> None:
    key = _b64_key()
    settings = _settings(raw_payload_encryption_key=key, raw_payload_encryption_key_version=1)
    _with_settings(monkeypatch, settings)

    secret_value = "БАНКОВСКИЙ_СЧЕТ_7000000001"
    blob = crypto.encrypt_payload({"value": secret_value})
    assert secret_value.encode() not in blob


def test_tampered_ciphertext_fails_to_decrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    key = _b64_key()
    settings = _settings(raw_payload_encryption_key=key, raw_payload_encryption_key_version=1)
    _with_settings(monkeypatch, settings)

    blob = bytearray(crypto.encrypt_payload({"a": 1}))
    blob[-1] ^= 0xFF  # портим последний байт GCM tag
    with pytest.raises(Exception):  # noqa: B017 - cryptography бросает InvalidTag
        crypto.decrypt_payload(bytes(blob))


def test_wrong_key_length_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(raw_payload_encryption_key=base64.b64encode(b"short").decode())
    _with_settings(monkeypatch, settings)
    with pytest.raises(crypto.EncryptionKeyError):
        crypto.encrypt_payload({"a": 1})


def test_key_rotation_old_data_decryptable_with_previous_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    old_key = _b64_key(b"old")
    new_key = _b64_key(b"new")

    settings_v1 = _settings(raw_payload_encryption_key=old_key, raw_payload_encryption_key_version=1)
    _with_settings(monkeypatch, settings_v1)
    blob_v1 = crypto.encrypt_payload({"secret": "old-era-data"})

    # Ротация: активный ключ теперь v2, v1 переходит в previous_keys.
    settings_v2 = _settings(
        raw_payload_encryption_key=new_key,
        raw_payload_encryption_key_version=2,
        raw_payload_encryption_previous_keys=json.dumps({"1": old_key}),
    )
    _with_settings(monkeypatch, settings_v2)

    # Новые данные шифруются под v2...
    blob_v2 = crypto.encrypt_payload({"secret": "new-era-data"})
    assert blob_v2[0] == 2
    assert crypto.decrypt_payload(blob_v2) == {"secret": "new-era-data"}

    # ...а старые (v1) остаются расшифровываемыми через previous_keys.
    assert crypto.decrypt_payload(blob_v1) == {"secret": "old-era-data"}


def test_decrypt_unknown_key_version_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    key = _b64_key()
    settings = _settings(raw_payload_encryption_key=key, raw_payload_encryption_key_version=5)
    _with_settings(monkeypatch, settings)
    blob = crypto.encrypt_payload({"a": 1})

    # Другая сессия настроек без ключа версии 5.
    _with_settings(monkeypatch, _settings(raw_payload_encryption_key=_b64_key(), raw_payload_encryption_key_version=1))
    with pytest.raises(crypto.EncryptionKeyError):
        crypto.decrypt_payload(blob)
