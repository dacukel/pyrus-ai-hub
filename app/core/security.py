import re
import secrets
from collections.abc import Mapping
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

_hasher = PasswordHasher()

_SENSITIVE_KEY_PATTERN = re.compile(
    r"(password|secret|security_key|access_token|api_key|apikey|authorization|"
    r"cookie|token|session)",
    re.IGNORECASE,
)
_REDACTED = "[REDACTED]"


def hash_password(plain_password: str) -> str:
    return _hasher.hash(plain_password)


def verify_password(plain_password: str, password_hash: str) -> bool:
    try:
        return _hasher.verify(password_hash, plain_password)
    except VerifyMismatchError:
        return False


def generate_secret(length_bytes: int = 32) -> str:
    return secrets.token_urlsafe(length_bytes)


def redact_mapping(data: Mapping[str, Any]) -> dict[str, Any]:
    """Рекурсивно маскирует значения чувствительных ключей (для логов и заголовков)."""
    redacted: dict[str, Any] = {}
    for key, value in data.items():
        if _SENSITIVE_KEY_PATTERN.search(str(key)):
            redacted[key] = _REDACTED
        elif isinstance(value, Mapping):
            redacted[key] = redact_mapping(value)
        else:
            redacted[key] = value
    return redacted
