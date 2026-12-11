"""Этап G6.6A: чекбокс-форма выдачи доступа, список пользователей,
редиректы старых /authorized-users/* путей, default-deny для owner через
invite, general_director-роль, real-time expiry на принятых invite."""

import datetime
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db.enums import Sensitivity, SourceGovernanceStatus, SourceType
from app.db.models.auth_v2 import Role
from app.db.models.source import PyrusSource
from app.services.auth import query_scope
from app.services.auth.identity import _assign_role, get_or_create_external_identity
from app.services.auth.invites import InviteError, create_invite


def _csrf_from(html: str) -> str:
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert m, "csrf_token не найден на странице"
    return m.group(1)


def test_access_users_page_requires_auth(client: TestClient) -> None:
    resp = client.get("/access/users", follow_redirects=False)
    assert resp.status_code in (302, 303, 307)


def test_access_users_page_renders(authed_client: TestClient) -> None:
    resp = authed_client.get("/access/users")
    assert resp.status_code == 200
    assert "Пользователи и доступ" in resp.text


def test_access_invite_new_page_renders_with_checkboxes(authed_client: TestClient) -> None:
    resp = authed_client.get("/access/invites/new")
    assert resp.status_code == 200
    assert 'name="allowed_domains"' in resp.text
    assert 'name="allowed_sources"' in resp.text
    assert 'name="allowed_tools"' in resp.text
    assert "general_director" in resp.text
    # Раздел 8: сырых ID-плейсхолдеров вида "18, 97" в новой форме быть не должно.
    assert "18, 97" not in resp.text


def test_access_invite_new_page_owner_not_in_role_choices(authed_client: TestClient) -> None:
    resp = authed_client.get("/access/invites/new")
    assert '<option value="owner"' not in resp.text


def test_legacy_authorized_users_paths_redirect(authed_client: TestClient) -> None:
    for path, expected in (
        ("/authorized-users", "/access/invites"),
        ("/authorized-users/invites", "/access/invites"),
        ("/authorized-users/invites/new", "/access/invites/new"),
        ("/authorized-users/invites/7", "/access/invites/7"),
    ):
        resp = authed_client.get(path, follow_redirects=False)
        assert resp.status_code in (301, 302, 303, 307), path
        assert resp.headers["location"] == expected, path


def test_create_invite_via_checkbox_form(authed_client: TestClient, db_session: Session) -> None:
    page = authed_client.get("/access/invites/new")
    csrf = _csrf_from(page.text)
    resp = authed_client.post(
        "/access/invites/new",
        data={
            "email": "g6.6a-external@example.com",
            "user_type": "external",
            "provider": "auth0",
            "role": "owners_office",
            "allowed_domains": ["Финансы и платежи"],
            "allowed_tools": ["get_open_tasks", "get_overdue_tasks"],
            "document_access_level": "none",
            "financial_access_level": "none",
            "expires_at": (datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=30)).isoformat(),
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    assert resp.headers["location"].startswith("/access/invites/")


def test_create_invite_role_owner_rejected_end_to_end(authed_client: TestClient) -> None:
    page = authed_client.get("/access/invites/new")
    csrf = _csrf_from(page.text)
    resp = authed_client.post(
        "/access/invites/new",
        data={
            "email": "attempted-owner@example.com", "user_type": "external", "provider": "auth0",
            "role": "owner", "document_access_level": "none", "financial_access_level": "none",
            "expires_at": (datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=30)).isoformat(),
            "csrf_token": csrf,
        },
    )
    assert resp.status_code == 200
    assert "owner" in resp.text.lower()
    assert "Ошибка" in resp.text


def test_pending_source_requires_confirmation(authed_client: TestClient, db_session: Session) -> None:
    pending = PyrusSource(
        source_type=SourceType.FORM, pyrus_source_id="g6.6a-pending", name="G6.6A pending test source",
        enabled=False, sensitivity=Sensitivity.RESTRICTED, governance_status=SourceGovernanceStatus.PENDING_REVIEW,
    )
    db_session.add(pending)
    db_session.commit()
    db_session.refresh(pending)

    page = authed_client.get("/access/invites/new")
    csrf = _csrf_from(page.text)
    resp = authed_client.post(
        "/access/invites/new",
        data={
            "email": "g6.6a-pending-test@example.com", "user_type": "external", "provider": "auth0",
            "role": "owners_office", "allowed_sources": [str(pending.id)],
            "document_access_level": "none", "financial_access_level": "none",
            "expires_at": (datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=30)).isoformat(),
            "csrf_token": csrf,
        },
    )
    assert resp.status_code == 200
    assert "confirm_sensitive" in resp.text
    assert "Ошибка" in resp.text


def test_general_director_role_active_for_assignment(db_session: Session) -> None:
    role = db_session.query(Role).filter(Role.name == "general_director").one()
    assert role.status == "active_for_assignment"


def test_internal_invite_without_expiry_allowed(db_session: Session) -> None:
    invite = create_invite(
        db_session, email="g6.6a-internal@example.com", provider="auth0", role="general_director",
        user_type="internal", expires_at=None, created_by="test",
    )
    assert invite.expires_at is None
    assert invite.user_type == "internal"


def test_external_invite_without_expiry_rejected(db_session: Session) -> None:
    with pytest.raises(InviteError, match="expires_at обязателен"):
        create_invite(
            db_session, email="g6.6a-external-noexp@example.com", provider="auth0", role="owners_office",
            user_type="external", expires_at=None, created_by="test",
        )


def test_accepted_invite_expiry_enforced_in_real_time(db_session: Session) -> None:
    """Этап G6.6A, раздел 12: реальная регрессия для найденного пробела —
    invite со статусом 'active' и уже прошедшим expires_at раньше давал
    доступ бессрочно (проверка была только в момент accept). Теперь
    _accepted_invite_for_identity должен вернуть None."""
    identity = get_or_create_external_identity(
        db_session, provider="auth0", issuer="https://example.eu.auth0.com/", subject="g6.6a-expiry-sub",
        email="g6.6a-expiry@example.com", email_verified=True,
    )
    _assign_role(db_session, identity, "owners_office", assigned_by="test")

    invite = create_invite(
        db_session, email="g6.6a-expiry-invite@example.com", provider="auth0", role="owners_office",
        user_type="external", expires_at=datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=1),
        created_by="test",
    )
    invite.status = "active"
    invite.accepted_identity_id = identity.id
    invite.expires_at = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=1)
    db_session.commit()

    assert query_scope._accepted_invite_for_identity(db_session, identity.id) is None
    assert query_scope.get_allowed_source_ids(db_session, "owners_office", external_identity_id=identity.id) is None
