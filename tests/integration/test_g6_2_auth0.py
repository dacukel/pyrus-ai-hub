"""Этап G6.2, раздел 14/15: Auth0 access token validation — ТОЛЬКО synthetic
JWKS/JWT fixtures (RSA-ключи генерируются в памяти теста, не Git, не
реальный Auth0 tenant). Реальные токены никогда не создаются и не
используются здесь."""

import datetime
import time
from typing import Any

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.models.auth_v2 import AuthorizedUserInvite
from app.services.auth.auth0_validator import (
    Auth0InsufficientScopeError,
    Auth0TokenError,
    validate_auth0_access_token,
)

_ISSUER = "https://test-tenant.auth0.com/"
_AUDIENCE = "https://mcp-v2.pyrus-ai-hub.internal/"
_NAMESPACE = "https://pyrus-ai-hub.internal"

RsaKeys = dict[str, rsa.RSAPrivateKey]


@pytest.fixture(scope="module")
def rsa_keys() -> RsaKeys:
    """Два ключа (key-a/key-b) — для теста JWKS key rotation (раздел 14)."""
    key_a = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_b = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return {"key-a": key_a, "key-b": key_b}


@pytest.fixture
def auth0_settings() -> Settings:
    return Settings(
        _env_file=None,
        auth_provider="auth0",
        auth0_domain="test-tenant.auth0.com",
        auth0_issuer=_ISSUER,
        auth0_audience=_AUDIENCE,
        auth0_jwks_url=f"{_ISSUER}.well-known/jwks.json",
        auth0_required_scopes="mcp:read",
        auth0_clock_skew_seconds=60,
        auth0_claim_namespace=_NAMESPACE,
        oidc_owner_emails="owner-g6-2@example.com",
    )


class _FakeSigningKey:
    def __init__(self, key: Any) -> None:
        self.key = key


class _FakeJWKClient:
    def __init__(self, keys_by_kid: RsaKeys) -> None:
        self._keys = keys_by_kid

    def get_signing_key_from_jwt(self, token: str) -> _FakeSigningKey:
        header = pyjwt.get_unverified_header(token)
        kid = header.get("kid") or ""
        key = self._keys.get(kid)
        if key is None:
            raise pyjwt.PyJWKClientError(f"unknown kid {kid}")
        return _FakeSigningKey(key.public_key())


@pytest.fixture(autouse=True)
def _patch_jwk_client(monkeypatch: pytest.MonkeyPatch, rsa_keys: RsaKeys) -> None:
    fake_client = _FakeJWKClient(rsa_keys)
    monkeypatch.setattr(
        "app.services.auth.auth0_validator._get_jwk_client",
        lambda jwks_url: fake_client,
    )


def _now_ts() -> int:
    return int(time.time())


def _make_token(
    signing_key: rsa.RSAPrivateKey,
    *,
    kid: str = "key-a",
    issuer: str = _ISSUER,
    audience: str = _AUDIENCE,
    subject: str = "auth0|owner-subject-1",
    scope: str = "mcp:read",
    email: str | None = "owner-g6-2@example.com",
    email_verified: bool | None = True,
    hosted_domain: str | None = "example.com",
    exp_offset: int = 3600,
    iat_offset: int = 0,
    nbf_offset: int | None = None,
) -> str:
    now = _now_ts()
    claims: dict[str, Any] = {
        "iss": issuer,
        "aud": audience,
        "sub": subject,
        "scope": scope,
        "exp": now + exp_offset,
        "iat": now + iat_offset,
    }
    if nbf_offset is not None:
        claims["nbf"] = now + nbf_offset
    if email is not None:
        claims[f"{_NAMESPACE}/claims/email"] = email
    if email_verified is not None:
        claims[f"{_NAMESPACE}/claims/email_verified"] = email_verified
    if hosted_domain is not None:
        claims[f"{_NAMESPACE}/claims/hd"] = hosted_domain
    return pyjwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": kid})


# --- validate_auth0_access_token: core scenarios (раздел 14) -------------


def test_valid_owner_token_validates(rsa_keys: RsaKeys, auth0_settings: Settings) -> None:
    token = _make_token(rsa_keys["key-a"])
    result = validate_auth0_access_token(token, settings=auth0_settings)
    assert result.subject == "auth0|owner-subject-1"
    assert result.email == "owner-g6-2@example.com"
    assert result.email_verified is True
    assert result.hosted_domain == "example.com"
    assert "mcp:read" in result.scopes


def test_invalid_signature_rejected(rsa_keys: RsaKeys, auth0_settings: Settings) -> None:
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = _make_token(other_key, kid="key-a")  # подписан НЕ тем ключом, что заявлен в kid
    with pytest.raises(Auth0TokenError):
        validate_auth0_access_token(token, settings=auth0_settings)


