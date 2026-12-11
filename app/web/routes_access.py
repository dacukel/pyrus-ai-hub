"""Этап G6.6A: раздел 3 — единый раздел «Пользователи и доступ»
(/access/*). Заменяет ручной ввод source ID/tool names (разделы 7-9)
чекбоксами; /authorized-users/* остаются редиректами на новые пути
(раздел 17) — старые URL не ломаются, но перестают быть основным входом.

Использует ТЕ ЖЕ сервисные функции (app/services/auth/invites.py), что и
CLI и старые /authorized-users/* маршруты — единая логика (раздел 7
Этапа G6.3), здесь только другой UI поверх неё."""

import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.dependencies import db_session_dependency, get_settings
from app.core.config import Settings
from app.db.models.audit import AuditLog
from app.db.models.auth_v2 import AuthorizedUserInvite, ExternalIdentity, Role, UserRoleAssignment
from app.db.models.user import User
from app.services.auth.identity import owner_allowlist_emails
from app.services.auth.invites import (
    InviteError,
    create_invite,
    get_invite,
    list_invites,
    revoke_invite,
)
from app.web.access_catalog import (
    PRESETS,
    TOOL_GROUPS,
    get_domain_checklist,
    get_role_choices,
    get_source_checklist,
)
from app.web.csrf import generate_csrf_token, verify_csrf_token
from app.web.deps import require_web_user
from app.web.templates import templates

router = APIRouter(tags=["web-access"])


def _audit(db: Session, user: User, action: str, *, entity_id: int | None, details: dict[str, Any]) -> None:
    db.add(
        AuditLog(
            actor=user.username, action=action, entity_type="authorized_user_invite",
            entity_id=entity_id, details_json=details, ip_address=None,
            created_at=datetime.datetime.now(tz=datetime.UTC),
        )
    )


@router.get("/access")
def access_index(user: Annotated[User, Depends(require_web_user)]) -> Any:
    return RedirectResponse("/access/users", status_code=303)


# --- раздел 17: старые /authorized-users/* пути — редиректы, не удалены ---

@router.get("/authorized-users")
def legacy_authorized_users_index(user: Annotated[User, Depends(require_web_user)]) -> Any:
    return RedirectResponse("/access/invites", status_code=301)


@router.get("/authorized-users/invites")
def legacy_invites_list(user: Annotated[User, Depends(require_web_user)]) -> Any:
    return RedirectResponse("/access/invites", status_code=301)


@router.get("/authorized-users/invites/new")
def legacy_invite_new(user: Annotated[User, Depends(require_web_user)]) -> Any:
    return RedirectResponse("/access/invites/new", status_code=301)


@router.get("/authorized-users/invites/{invite_id}")
def legacy_invite_detail(invite_id: int, user: Annotated[User, Depends(require_web_user)]) -> Any:
    return RedirectResponse(f"/access/invites/{invite_id}", status_code=301)


# --- раздел 4: список пользователей ---

@router.get("/access/users")
def access_users_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Any:
    identities = db.execute(select(ExternalIdentity).order_by(ExternalIdentity.last_login_at.desc().nulls_last())).scalars().all()
    owner_emails = owner_allowlist_emails(settings)

    invites_by_identity: dict[int, AuthorizedUserInvite] = {}
    for inv in db.execute(select(AuthorizedUserInvite).where(AuthorizedUserInvite.accepted_identity_id.is_not(None))).scalars().all():
        if inv.accepted_identity_id is not None:
            invites_by_identity[inv.accepted_identity_id] = inv

    roles_by_identity: dict[int, list[str]] = {}
    for identity_id, role_name in db.execute(
        select(UserRoleAssignment.external_identity_id, Role.name)
        .join(Role, Role.id == UserRoleAssignment.role_id)
        .where(UserRoleAssignment.revoked_at.is_(None))
    ).all():
        roles_by_identity.setdefault(identity_id, []).append(role_name)

    rows = []
    for identity in identities:
        invite = invites_by_identity.get(identity.id)
        roles = roles_by_identity.get(identity.id, [])
        is_owner = "owner" in roles or identity.email.strip().lower() in owner_emails
        expired = invite is not None and invite.expires_at is not None and invite.expires_at <= datetime.datetime.now(datetime.UTC)
        rows.append({
            "identity": identity,
            "user_type": "internal" if is_owner else (invite.user_type if invite else None),
            "role": "owner" if is_owner else (roles[0] if roles else None),
            "invite": invite,
            "access_status": (
                "owner" if is_owner
                else "disabled" if identity.status == "disabled"
                else "expired" if expired
                else "active" if invite and invite.status == "active"
                else "no_access"
            ),
            "domain_count": len(invite.allowed_domains) if invite else None,
            "source_count": len(invite.allowed_sources) if invite else None,
            "tool_count": len(invite.allowed_tools) if invite else None,
        })

    csrf_token = generate_csrf_token(settings.session_secret, "web-session")
    return templates.TemplateResponse(
        request, "access_users.html",
        {"current_user": user, "active_nav": "access", "rows": rows, "csrf_token": csrf_token},
    )


