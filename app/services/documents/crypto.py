"""Этап G4, раздел 5: AEAD-шифрование бинарных тел документов (AES-256-GCM).

ОТДЕЛЬНЫЙ ключ от app/services/crypto.py (raw_payload_encryption_key для
payload задач) — явное требование мастер-промпта Этапа G4 ("НЕ ЛОМАЙ": "не
переиспользуй RAW_PAYLOAD_ENCRYPTION_KEY для документов"). Формат конверта
идентичен app/services/crypto.py (version || nonce || ciphertext+tag) ради
единообразия, но ключ, версия и ротация полностью независимы
(document_encryption_key* в Settings) и работает над bytes, а не над dict.
"""

import base64
import json
import os
import struct

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import Settings, get_settings

_NONCE_LEN = 12
_KEY_LEN = 32


class DocumentEncryptionKeyError(Exception):
    """Ключ шифрования документов не настроен, повреждён или не найден для версии."""


def _decode_key(b64_key: str) -> bytes:
    try:
        key = base64.b64decode(b64_key, validate=True)
    except Exception as exc:  # noqa: BLE001 - любая ошибка base64 -> единая ошибка конфигурации
        raise DocumentEncryptionKeyError(
            "document_encryption_key не является корректным base64"
        ) from exc
    if len(key) != _KEY_LEN:
        raise DocumentEncryptionKeyError(f"Ключ шифрования документов должен быть {_KEY_LEN} байт (AES-256)")
    return key


def document_encryption_configured(settings: Settings | None = None) -> bool:
    settings = settings or get_settings()
    return bool(settings.document_encryption_key)


def _key_registry(settings: Settings) -> dict[int, bytes]:
    registry: dict[int, bytes] = {}
    if settings.document_encryption_key:
        registry[settings.document_encryption_key_version] = _decode_key(
            settings.document_encryption_key
        )
    if settings.document_encryption_previous_keys:
        try:
            previous = json.loads(settings.document_encryption_previous_keys)
        except json.JSONDecodeError as exc:
            raise DocumentEncryptionKeyError(
                "document_encryption_previous_keys не является корректным JSON"
            ) from exc
        for version_str, b64_key in previous.items():
            registry[int(version_str)] = _decode_key(b64_key)
    return registry


def encrypt_bytes(data: bytes, settings: Settings | None = None) -> bytes:
    settings = settings or get_settings()
    if not settings.document_encryption_key:
        raise DocumentEncryptionKeyError(
            "document_encryption_key не настроен — шифрование документов недоступно"
        )
    version = settings.document_encryption_key_version
    if not (0 <= version <= 255):
        raise DocumentEncryptionKeyError("document_encryption_key_version должен быть 0..255")
    key = _decode_key(settings.document_encryption_key)
    nonce = os.urandom(_NONCE_LEN)
    ciphertext = AESGCM(key).encrypt(nonce, data, None)
    return struct.pack("B", version) + nonce + ciphertext


def decrypt_bytes(blob: bytes, settings: Settings | None = None) -> bytes:
    settings = settings or get_settings()
    if len(blob) < 1 + _NONCE_LEN:
        raise DocumentEncryptionKeyError("Зашифрованное тело документа повреждено (слишком короткое)")
    version = blob[0]
    nonce = blob[1 : 1 + _NONCE_LEN]
    ciphertext = blob[1 + _NONCE_LEN :]
    key = _key_registry(settings).get(version)
    if key is None:
        raise DocumentEncryptionKeyError(f"Ключ версии {version} не настроен (проверьте ротацию)")
    try:
        return AESGCM(key).decrypt(nonce, ciphertext, None)
    except InvalidTag as exc:
        raise DocumentEncryptionKeyError(
            f"Не удалось расшифровать документ версии {version} — неверный ключ или повреждённые данные"
        ) from exc
