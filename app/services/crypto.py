"""Этап G3, раздел 4: AEAD-шифрование сырых Pyrus payload для
confidential/restricted/highly_restricted источников (AES-256-GCM).

Ключ никогда не хранится в БД, не логируется и не попадает в Git — только в
.env на VM (root-only, вне docker image, вне репозитория). Формат конверта:
version(1 байт) || nonce(12 байт) || ciphertext+tag. Версия ключа хранится
в самом конверте, что позволяет ротацию: старые данные остаются
расшифровываемыми через raw_payload_encryption_previous_keys, пока не будут
перешифрованы под новую версию.
"""

import base64
import json
import os
import struct
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import Settings, get_settings

_NONCE_LEN = 12
_KEY_LEN = 32


class EncryptionKeyError(Exception):
    """Ключ шифрования не настроен, повреждён или не найден для версии."""


def _decode_key(b64_key: str) -> bytes:
    try:
        key = base64.b64decode(b64_key, validate=True)
    except Exception as exc:  # noqa: BLE001 - любая ошибка base64 -> единая ошибка конфигурации
        raise EncryptionKeyError("Ключ шифрования не является корректным base64") from exc
    if len(key) != _KEY_LEN:
        raise EncryptionKeyError(f"Ключ шифрования должен быть {_KEY_LEN} байт (AES-256)")
    return key


def encryption_configured(settings: Settings | None = None) -> bool:
    """store_raw_pyrus_payload — явный глобальный переключатель (раздел 4):
    даже с настроенным ключом безопасное хранение чувствительных источников
    не включается без него."""
    settings = settings or get_settings()
    return bool(settings.store_raw_pyrus_payload and settings.raw_payload_encryption_key)


def _key_registry(settings: Settings) -> dict[int, bytes]:
    registry: dict[int, bytes] = {}
    if settings.raw_payload_encryption_key:
        registry[settings.raw_payload_encryption_key_version] = _decode_key(
            settings.raw_payload_encryption_key
        )
    if settings.raw_payload_encryption_previous_keys:
        try:
            previous = json.loads(settings.raw_payload_encryption_previous_keys)
        except json.JSONDecodeError as exc:
            raise EncryptionKeyError(
                "raw_payload_encryption_previous_keys не является корректным JSON"
            ) from exc
        for version_str, b64_key in previous.items():
            registry[int(version_str)] = _decode_key(b64_key)
    return registry


def encrypt_payload(data: dict[str, Any], settings: Settings | None = None) -> bytes:
    settings = settings or get_settings()
    if not settings.raw_payload_encryption_key:
        raise EncryptionKeyError(
            "raw_payload_encryption_key не настроен — шифрование недоступно"
        )
    version = settings.raw_payload_encryption_key_version
    if not (0 <= version <= 255):
        raise EncryptionKeyError("raw_payload_encryption_key_version должен быть 0..255")
    key = _decode_key(settings.raw_payload_encryption_key)
    nonce = os.urandom(_NONCE_LEN)
    plaintext = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, None)
    return struct.pack("B", version) + nonce + ciphertext


def decrypt_payload(blob: bytes, settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    if len(blob) < 1 + _NONCE_LEN:
        raise EncryptionKeyError("Зашифрованный payload повреждён (слишком короткий)")
    version = blob[0]
    nonce = blob[1 : 1 + _NONCE_LEN]
    ciphertext = blob[1 + _NONCE_LEN :]
    key = _key_registry(settings).get(version)
    if key is None:
        raise EncryptionKeyError(f"Ключ версии {version} не настроен (проверьте ротацию)")
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, None)
    except InvalidTag as exc:
        # Неверный ключ для этой версии (или повреждённые/чужие данные) —
        # оборачиваем в единый EncryptionKeyError, а не протекаем деталь
        # реализации cryptography наружу. Найдено при тестировании
        # backfill-task-status: без этого одна "чужая" запись обрушивала
        # весь батч вместо аккуратного per-task skip (раздел 13: "ошибка
        # одной записи не должна останавливать весь процесс").
        raise EncryptionKeyError(
            f"Не удалось расшифровать payload версии {version} — неверный ключ или повреждённые данные"
        ) from exc
    result: dict[str, Any] = json.loads(plaintext.decode("utf-8"))
    return result
