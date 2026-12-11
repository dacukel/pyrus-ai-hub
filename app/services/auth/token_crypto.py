"""Этап G6.1, раздел 10: шифрование OAuth access/refresh токенов at rest.
AES-256-GCM, тот же конверт-формат, что и app/services/crypto.py
(version(1 байт) || nonce(12 байт) || ciphertext+tag), но на ОТДЕЛЬНОМ
ключе `AUTH_TOKEN_ENCRYPTION_KEY` — раздел 10 явно запрещает
переиспользовать RAW_PAYLOAD_ENCRYPTION_KEY/DOCUMENT_ENCRYPTION_KEY/
MCP_INTERNAL_TOKEN. Хранится как base64-строка (колонка Text), не bytes —
токены короче документных payload, отдельный bytes-тип в БД не нужен."""

import base64
import json
import os
import struct

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import Settings, get_settings

_NONCE_LEN = 12
_KEY_LEN = 32


class TokenEncryptionError(Exception):
    """Ключ AUTH_TOKEN_ENCRYPTION_KEY не настроен, повреждён или версия неизвестна."""


def _decode_key(b64_key: str) -> bytes:
    try:
        key = base64.b64decode(b64_key, validate=True)
    except Exception as exc:  # noqa: BLE001
        raise TokenEncryptionError("AUTH_TOKEN_ENCRYPTION_KEY не является корректным base64") from exc
    if len(key) != _KEY_LEN:
        raise TokenEncryptionError(f"AUTH_TOKEN_ENCRYPTION_KEY должен быть {_KEY_LEN} байт (AES-256)")
    return key


def token_encryption_configured(settings: Settings | None = None) -> bool:
    settings = settings or get_settings()
    return bool(settings.auth_token_encryption_key)


def _key_registry(settings: Settings) -> dict[int, bytes]:
    registry: dict[int, bytes] = {}
    if settings.auth_token_encryption_key:
        registry[settings.auth_token_encryption_key_version] = _decode_key(settings.auth_token_encryption_key)
    if settings.auth_token_encryption_previous_keys:
        try:
            previous = json.loads(settings.auth_token_encryption_previous_keys)
        except json.JSONDecodeError as exc:
            raise TokenEncryptionError(
                "auth_token_encryption_previous_keys не является корректным JSON"
            ) from exc
        for version_str, b64_key in previous.items():
            registry[int(version_str)] = _decode_key(b64_key)
    return registry


def encrypt_token(plaintext_token: str, settings: Settings | None = None) -> tuple[str, int]:
    """Возвращает (base64-конверт, key_version) — key_version хранится
    отдельно в OAuthGrant.key_version для явной ротации (не только в
    конверте — совпадает с record-level трассируемостью раздела 10)."""
    settings = settings or get_settings()
    if not settings.auth_token_encryption_key:
        raise TokenEncryptionError("AUTH_TOKEN_ENCRYPTION_KEY не настроен — шифрование токенов недоступно")
    version = settings.auth_token_encryption_key_version
    if not (0 <= version <= 255):
        raise TokenEncryptionError("auth_token_encryption_key_version должен быть 0..255")
    key = _decode_key(settings.auth_token_encryption_key)
    nonce = os.urandom(_NONCE_LEN)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext_token.encode("utf-8"), None)
    envelope = struct.pack("B", version) + nonce + ciphertext
    return base64.b64encode(envelope).decode("ascii"), version


def decrypt_token(envelope_b64: str, settings: Settings | None = None) -> str:
    settings = settings or get_settings()
    try:
        blob = base64.b64decode(envelope_b64, validate=True)
    except Exception as exc:  # noqa: BLE001
        raise TokenEncryptionError("Конверт токена повреждён (не base64)") from exc
    if len(blob) < 1 + _NONCE_LEN:
        raise TokenEncryptionError("Конверт токена повреждён (слишком короткий)")
    version = blob[0]
    nonce = blob[1 : 1 + _NONCE_LEN]
    ciphertext = blob[1 + _NONCE_LEN :]
    key = _key_registry(settings).get(version)
    if key is None:
        raise TokenEncryptionError(f"Ключ версии {version} не настроен (проверьте ротацию)")
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, None)
    except InvalidTag as exc:
        raise TokenEncryptionError(
            f"Не удалось расшифровать токен версии {version} — неверный ключ или повреждённые данные"
        ) from exc
    return plaintext.decode("utf-8")
