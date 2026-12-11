"""Этап G6.7, раздел 4: управление integration_api_keys — безопасная
альтернатива Auth0/OAuth для MCP v2, когда MCP_V2_AUTH_MODE=api_key.

Полный ключ существует только один раз, в момент возврата из
create_api_key() — нигде больше не хранится и не логируется. В БД —
только key_hash (HMAC-SHA256 с server-side pepper, app.core.config.
Settings.api_key_hash_pepper) + key_prefix (12 hex-символов, для быстрого
поиска без full-table-scan и без утечки самого секрета в индексе)."""

import datetime
import hashlib
import hmac
import secrets

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.models.auth_v2 import IntegrationApiKey
from app.services.auth import policy

KEY_STATIC_PREFIX = "pah_v2_"
_PREFIX_HEX_LEN = 12


class ApiKeyError(Exception):
    pass


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _hash_key(full_key: str, settings: Settings) -> str:
    pepper = settings.api_key_hash_pepper
    return hmac.new(pepper.encode("utf-8"), full_key.encode("utf-8"), hashlib.sha256).hexdigest()


def _generate_key() -> tuple[str, str]:
    """Возвращает (full_key, prefix). >=256 бит энтропии в секретной части
    (secrets.token_urlsafe(32) = 32 байта = 256 бит, до base64url-раздутия)."""
    prefix = secrets.token_hex(_PREFIX_HEX_LEN // 2)  # 12 hex-символов, без '_'/'-' — однозначный парсинг
    secret_part = secrets.token_urlsafe(32)
    full_key = f"{KEY_STATIC_PREFIX}{prefix}_{secret_part}"
    return full_key, prefix


def _extract_prefix(supplied: str) -> str | None:
    if not supplied.startswith(KEY_STATIC_PREFIX):
        return None
    rest = supplied[len(KEY_STATIC_PREFIX):]
    if len(rest) <= _PREFIX_HEX_LEN or rest[_PREFIX_HEX_LEN] != "_":
        return None
    prefix = rest[:_PREFIX_HEX_LEN]
    # Prefix is generated with secrets.token_hex(), so every lowercase
    # hexadecimal digit is valid.  The previous allow-list accidentally
    # admitted only a small subset of digits; keys whose random prefix
    # contained 2-6, 8 or 9 were rejected immediately after creation.
    if not all(c in "0123456789abcdef" for c in prefix):
        return None
    return prefix


def _scope_from_stored(value: list) -> policy.Scope:
    """Раздел 6: 'ALL' — явный, хранимый в БД сентинел (не implicit code
    bypass) — та же семантика, что owner получает через query_scope.py."""
    if value == ["ALL"]:
        return policy.ALL
    return frozenset(value) if value else frozenset()


def create_api_key(
    db: Session,
    *,
    name: str,
    role: str,
    service_principal: str,
    created_by: str,
    description: str | None = None,
    allowed_domains: list[str] | None = None,
    allowed_sources: list[int | str] | None = None,  # int = source_id, "ALL" = сентинел (раздел 6)
    allowed_tools: list[str] | None = None,
    financial_access_level: str = "none",
    document_access_level: str = "none",
    allow_restricted: bool = False,
    allow_highly_restricted: bool = False,
    expires_at: datetime.datetime | None = None,
    rotation_parent_id: int | None = None,
    settings: Settings | None = None,
) -> tuple[IntegrationApiKey, str]:
    """Возвращает (строка БД, полный ключ). Полный ключ — единственный раз,
    вызывающий обязан показать/сохранить его сейчас, повторно получить
    нельзя (раздел 4: 'полный ключ хранить только один раз')."""
    if role == "owner":
        raise ApiKeyError("role='owner' запрещена для API-ключа — owner только через OIDC_OWNER_EMAILS/CLI")
    if not name.strip():
        raise ApiKeyError("name обязателен")
    if not service_principal.strip():
        raise ApiKeyError("service_principal обязателен")
    if not created_by:
        raise ApiKeyError("created_by обязателен (audit)")
    if expires_at is not None and expires_at <= _now():
        raise ApiKeyError("expires_at должен быть в будущем")

    settings = settings or get_settings()
    full_key, prefix = _generate_key()
    row = IntegrationApiKey(
        key_prefix=prefix,
        key_hash=_hash_key(full_key, settings),
        name=name,
        description=description,
        service_principal=service_principal,
        role=role,
        status="active",
        allowed_domains=allowed_domains or [],
        allowed_sources=allowed_sources or [],
        allowed_tools=allowed_tools or [],
        financial_access_level=financial_access_level,
        document_access_level=document_access_level,
        allow_restricted=allow_restricted,
        allow_highly_restricted=allow_highly_restricted,
        created_by=created_by,
        expires_at=expires_at,
        rotation_parent_id=rotation_parent_id,
    )
    db.add(row)
    db.flush()
    return row, full_key


def verify_api_key(db: Session, supplied: str, *, settings: Settings | None = None) -> IntegrationApiKey | None:
    """Честный default-deny на любую аномалию — неверный формат/неизвестный
    prefix/hash mismatch/неактивный статус/истёкший срок — всё даёт None,
    вызывающий (middleware) обязан ответить 401, не раскрывая причину."""
    settings = settings or get_settings()
    prefix = _extract_prefix(supplied)
    if prefix is None:
        return None
    row = db.execute(
        select(IntegrationApiKey).where(IntegrationApiKey.key_prefix == prefix)
    ).scalar_one_or_none()
    if row is None:
        return None
    if not hmac.compare_digest(row.key_hash, _hash_key(supplied, settings)):
        return None
    if row.status != "active":
        return None
    if row.expires_at is not None and row.expires_at <= _now():
        return None
    return row


def record_key_usage(db: Session, row: IntegrationApiKey, *, ip_hash: str | None) -> None:
    row.last_used_at = _now()
    if ip_hash:
        row.last_used_ip_hash = ip_hash
    db.commit()


def build_context_from_api_key(row: IntegrationApiKey) -> policy.AuthorizationContext:
    """Раздел 7: тот же PolicyService/AuthorizationContext, что MCP v2 уже
    использует для OAuth-пути — API-ключ НЕ создаёт отдельный обход
    permissions, только другой способ ПОСТРОИТЬ тот же контракт."""
    return policy.AuthorizationContext(
        identity_id=None,
        issuer="api_key",
        subject=f"api_key:{row.id}",
        verified_email=None,
        role=row.role,
        invite_id=None,
        allowed_domains=_scope_from_stored(row.allowed_domains),
        allowed_sources=_scope_from_stored(row.allowed_sources),
        allowed_tools=_scope_from_stored(row.allowed_tools),
        document_access_level=row.document_access_level,
        financial_access_level=row.financial_access_level,
        allow_restricted=row.allow_restricted,
        allow_highly_restricted=row.allow_highly_restricted,
        api_key_id=row.id,
        api_key_prefix=row.key_prefix,
    )


def list_api_keys(db: Session, *, status: str | None = None) -> list[IntegrationApiKey]:
    stmt = select(IntegrationApiKey).order_by(IntegrationApiKey.id.desc())
    if status:
        stmt = stmt.where(IntegrationApiKey.status == status)
    return list(db.execute(stmt).scalars().all())


def get_api_key(db: Session, key_id: int) -> IntegrationApiKey | None:
    return db.get(IntegrationApiKey, key_id)


def revoke_api_key(db: Session, key_id: int, *, revoked_by: str) -> IntegrationApiKey:
    if not revoked_by:
        raise ApiKeyError("revoked_by обязателен (audit)")
    row = db.get(IntegrationApiKey, key_id)
    if row is None:
        raise ApiKeyError(f"ключ {key_id} не найден")
    if row.status == "revoked":
        raise ApiKeyError(f"ключ {key_id} уже revoked")
    row.status = "revoked"
    row.revoked_at = _now()
    row.revoked_by = revoked_by
    db.flush()
    return row


def rotate_api_key(db: Session, key_id: int, *, rotated_by: str, settings: Settings | None = None) -> tuple[IntegrationApiKey, str]:
    """Раздел 5: новый ключ с теми же grants, старый — revoked, связаны
    через rotation_parent_id (аудит-цепочка, не удаление истории)."""
    old = db.get(IntegrationApiKey, key_id)
    if old is None:
        raise ApiKeyError(f"ключ {key_id} не найден")
    new_row, full_key = create_api_key(
        db,
        name=old.name,
        role=old.role,
        service_principal=old.service_principal,
        created_by=rotated_by,
        description=old.description,
        allowed_domains=list(old.allowed_domains),
        allowed_sources=list(old.allowed_sources),
        allowed_tools=list(old.allowed_tools),
        financial_access_level=old.financial_access_level,
        document_access_level=old.document_access_level,
        allow_restricted=old.allow_restricted,
        allow_highly_restricted=old.allow_highly_restricted,
        expires_at=old.expires_at,
        rotation_parent_id=old.id,
        settings=settings,
    )
    old.status = "revoked"
    old.revoked_at = _now()
    old.revoked_by = rotated_by
    db.flush()
    return new_row, full_key


def expire_stale_api_keys(db: Session) -> int:
    now = _now()
    stale = db.execute(
        select(IntegrationApiKey).where(
            IntegrationApiKey.status == "active",
            IntegrationApiKey.expires_at.is_not(None),
            IntegrationApiKey.expires_at <= now,
        )
    ).scalars().all()
    for row in stale:
        row.status = "expired"
    db.flush()
    return len(stale)
