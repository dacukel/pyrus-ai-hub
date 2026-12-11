"""Этап G6.7: integration_api_keys — создание/проверка/ротация/отзыв,
sensitivity-гейт (restricted/highly_restricted), owner_full роль,
verify_api_key_bearer (middleware-уровень, db-injected — не полный ASGI
app, тот singleton уже занят tests/integration/test_g6_2_auth0.py::
test_mcp_v2_asgi_app_protocol_endpoints)."""

import datetime

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.enums import Sensitivity, SourceGovernanceStatus, SourceType
from app.db.models.source import PyrusSource
from app.services.auth import policy
from app.services.auth.api_keys import (
    ApiKeyError,
    build_context_from_api_key,
    create_api_key,
    revoke_api_key,
    rotate_api_key,
    verify_api_key,
)
from app.services.canonical.roles import is_valid_role


def _settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, api_key_hash_pepper="test-pepper-g6-7", **overrides)  # type: ignore[arg-type]


def test_create_api_key_rejects_owner_role(db_session: Session) -> None:
    with pytest.raises(ApiKeyError, match="owner"):
        create_api_key(
            db_session, name="x", role="owner", service_principal="test", created_by="test",
            settings=_settings(),
        )


def test_owner_full_is_a_valid_role() -> None:
    assert is_valid_role("owner_full")


def test_create_and_verify_api_key_roundtrip(db_session: Session) -> None:
    settings = _settings()
    row, full_key = create_api_key(
        db_session, name="test-key", role="owner_full", service_principal="chatgpt-owner",
        created_by="test", allowed_domains=["ALL"], allowed_sources=["ALL"], allowed_tools=["ALL"],
        financial_access_level="role_gated", document_access_level="policy_only",
        allow_restricted=True, allow_highly_restricted=True, settings=settings,
    )
    db_session.commit()
    assert full_key.startswith("pah_v2_")
    assert row.key_hash != full_key  # никогда не хранится в открытом виде

    verified = verify_api_key(db_session, full_key, settings=settings)
    assert verified is not None
    assert verified.id == row.id


def test_verify_api_key_rejects_wrong_key(db_session: Session) -> None:
    settings = _settings()
    _row, full_key = create_api_key(
        db_session, name="test-key-2", role="viewer", service_principal="test",
        created_by="test", settings=settings,
    )
    db_session.commit()
    tampered = full_key[:-1] + ("a" if full_key[-1] != "a" else "b")
    assert verify_api_key(db_session, tampered, settings=settings) is None
    assert verify_api_key(db_session, "not-a-real-key", settings=settings) is None
    assert verify_api_key(db_session, "pah_v2_deadbeefdead_notreal", settings=settings) is None


def test_verify_api_key_accepts_every_hex_prefix_digit(db_session: Session) -> None:
    """The generated prefix is arbitrary lowercase hex, not a restricted subset."""
    settings = _settings()
    row, full_key = create_api_key(
        db_session, name="hex-prefix-test", role="viewer", service_principal="test",
        created_by="test", settings=settings,
    )
    db_session.commit()
    # Rebuild the same secret with a deterministic prefix containing every
    # hexadecimal digit; this exercises parser validation without relying on
    # randomness in _generate_key().
    prefix = "0123456789ab"
    secret = full_key.split("_", 2)[-1]
    deterministic_key = f"pah_v2_{prefix}_{secret}"
    row.key_prefix = prefix
    from app.services.auth.api_keys import _hash_key

    row.key_hash = _hash_key(deterministic_key, settings)
    db_session.commit()
    assert verify_api_key(db_session, deterministic_key, settings=settings) is not None


def test_verify_api_key_rejects_revoked(db_session: Session) -> None:
    settings = _settings()
    row, full_key = create_api_key(
        db_session, name="test-key-3", role="viewer", service_principal="test",
        created_by="test", settings=settings,
    )
    db_session.commit()
    revoke_api_key(db_session, row.id, revoked_by="test")
    db_session.commit()
    assert verify_api_key(db_session, full_key, settings=settings) is None


def test_verify_api_key_rejects_expired(db_session: Session) -> None:
    settings = _settings()
    row, full_key = create_api_key(
        db_session, name="test-key-4", role="viewer", service_principal="test",
        created_by="test", settings=settings,
        expires_at=datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=5),
    )
    db_session.commit()
    row.expires_at = datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=1)
    db_session.commit()
    assert verify_api_key(db_session, full_key, settings=settings) is None


