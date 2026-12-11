"""Серверные сессии Web UI: создание, проверка, ротация, отзыв (logout).

Cookie хранит только opaque случайный токен (32 байта, urlsafe). В БД
хранится только его sha256-хэш — сам токен нигде не хранится в открытом
виде на сервере, что снижает ущерб от чтения БД (в отличие от паролей это
не защита от офлайн-подбора, а просто гигиена: значение из cookie нельзя
восстановить по строке в БД).
"""

import datetime
import hashlib
import secrets

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.models.user import User
from app.db.models.websession import UserSession

SESSION_COOKIE_NAME = "session_id"


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_session(
    db: Session,
    user: User,
    settings: Settings,
    *,
    ip_address: str | None,
    user_agent: str | None,
) -> tuple[str, UserSession]:
    """Создаёт новую сессию с новым случайным токеном (защита от session fixation —
    токен никогда не переиспользуется и не принимается от клиента при login)."""
    raw_token = secrets.token_urlsafe(32)
    now = datetime.datetime.now(tz=datetime.UTC)
    session_row = UserSession(
        user_id=user.id,
        session_token_hash=_hash_token(raw_token),
        csrf_token=secrets.token_urlsafe(32),
        created_at=now,
        last_seen_at=now,
        expires_at=now + datetime.timedelta(hours=settings.session_ttl_hours),
        ip_address=ip_address,
        user_agent=(user_agent or "")[:255] or None,
    )
    db.add(session_row)
    db.commit()
    db.refresh(session_row)
    return raw_token, session_row


def get_active_session(db: Session, raw_token: str | None) -> UserSession | None:
    if not raw_token:
        return None
    token_hash = _hash_token(raw_token)
    now = datetime.datetime.now(tz=datetime.UTC)
    session_row = db.execute(
        select(UserSession).where(UserSession.session_token_hash == token_hash)
    ).scalar_one_or_none()
    if session_row is None:
        return None
    if session_row.revoked_at is not None:
        return None
    if session_row.expires_at <= now:
        return None
    return session_row


def touch_session(db: Session, session_row: UserSession) -> None:
    db.execute(
        update(UserSession)
        .where(UserSession.id == session_row.id)
        .values(last_seen_at=datetime.datetime.now(tz=datetime.UTC))
    )
    db.commit()


def revoke_session(db: Session, session_row: UserSession) -> None:
    session_row.revoked_at = datetime.datetime.now(tz=datetime.UTC)
    db.commit()


def revoke_all_sessions_for_user(db: Session, user_id: int) -> None:
    """Используется при подозрении на компрометацию (не вызывается автоматически
    на Этапе E — доступно как строительный блок)."""
    db.execute(
        update(UserSession)
        .where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
        .values(revoked_at=datetime.datetime.now(tz=datetime.UTC))
    )
    db.commit()