def test_wrong_issuer_rejected(rsa_keys: RsaKeys, auth0_settings: Settings) -> None:
    token = _make_token(rsa_keys["key-a"], issuer="https://attacker.example.com/")
    with pytest.raises(Auth0TokenError):
        validate_auth0_access_token(token, settings=auth0_settings)


def test_wrong_audience_rejected(rsa_keys: RsaKeys, auth0_settings: Settings) -> None:
    token = _make_token(rsa_keys["key-a"], audience="https://someone-elses-api.example.com/")
    with pytest.raises(Auth0TokenError):
        validate_auth0_access_token(token, settings=auth0_settings)


def test_expired_token_rejected(rsa_keys: RsaKeys, auth0_settings: Settings) -> None:
    token = _make_token(rsa_keys["key-a"], exp_offset=-3600)
    with pytest.raises(Auth0TokenError):
        validate_auth0_access_token(token, settings=auth0_settings)


def test_not_yet_valid_token_rejected(rsa_keys: RsaKeys, auth0_settings: Settings) -> None:
    token = _make_token(rsa_keys["key-a"], nbf_offset=3600)
    with pytest.raises(Auth0TokenError):
        validate_auth0_access_token(token, settings=auth0_settings)


def test_missing_scope_raises_insufficient_scope_not_generic_error(
    rsa_keys: RsaKeys, auth0_settings: Settings
) -> None:
    token = _make_token(rsa_keys["key-a"], scope="mcp:something_else")
    with pytest.raises(Auth0InsufficientScopeError):
        validate_auth0_access_token(token, settings=auth0_settings)


def test_malformed_bearer_rejected(auth0_settings: Settings) -> None:
    with pytest.raises(Auth0TokenError):
        validate_auth0_access_token("not-a-jwt-at-all", settings=auth0_settings)


def test_jwks_key_rotation_both_old_and_new_key_validate(rsa_keys: RsaKeys, auth0_settings: Settings) -> None:
    """Раздел 14: JWKS key rotation — токены, подписанные и старым (key-a),
    и новым (key-b) ключом, оба валидны, пока оба присутствуют в JWKS."""
    token_old = _make_token(rsa_keys["key-a"], kid="key-a")
    token_new = _make_token(rsa_keys["key-b"], kid="key-b")
    assert validate_auth0_access_token(token_old, settings=auth0_settings).subject
    assert validate_auth0_access_token(token_new, settings=auth0_settings).subject


def test_unknown_kid_rejected(rsa_keys: RsaKeys, auth0_settings: Settings) -> None:
    token = _make_token(rsa_keys["key-a"], kid="key-never-existed")
    with pytest.raises(Auth0TokenError):
        validate_auth0_access_token(token, settings=auth0_settings)


def test_auth_provider_not_auth0_raises() -> None:
    settings = Settings(_env_file=None, auth_provider="none")
    with pytest.raises(Auth0TokenError):
        validate_auth0_access_token("irrelevant", settings=settings)


def test_missing_auth0_config_raises() -> None:
    settings = Settings(_env_file=None, auth_provider="auth0")  # jwks_url/issuer/audience всё пусто
    with pytest.raises(Auth0TokenError):
        validate_auth0_access_token("irrelevant", settings=settings)


# --- identity resolution через реальный validated token (раздел 9) -------


def test_verified_allowlisted_token_grants_owner_role(
    rsa_keys: RsaKeys, auth0_settings: Settings, db_session: Session
) -> None:
    from app.integrations.mcp_v2.security_v2 import resolve_role_for_validated_token

    token = _make_token(rsa_keys["key-a"], subject="auth0|unique-owner-sub-1")
    validated = validate_auth0_access_token(token, settings=auth0_settings)
    role = resolve_role_for_validated_token(validated, auth0_settings, db=db_session)
    assert role == "owner"


def test_unverified_email_does_not_grant_owner(
    rsa_keys: RsaKeys, auth0_settings: Settings, db_session: Session
) -> None:
    from app.integrations.mcp_v2.security_v2 import resolve_role_for_validated_token

    token = _make_token(rsa_keys["key-a"], subject="auth0|unverified-sub-1", email_verified=False)
    validated = validate_auth0_access_token(token, settings=auth0_settings)
    role = resolve_role_for_validated_token(validated, auth0_settings, db=db_session)
    assert role is None