def test_rotate_api_key_revokes_old_and_creates_linked_new(db_session: Session) -> None:
    settings = _settings()
    old_row, old_key = create_api_key(
        db_session, name="rot-test", role="viewer", service_principal="test",
        created_by="test", allowed_tools=["get_connection_info"], settings=settings,
    )
    db_session.commit()
    new_row, new_key = rotate_api_key(db_session, old_row.id, rotated_by="test", settings=settings)
    db_session.commit()

    assert new_row.rotation_parent_id == old_row.id
    assert new_row.allowed_tools == old_row.allowed_tools
    assert verify_api_key(db_session, old_key, settings=settings) is None
    assert verify_api_key(db_session, new_key, settings=settings) is not None


def test_build_context_from_api_key_all_sentinel(db_session: Session) -> None:
    settings = _settings()
    row, _key = create_api_key(
        db_session, name="all-test", role="owner_full", service_principal="test", created_by="test",
        allowed_domains=["ALL"], allowed_sources=["ALL"], allowed_tools=["ALL"],
        allow_restricted=True, allow_highly_restricted=True, settings=settings,
    )
    db_session.commit()
    ctx = build_context_from_api_key(row)
    assert ctx.allowed_domains == policy.ALL
    assert ctx.allowed_sources == policy.ALL
    assert ctx.allowed_tools == policy.ALL
    assert ctx.allow_restricted is True
    assert ctx.allow_highly_restricted is True
    assert ctx.role == "owner_full"
    assert ctx.identity_id is None


def test_build_context_from_api_key_empty_is_deny_all(db_session: Session) -> None:
    settings = _settings()
    row, _key = create_api_key(
        db_session, name="empty-test", role="viewer", service_principal="test", created_by="test",
        settings=settings,
    )
    db_session.commit()
    ctx = build_context_from_api_key(row)
    assert ctx.allowed_domains == frozenset()
    assert ctx.allowed_sources == frozenset()
    assert ctx.allowed_tools == frozenset()
    assert ctx.allow_restricted is False
    assert ctx.allow_highly_restricted is False


def test_check_sensitivity_allowed() -> None:
    allowed = policy.AuthorizationContext(
        identity_id=None, issuer=None, subject=None, verified_email=None, role="owner_full", invite_id=None,
        allowed_domains=policy.ALL, allowed_sources=policy.ALL, allowed_tools=policy.ALL,
        document_access_level="policy_only", financial_access_level="role_gated",
        allow_restricted=True, allow_highly_restricted=True,
    )
    denied = policy.AuthorizationContext(
        identity_id=None, issuer=None, subject=None, verified_email=None, role="viewer", invite_id=None,
        allowed_domains=policy.ALL, allowed_sources=policy.ALL, allowed_tools=policy.ALL,
        document_access_level="none", financial_access_level="none",
        allow_restricted=False, allow_highly_restricted=False,
    )
    for sensitivity in ("public", "internal", "confidential"):
        assert policy.check_sensitivity_allowed(allowed, sensitivity)
        assert policy.check_sensitivity_allowed(denied, sensitivity)
    assert policy.check_sensitivity_allowed(allowed, "restricted")
    assert policy.check_sensitivity_allowed(allowed, "highly_restricted")
    assert not policy.check_sensitivity_allowed(denied, "restricted")
    assert not policy.check_sensitivity_allowed(denied, "highly_restricted")


def test_owner_oauth_context_gets_restricted_and_highly_restricted(db_session: Session) -> None:
    """Реальный security-фикс этого этапа: раньше owner (и вообще ЛЮБОЙ
    approved_active источник) не проверялся по sensitivity вовсе."""
    from app.db.models.auth_v2 import ExternalIdentity

    identity = ExternalIdentity(
        provider="google", issuer="https://accounts.google.com", subject="g6-7-owner-sub",
        email="g6-7-owner@example.com", email_verified=True, status="active",
    )
    db_session.add(identity)
    db_session.flush()
    ctx = policy.build_context(db_session, role="owner", identity_id=identity.id)
    assert ctx.allow_restricted is True
    assert ctx.allow_highly_restricted is True


