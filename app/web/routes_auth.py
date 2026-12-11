import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.dependencies import db_session_dependency
from app.core.config import Settings, get_settings
from app.core.security import verify_password
from app.db.models.audit import AuditLog
from app.db.models.user import User
from app.web.csrf import ANONYMOUS_BINDING, generate_csrf_token, verify_csrf_token
from app.web.deps import get_web_user
from app.web.login_guard import clear_failures, is_locked_out, record_failure
from app.web.ratelimit import check_rate_limit
from app.web.request_context import client_ip, get_redis
from app.web.sessions import SESSION_COOKIE_NAME, create_session, revoke_session
from app.web.templates import templates

router = APIRouter(tags=["web-auth"])


def _audit(db: Session, actor: str, action: str, ip: str, details: dict[str, Any]) -> None:
    db.add(
        AuditLog(
            actor=actor,
            action=action,
            entity_type="user",
            entity_id=None,
            details_json=details,
            ip_address=ip,
            created_at=datetime.datetime.now(tz=datetime.UTC),
        )
    )
    db.commit()


@router.get("/login")
def login_page(request: Request, settings: Annotated[Settings, Depends(get_settings)]) -> Any:
    csrf_token = generate_csrf_token(settings.session_secret, ANONYMOUS_BINDING)
    return templates.TemplateResponse(
        request, "login.html", {"csrf_token": csrf_token, "error": None, "next": request.query_params.get("next", "/")}
    )


@router.post("/login")
def login_submit(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    settings: Annotated[Settings, Depends(get_settings)],
    redis_client: Annotated[Any, Depends(get_redis)],
    ip: Annotated[str, Depends(client_ip)],
    username: Annotated[str, Form()],
    password: Annotated[str, Form()],
    csrf_token: Annotated[str, Form()],
    next_url: Annotated[str, Form(alias="next")] = "/",
) -> Any:
    def _fail(message: str) -> Any:
        new_csrf = generate_csrf_token(settings.session_secret, ANONYMOUS_BINDING)
        return templates.TemplateResponse(
            request,
            "login.html",
            {"csrf_token": new_csrf, "error": message, "next": next_url},
            status_code=400,
        )

    if not verify_csrf_token(settings.session_secret, ANONYMOUS_BINDING, csrf_token):
        return _fail("Форма устарела, попробуйте ещё раз.")

    allowed, _ = check_rate_limit(
        redis_client,
        scope="login_ip",
        identifier=ip,
        limit=settings.rate_limit_login_per_minute,
        window_seconds=60,
    )
    if not allowed:
        return _fail("Слишком много попыток входа с вашего адреса. Подождите минуту.")

    if is_locked_out(redis_client, username, settings.login_max_attempts):
        _audit(db, username, "login_locked", ip, {})
        return _fail("Учётная запись временно заблокирована из-за серии неудачных попыток входа.")

    user = db.execute(select(User).where(User.username == username)).scalar_one_or_none()
    password_ok = user is not None and user.is_active and verify_password(password, user.password_hash)

    if not password_ok:
        record_failure(redis_client, username, settings.login_lockout_seconds)
        _audit(db, username, "login_failed", ip, {})
        return _fail("Неверный логин или пароль.")

    clear_failures(redis_client, username)
    assert user is not None
    user.last_login_at = datetime.datetime.now(tz=datetime.UTC)
    db.commit()

    raw_token, _session_row = create_session(db, user, settings, ip_address=ip, user_agent=request.headers.get("user-agent"))
    _audit(db, username, "login_success", ip, {})

    safe_next = next_url if next_url.startswith("/") and not next_url.startswith("//") else "/"
    response = RedirectResponse(safe_next, status_code=303)
    response.set_cookie(
        SESSION_COOKIE_NAME,
        raw_token,
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="lax",
        max_age=settings.session_ttl_hours * 3600,
        path="/",
    )
    return response


@router.post("/logout")
def logout(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    ip: Annotated[str, Depends(client_ip)],
) -> Any:
    user = get_web_user(request, db)
    session_row = getattr(request.state, "web_session", None)
    if session_row is not None:
        revoke_session(db, session_row)
    if user is not None:
        _audit(db, user.username, "logout", ip, {})
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return response