def test_email_not_in_allowlist_does_not_grant_owner(
    rsa_keys: RsaKeys, auth0_settings: Settings, db_session: Session
) -> None:
    from app.integrations.mcp_v2.security_v2 import resolve_role_for_validated_token

    token = _make_token(rsa_keys["key-a"], subject="auth0|stranger-sub-1", email="stranger@example.com")
    validated = validate_auth0_access_token(token, settings=auth0_settings)
    role = resolve_role_for_validated_token(validated, auth0_settings, db=db_session)
    assert role is None


def test_wrong_hosted_domain_does_not_grant_owner_when_restricted(rsa_keys: RsaKeys, db_session: Session) -> None:
    from app.integrations.mcp_v2.security_v2 import resolve_role_for_validated_token

    settings = Settings(
        _env_file=None, auth_provider="auth0", auth0_domain="test-tenant.auth0.com", auth0_issuer=_ISSUER,
        auth0_audience=_AUDIENCE, auth0_jwks_url=f"{_ISSUER}.well-known/jwks.json",
        auth0_claim_namespace=_NAMESPACE, oidc_owner_emails="domain-restricted-owner@example.com",
        oidc_allowed_domains="only-this-domain.example",
    )
    token = _make_token(
        rsa_keys["key-a"], subject="auth0|domain-restricted-sub-1",
        email="domain-restricted-owner@example.com", hosted_domain="example.com",
    )
    validated = validate_auth0_access_token(token, settings=settings)
    role = resolve_role_for_validated_token(validated, settings, db=db_session)
    assert role is None


def test_disabled_identity_loses_role_even_if_previously_owner(
    rsa_keys: RsaKeys, auth0_settings: Settings, db_session: Session
) -> None:
    from app.services.auth.identity import (
        get_active_roles_for_identity,
        get_or_create_external_identity,
    )

    identity = get_or_create_external_identity(
        db_session, provider="auth0", issuer=_ISSUER, subject="auth0|to-be-disabled-1",
        email="owner-g6-2@example.com", email_verified=True, hosted_domain="example.com",
        settings=auth0_settings,
    )
    assert "owner" in get_active_roles_for_identity(db_session, identity)
    identity.status = "disabled"
    identity.disabled_at = datetime.datetime.now(datetime.UTC)
    db_session.flush()
    assert get_active_roles_for_identity(db_session, identity) == []


def test_revoked_role_assignment_removes_access(
    rsa_keys: RsaKeys, auth0_settings: Settings, db_session: Session
) -> None:
    from sqlalchemy import select

    from app.db.models.auth_v2 import UserRoleAssignment
    from app.services.auth.identity import (
        get_active_roles_for_identity,
        get_or_create_external_identity,
    )

    identity = get_or_create_external_identity(
        db_session, provider="auth0", issuer=_ISSUER, subject="auth0|to-be-revoked-1",
        email="owner-g6-2@example.com", email_verified=True, hosted_domain="example.com",
        settings=auth0_settings,
    )
    assert "owner" in get_active_roles_for_identity(db_session, identity)
    assignment = db_session.execute(
        select(UserRoleAssignment).where(UserRoleAssignment.external_identity_id == identity.id)
    ).scalar_one()
    assignment.revoked_at = datetime.datetime.now(datetime.UTC)
    db_session.flush()
    assert get_active_roles_for_identity(db_session, identity) == []


# --- MCP v2 middleware / protocol (раздел 11/15) --------------------------


def test_mcp_v2_protected_resource_metadata_shape() -> None:
    from app.integrations.mcp_v2.security_v2 import _protected_resource_metadata

    settings = Settings(
        _env_file=None, auth_provider="auth0", auth0_issuer=_ISSUER, auth0_audience=_AUDIENCE,
        auth0_required_scopes="mcp:read,mcp:owner",
    )
    metadata = _protected_resource_metadata(settings)
    assert metadata["resource"] == _AUDIENCE
    assert metadata["authorization_servers"] == [_ISSUER]
    assert set(metadata["scopes_supported"]) == {"mcp:read", "mcp:owner"}
    assert metadata["bearer_methods_supported"] == ["header"]


