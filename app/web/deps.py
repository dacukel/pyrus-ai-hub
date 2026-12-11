"""FastAPI-зависимости аутентификации: Web UI (cookie-сессия) и read-only
API (cookie-сессия ИЛИ integration API key)."""

import hmac
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy.orm import Session

from app.api.dependencies import db_session_dependency, get_settings
from app.core.config import Settings
from app.db.models.user import User
from app.web.sessions import SESSION_COOKIE_NAME, get_active_session, touch_session


def get_web_user(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
) -> User | None:
    """None, если сессии нет/истекла/отозвана — маршрут сам решает, что делать
    (redirect на /login для HTML-страниц)."""
    raw_token = request.cookies.get(SESSION_COOKIE_NAME)
    session_row = get_active_session(db, raw_token)
    if session_row is None:
        return None
    user = db.get(User, session_row.user_id)
    if user is None or not user.is_active:
        return None
    touch_session(db, session_row)
    request.state.web_session = session_row
    request.state.web_user = user
    return user


class WebAuthRequired(Exception):
    """Перехватывается глобальным exception handler'ом в app.main и
    превращается в redirect на /login?next=... — HTML-страницы не должны
    получать 401 напрямую."""

    def __init__(self, next_path: str) -> None:
        self.next_path = next_path


def require_web_user(
    request: Request,
    user: Annotated[User | None, Depends(get_web_user)],
) -> User:
    if user is None:
        raise WebAuthRequired(request.url.path)
    return user


@dataclass
class ApiAccess:
    mode: str  # "web" | "integration"
    chat_visible_only: bool
    user: User | None


class ApiAuthError(HTTPException):
    def __init__(self) -> None:
        super().__init__(status_code=401, detail="Требуется аутентификация")


def get_api_access(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    settings: Annotated[Settings, Depends(get_settings)],
    authorization: Annotated[str | None, Header()] = None,
) -> ApiAccess:
    user = get_web_user(request, db)
    if user is not None:
        return ApiAccess(mode="web", chat_visible_only=False, user=user)

    if authorization and authorization.startswith("Bearer "):
        supplied = authorization.removeprefix("Bearer ").strip()
        expected = settings.integration_api_key
        if expected and expected != "replace_me" and hmac.compare_digest(supplied, expected):
            return ApiAccess(mode="integration", chat_visible_only=True, user=None)

    raise ApiAuthError()


class ApiForbiddenError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=403,
            detail=(
                "Операция доступна только администратору Web UI. "
                "INTEGRATION_API_KEY предоставляет исключительно read-only доступ."
            ),
        )


def require_admin_session_api(
    access: Annotated[ApiAccess, Depends(get_api_access)],
) -> ApiAccess:
    """Для операционных эндпоинтов (sync/discover/analyze/...): требует
    именно admin cookie-сессию. INTEGRATION_API_KEY сюда не допускается ни
    при каких условиях — он предназначен только для read-only search/tasks/
    analytics (см. раздел 7 мастер-промпта Этапа F)."""
    if access.mode != "web":
        raise ApiForbiddenError()
    return access