def test_highly_restricted_source_excluded_without_permission(db_session: Session) -> None:
    from app.integrations.mcp_v2 import catalog_tools

    source = PyrusSource(
        source_type=SourceType.FORM, pyrus_source_id="g6.7-hr-test", name="G6.7 highly restricted test source",
        enabled=True, sensitivity=Sensitivity.HIGHLY_RESTRICTED,
        governance_status=SourceGovernanceStatus.APPROVED_ACTIVE,
    )
    db_session.add(source)
    db_session.flush()

    ctx_denied = policy.AuthorizationContext(
        identity_id=None, issuer=None, subject=None, verified_email=None, role="viewer", invite_id=None,
        allowed_domains=policy.ALL, allowed_sources=policy.ALL, allowed_tools=policy.ALL,
        document_access_level="none", financial_access_level="none",
        allow_restricted=False, allow_highly_restricted=False,
    )
    details_denied = catalog_tools.get_source_details_tool(db_session, ctx_denied, source_id=source.id)
    assert details_denied is not None
    assert details_denied["available_to_user"] is False

    ctx_allowed = policy.AuthorizationContext(
        identity_id=None, issuer=None, subject=None, verified_email=None, role="owner_full", invite_id=None,
        allowed_domains=policy.ALL, allowed_sources=policy.ALL, allowed_tools=policy.ALL,
        document_access_level="policy_only", financial_access_level="role_gated",
        allow_restricted=True, allow_highly_restricted=True,
    )
    details_allowed = catalog_tools.get_source_details_tool(db_session, ctx_allowed, source_id=source.id)
    assert details_allowed is not None
    assert details_allowed["available_to_user"] is True


def test_verify_api_key_bearer_sets_context(db_session: Session) -> None:
    """Middleware-хелпер (app.integrations.mcp_v2.security_v2), db-injected
    — реальный HTTP/ASGI путь занят singleton'ом в test_g6_2_auth0.py."""
    from app.integrations.mcp_v2.context import (
        get_current_api_key_context,
        set_current_api_key_context,
    )
    from app.integrations.mcp_v2.security_v2 import verify_api_key_bearer

    settings = _settings()
    _row, full_key = create_api_key(
        db_session, name="mw-unit-test", role="owner_full", service_principal="test", created_by="test",
        allowed_tools=["ALL"], settings=settings,
    )
    db_session.commit()
    try:
        ok = verify_api_key_bearer(full_key, None, settings=settings, db=db_session)
        assert ok is True
        ctx = get_current_api_key_context()
        assert ctx is not None
        assert ctx.role == "owner_full"
        assert ctx.allowed_tools == policy.ALL

        assert verify_api_key_bearer("garbage", None, settings=settings, db=db_session) is False
    finally:
        set_current_api_key_context(None)


def test_source_scope_diagnostics_excludes_pending_review_even_for_all_scope(db_session: Session) -> None:
    """Реальная регрессия: найдена владельцем в живом ChatGPT-ответе
    (get_company_overview показал available_source_count=30, а
    get_connection_info/list_available_sources — 28). Причина: query_scope.
    py::get_source_scope_diagnostics считал available=enabled для scope=ALL,
    не фильтруя по governance_status — enabled=true pending_review источники
    (в проде: id=85 CRM, id=19 "C|G Контрагенты") ошибочно засчитывались."""
    from app.integrations.mcp_v2.context import set_current_api_key_context
    from app.services.auth.query_scope import get_source_scope_diagnostics

    approved = PyrusSource(
        source_type=SourceType.FORM, pyrus_source_id="g6.7-diag-approved", name="G6.7 diag approved",
        enabled=True, sensitivity=Sensitivity.INTERNAL, governance_status=SourceGovernanceStatus.APPROVED_ACTIVE,
    )
    pending_but_enabled = PyrusSource(
        source_type=SourceType.FORM, pyrus_source_id="g6.7-diag-pending", name="G6.7 diag pending enabled",
        enabled=True, sensitivity=Sensitivity.INTERNAL, governance_status=SourceGovernanceStatus.PENDING_REVIEW,
    )
    db_session.add_all([approved, pending_but_enabled])
    db_session.flush()

    ctx = policy.AuthorizationContext(
        identity_id=None, issuer="api_key", subject="api_key:test", verified_email=None,
        role="owner_full", invite_id=None,
        allowed_domains=policy.ALL, allowed_sources=policy.ALL, allowed_tools=policy.ALL,
        document_access_level="policy_only", financial_access_level="role_gated",
        allow_restricted=True, allow_highly_restricted=True,
    )
    set_current_api_key_context(ctx)
    try:
        diag = get_source_scope_diagnostics(db_session, "owner_full", external_identity_id=None)
    finally:
        set_current_api_key_context(None)

    # enabled_source_count включает pending_but_enabled (честный сырой
    # счётчик "сколько синхронизируется"); available_source_count должен
    # считать ТОЛЬКО approved-источники — сверяем с прямым SQL-запросом,
    # а не с magic number (в БД уже могут быть другие enabled-источники).
    expected_available = db_session.execute(
        select(func.count()).select_from(PyrusSource).where(
            PyrusSource.enabled.is_(True),
            PyrusSource.governance_status.in_(
                (SourceGovernanceStatus.APPROVED_ACTIVE, SourceGovernanceStatus.APPROVED_LOW_ACTIVITY)
            ),
        )
    ).scalar()
    assert diag["available_source_count"] == expected_available
    assert diag["enabled_source_count"] > diag["available_source_count"]