def test_mcp_v2_asgi_app_protocol_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    """Раздел 11/15: healthz, well-known metadata, disabled->503, missing
    auth->401 — все сценарии объединены в ОДИН TestClient/app instance.
    FastMCP's StreamableHTTPSessionManager — module-level singleton внутри
    app/integrations/mcp_v2/server.py, `.run()` можно вызвать только один
    раз за lifetime процесса (RuntimeError при повторном входе в отдельные
    TestClient на отдельный build_asgi_app() — реально найдено при первом
    прогоне этого файла), поэтому здесь — один app instance на весь файл,
    несколько запросов подряд."""
    from starlette.testclient import TestClient

    from app.core.config import get_settings
    from app.integrations.mcp_v2.server import build_asgi_app

    settings = get_settings()
    # Раздел 12 (продолжение G6.4, найдено tunnel-client doctor --explain
    # против живого Tunnel v2): RFC 9728 требует well-known metadata по
    # пути РЕСУРСА, если canonical resource URI имеет непустой path
    # (наш — https://.../mcp), не только по origin-корню — иначе OAuth
    # discovery через Secure MCP Tunnel падает с 'protected resource
    # metadata missing resource'. Установлено ДО build_asgi_app(), т.к.
    # маршрут регистрируется один раз при сборке ASGI-приложения.
    monkeypatch.setattr(settings, "auth0_audience", "https://pyrus-ai-hub.example.invalid/mcp")
    app = build_asgi_app()
    with TestClient(app) as client:
        resp = client.get("/healthz")
        assert resp.status_code == 200

        resp = client.get("/.well-known/oauth-protected-resource")
        assert resp.status_code == 200
        assert "resource" in resp.json()

        resp = client.get("/.well-known/oauth-protected-resource/mcp")
        assert resp.status_code == 200
        assert resp.json()["resource"] == "https://pyrus-ai-hub.example.invalid/mcp"

        monkeypatch.setattr(settings, "enable_mcp_v2", False)
        resp = client.post("/mcp", json={}, headers={"Authorization": "Bearer whatever"})
        assert resp.status_code == 503

        monkeypatch.setattr(settings, "enable_mcp_v2", True)
        monkeypatch.setattr(settings, "mcp_v2_internal_token", "test-internal-token-value")
        resp = client.post("/mcp", json={})
        assert resp.status_code == 401
        assert "WWW-Authenticate" in resp.headers
        assert "resource_metadata" in resp.headers["WWW-Authenticate"]


def test_mcp_v2_context_starts_clean() -> None:
    """Внутренний токен открывает транспорт, но НЕ выдаёт роль — role-gated
    инструменты остаются access_denied (раздел 12/13)."""
    from app.integrations.mcp_v2.context import get_current_role

    assert get_current_role() is None


# --- authorized_user_invites: внешние приглашённые пользователи ----------


def _make_invite(
    db: Session,
    *,
    email: str = "external-user@personal-example.com",
    provider: str = "auth0",
    role: str = "owners_office",
    status: str = "pending",
    expires_in_days: int = 30,
    allowed_sources: list | None = None,
    allowed_domains: list | None = None,
) -> AuthorizedUserInvite:
    invite = AuthorizedUserInvite(
        expected_email=email.strip().lower(),
        expected_provider=provider,
        assigned_role=role,
        allowed_domains=allowed_domains if allowed_domains is not None else [],
        allowed_sources=allowed_sources if allowed_sources is not None else [],
        allowed_tools=[],
        document_access_level="none",
        financial_access_level="none",
        status=status,
        expires_at=datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=expires_in_days),
        created_by="test:owner",
    )
    db.add(invite)
    db.flush()
    return invite


def test_matching_invite_grants_assigned_role_on_first_login(auth0_settings: Settings, db_session: Session) -> None:
    """Раздел: полный auth0-flow тестируется отдельно (resolve_role_for_
    validated_token открывает СВОЮ SessionLocal(), не видит несохранённые
    строки db_session-фикстуры — намеренная транзакционная изоляция
    тестов, найдено при разработке). Здесь проверяется сама логика
    назначения роли из invite напрямую через identity.py + db_session."""
    from app.services.auth.identity import (
        get_active_roles_for_identity,
        get_or_create_external_identity,
    )

    _make_invite(db_session, email="invited1@personal-example.com")
    identity = get_or_create_external_identity(
        db_session, provider="auth0", issuer=_ISSUER, subject="auth0|invited-sub-1",
        email="invited1@personal-example.com", email_verified=True, hosted_domain="personal-example.com",
        settings=auth0_settings,
    )
    assert get_active_roles_for_identity(db_session, identity) == ["owners_office"]


def test_invite_marks_accepted_after_first_login(auth0_settings: Settings, db_session: Session) -> None:
    from app.services.auth.identity import get_or_create_external_identity

    invite = _make_invite(db_session, email="invited2@personal-example.com")
    get_or_create_external_identity(
        db_session, provider="auth0", issuer=_ISSUER, subject="auth0|invited-sub-2",
        email="invited2@personal-example.com", email_verified=True, hosted_domain="personal-example.com",
        settings=auth0_settings,
    )
    assert invite.status == "active"
    assert invite.accepted_identity_id is not None
    assert invite.accepted_at is not None