@router.post("/access/users/{identity_id}/disable")
def access_user_disable(
    identity_id: int,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    csrf_token: Annotated[str, Form()] = "",
) -> Any:
    if not verify_csrf_token(settings.session_secret, "web-session", csrf_token):
        return RedirectResponse("/access/users", status_code=303)
    identity = db.get(ExternalIdentity, identity_id)
    if identity is not None and identity.status != "disabled":
        identity.status = "disabled"
        identity.disabled_at = datetime.datetime.now(tz=datetime.UTC)
        _audit(db, user, "identity_disabled", entity_id=identity_id, details={})
        db.commit()
    return RedirectResponse("/access/users", status_code=303)


# --- раздел 6-13: создание доступа с чекбоксами ---

def _form_context(db: Session, settings: Settings, *, error: str | None = None, form: dict[str, Any] | None = None) -> dict[str, Any]:
    from app.web.access_catalog import resolve_preset_tools

    csrf_token = generate_csrf_token(settings.session_secret, "web-session")
    roles = get_role_choices(db)
    presets_by_key = {
        p.key: {
            "role": p.role,
            "financial_access_level": p.financial_access_level,
            "document_access_level": p.document_access_level,
            "use_all_approved_domains": p.use_all_approved_domains,
            "domain_names": list(p.domain_names) if p.domain_names else None,
            "tools": resolve_preset_tools(p),
        }
        for p in PRESETS
    }
    return {
        "active_nav": "access",
        "csrf_token": csrf_token,
        "error": error,
        "roles": roles,
        "domains": get_domain_checklist(db),
        "sources": get_source_checklist(db, include_pending_excluded=False),
        "sources_pending": get_source_checklist(db, include_pending_excluded=True),
        "tool_groups": TOOL_GROUPS,
        "presets": PRESETS,
        # Раздел: сериализация — через Jinja |tojson (безопасное экранирование
        # для встраивания в <script>, включая </script>), не json.dumps+|safe.
        "presets_by_key": presets_by_key,
        "role_descriptions": {r["name"]: r["description"] for r in roles},
        "form": form or {},
    }


@router.get("/access/invites/new")
def access_invite_new_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Any:
    return templates.TemplateResponse(request, "access_invite_new.html", {"current_user": user, **_form_context(db, settings)})


@router.post("/access/invites/new")
def access_invite_new_submit(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    email: Annotated[str, Form()],
    user_type: Annotated[str, Form()] = "external",
    provider: Annotated[str, Form()] = "auth0",
    role: Annotated[str, Form()] = "owners_office",
    allowed_domains: Annotated[list[str], Form()] = [],  # noqa: B006 — FastAPI Form() default pattern, не мутируется
    allowed_sources: Annotated[list[str], Form()] = [],  # noqa: B006
    allowed_tools: Annotated[list[str], Form()] = [],  # noqa: B006
    document_access_level: Annotated[str, Form()] = "none",
    financial_access_level: Annotated[str, Form()] = "none",
    expires_at: Annotated[str, Form()] = "",
    confirm_sensitive: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
) -> Any:
    if not verify_csrf_token(settings.session_secret, "web-session", csrf_token):
        return RedirectResponse("/access/invites/new", status_code=303)

    submitted = {
        "email": email, "user_type": user_type, "provider": provider, "role": role,
        "allowed_domains": allowed_domains, "allowed_sources": allowed_sources, "allowed_tools": allowed_tools,
        "document_access_level": document_access_level, "financial_access_level": financial_access_level,
        "expires_at": expires_at, "confirm_sensitive": confirm_sensitive,
    }

    def _fail(msg: str) -> Any:
        return templates.TemplateResponse(
            request, "access_invite_new.html",
            {"current_user": user, **_form_context(db, settings, error=msg, form=submitted)},
        )

    # Раздел 8: pending/restricted/highly_restricted источники требуют
    # явного подтверждения ("причина" — checkbox confirm_sensitive здесь;
    # текстовое обоснование можно добавить позже без изменения контракта).
    sensitive_selected = [s for s in get_source_checklist(db, include_pending_excluded=True) if str(s["id"]) in allowed_sources and s["is_sensitive_choice"]]
    if sensitive_selected and not confirm_sensitive:
        names = ", ".join(s["name"] for s in sensitive_selected)
        return _fail(f"Выбраны источники вне approved_active/approved_low_activity ({names}) — отметьте подтверждение ниже, чтобы продолжить.")

    try:
        expires_at_dt = datetime.datetime.fromisoformat(expires_at) if expires_at else None
        invite = create_invite(
            db, email=email, provider=provider, role=role, user_type=user_type,
            allowed_domains=allowed_domains,
            allowed_sources=[int(v) for v in allowed_sources],
            allowed_tools=allowed_tools,
            document_access_level=document_access_level, financial_access_level=financial_access_level,
            expires_at=expires_at_dt, created_by=user.username,
        )
    except (InviteError, ValueError) as exc:
        return _fail(str(exc))

    _audit(
        db, user, "create_invite", entity_id=invite.id,
        details={"role": role, "user_type": user_type, "provider": provider,
                 "domain_count": len(allowed_domains), "source_count": len(allowed_sources), "tool_count": len(allowed_tools)},
    )
    db.commit()
    return RedirectResponse(f"/access/invites/{invite.id}", status_code=303)


@router.get("/access/invites")
def access_invites_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    status: str | None = None,
) -> Any:
    invites = list_invites(db, status=status)
    return templates.TemplateResponse(
        request, "g5_authorized_user_invites.html",
        {
            "current_user": user, "active_nav": "access", "invites": invites, "status": status,
            "statuses": ("pending", "active", "expired", "revoked", "rejected"),
            "new_invite_url": "/access/invites/new",
        },
    )


@router.get("/access/invites/{invite_id}")
def access_invite_detail_page(
    invite_id: int,
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Any:
    invite = get_invite(db, invite_id)
    csrf_token = generate_csrf_token(settings.session_secret, "web-session")
    return templates.TemplateResponse(
        request, "g5_authorized_user_invite_detail.html",
        {"current_user": user, "active_nav": "access", "invite": invite, "csrf_token": csrf_token},
    )


@router.post("/access/invites/{invite_id}/revoke")
def access_invite_revoke_submit(
    invite_id: int,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    csrf_token: Annotated[str, Form()] = "",
) -> Any:
    if not verify_csrf_token(settings.session_secret, "web-session", csrf_token):
        return RedirectResponse(f"/access/invites/{invite_id}", status_code=303)
    try:
        revoke_invite(db, invite_id, revoked_by=user.username)
    except InviteError:
        return RedirectResponse(f"/access/invites/{invite_id}", status_code=303)
    _audit(db, user, "revoke_invite", entity_id=invite_id, details={})
    db.commit()
    return RedirectResponse(f"/access/invites/{invite_id}", status_code=303)


@router.post("/access/invites/preview")
def access_invite_preview(
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    role: Annotated[str, Form()] = "",
    allowed_domains: Annotated[list[str], Form()] = [],  # noqa: B006
    allowed_sources: Annotated[list[str], Form()] = [],  # noqa: B006
    allowed_tools: Annotated[list[str], Form()] = [],  # noqa: B006
    document_access_level: Annotated[str, Form()] = "none",
    financial_access_level: Annotated[str, Form()] = "none",
    csrf_token: Annotated[str, Form()] = "",
) -> Any:
    """Раздел 13: 'эффективные права' — те же данные, что реально попадут
    в AuthorizedUserInvite и потом в AuthorizationContext (не отдельный
    JS-расчёт). Не создаёт запись — чистый preview выбранных чекбоксов,
    т.к. до accept invite'ом реального identity_id ещё нет."""
    if not verify_csrf_token(settings.session_secret, "web-session", csrf_token):
        return {"error": "csrf"}
    domain_names = [d["name"] for d in get_domain_checklist(db) if str(d["id"]) in allowed_domains]
    source_rows = [s for s in get_source_checklist(db, include_pending_excluded=True) if str(s["id"]) in allowed_sources]
    return {
        "role": role,
        "domains": domain_names,
        "sources": [{"id": s["id"], "name": s["name"], "governance_status": s["governance_status"]} for s in source_rows],
        "tools": allowed_tools,
        "document_access_level": document_access_level,
        "financial_access_level": financial_access_level,
        "sensitive_sources": [s["name"] for s in source_rows if s["is_sensitive_choice"]],
    }


@router.get("/access/owners")
def access_owners_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Any:
    """Раздел 14: read-only просмотр — изменение OIDC_OWNER_EMAILS только
    через CLI (python -m app.cli add-owner-email/...), не через эту
    страницу (раздел явно запрещает 'простой Web UI POST')."""
    owner_emails = sorted(owner_allowlist_emails(settings))
    identities = db.execute(
        select(ExternalIdentity)
        .join(UserRoleAssignment, UserRoleAssignment.external_identity_id == ExternalIdentity.id)
        .join(Role, Role.id == UserRoleAssignment.role_id)
        .where(Role.name == "owner", UserRoleAssignment.revoked_at.is_(None))
    ).scalars().all()
    return templates.TemplateResponse(
        request, "access_owners.html",
        {"current_user": user, "active_nav": "access", "owner_emails": owner_emails, "identities": identities},
    )