def test_no_matching_invite_grants_no_role(
    rsa_keys: RsaKeys, auth0_settings: Settings, db_session: Session
) -> None:
    from app.integrations.mcp_v2.security_v2 import resolve_role_for_validated_token

    token = _make_token(
        rsa_keys["key-a"], subject="auth0|no-invite-sub-1", email="no-invite-at-all@personal-example.com",
    )
    validated = validate_auth0_access_token(token, settings=auth0_settings)
    role = resolve_role_for_validated_token(validated, auth0_settings, db=db_session)
    assert role is None


def test_expired_invite_grants_no_role_and_marks_expired(auth0_settings: Settings, db_session: Session) -> None:
    from app.services.auth.identity import (
        get_active_roles_for_identity,
        get_or_create_external_identity,
    )

    invite = _make_invite(db_session, email="expired-invite@personal-example.com", expires_in_days=-1)
    identity = get_or_create_external_identity(
        db_session, provider="auth0", issuer=_ISSUER, subject="auth0|expired-invite-sub-1",
        email="expired-invite@personal-example.com", email_verified=True, hosted_domain="personal-example.com",
        settings=auth0_settings,
    )
    assert get_active_roles_for_identity(db_session, identity) == []
    assert invite.status == "expired"


def test_invite_provider_mismatch_grants_no_role(auth0_settings: Settings, db_session: Session) -> None:
    from app.services.auth.identity import (
        get_active_roles_for_identity,
        get_or_create_external_identity,
    )

    _make_invite(db_session, email="wrong-provider@personal-example.com", provider="google-direct")
    identity = get_or_create_external_identity(
        db_session, provider="auth0", issuer=_ISSUER, subject="auth0|wrong-provider-sub-1",
        email="wrong-provider@personal-example.com", email_verified=True, hosted_domain="personal-example.com",
        settings=auth0_settings,
    )
    assert get_active_roles_for_identity(db_session, identity) == []


def test_invite_can_never_grant_owner_role_even_if_configured(auth0_settings: Settings, db_session: Session) -> None:
    """Раздел 'РОЛЬ ВНЕШНЕГО ПОЛЬЗОВАТЕЛЯ': 'не назначай внешнему
    пользователю роль owner автоматически' — даже если кто-то по ошибке
    создаст invite с assigned_role='owner', код НЕ должен её выдать."""
    from app.services.auth.identity import (
        get_active_roles_for_identity,
        get_or_create_external_identity,
    )

    _make_invite(db_session, email="tries-to-be-owner@personal-example.com", role="owner")
    identity = get_or_create_external_identity(
        db_session, provider="auth0", issuer=_ISSUER, subject="auth0|tries-owner-sub-1",
        email="tries-to-be-owner@personal-example.com", email_verified=True, hosted_domain="personal-example.com",
        settings=auth0_settings,
    )
    assert get_active_roles_for_identity(db_session, identity) == []


def test_invite_scoped_source_permission_overrides_role_level(db_session: Session) -> None:
    """Раздел 12: приглашённый пользователь видит ТОЛЬКО источники из
    своего invite, даже если у роли owners_office когда-нибудь появится
    более широкий role-level грант."""
    from app.services.auth.query_scope import get_allowed_source_ids

    invite = _make_invite(
        db_session, email="scoped-user@personal-example.com", status="active", allowed_sources=[18, 97],
    )
    from app.services.auth.identity import get_or_create_external_identity

    identity = get_or_create_external_identity(
        db_session, provider="auth0", issuer=_ISSUER, subject="auth0|scoped-user-sub-1",
        email="scoped-user@personal-example.com", email_verified=False,  # роль не важна для этого теста
    )
    invite.accepted_identity_id = identity.id
    db_session.flush()

    scope = get_allowed_source_ids(db_session, "owners_office", external_identity_id=identity.id)
    assert scope == {18, 97}


def test_invite_empty_allowed_sources_is_deny_all(db_session: Session) -> None:
    from app.services.auth.identity import get_or_create_external_identity
    from app.services.auth.query_scope import get_allowed_source_ids

    invite = _make_invite(
        db_session, email="no-sources-user@personal-example.com", status="active", allowed_sources=[],
    )
    identity = get_or_create_external_identity(
        db_session, provider="auth0", issuer=_ISSUER, subject="auth0|no-sources-sub-1",
        email="no-sources-user@personal-example.com", email_verified=False,
    )
    invite.accepted_identity_id = identity.id
    db_session.flush()

    scope = get_allowed_source_ids(db_session, "owners_office", external_identity_id=identity.id)
    assert scope is None  # deny-all, не "проверка не применялась"
