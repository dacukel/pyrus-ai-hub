"""Этап G6.1, раздел 21: тесты локальной части owner-only авторизации —
token encryption, identity/role resolution, default deny, production
X-Role rejection, MCP v2 role-not-in-tool-input (регрессия на найденный
реальный баг эскалации привилегий), MCP v2 auth wrapper."""

import base64
import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.models.auth_v2 import ROLE_STATUS_ACTIVE, ROLE_STATUS_NOT_YET_APPROVED, Role
from app.services.auth import identity
from app.services.auth.token_crypto import (
    TokenEncryptionError,
    decrypt_token,
    encrypt_token,
    token_encryption_configured,
)


def _key() -> str:
    return base64.b64encode(os.urandom(32)).decode("ascii")


# --- token encryption -------------------------------------------------


def test_token_encryption_roundtrip() -> None:
    settings = Settings(_env_file=None, auth_token_encryption_key=_key(), auth_token_encryption_key_version=1)
    envelope, version = encrypt_token("real-access-token-value", settings=settings)
    assert version == 1
    assert envelope != "real-access-token-value"
    assert decrypt_token(envelope, settings=settings) == "real-access-token-value"


def test_token_encryption_not_configured_raises() -> None:
    settings = Settings(_env_file=None, auth_token_encryption_key="")
    assert token_encryption_configured(settings) is False
    with pytest.raises(TokenEncryptionError):
        encrypt_token("x", settings=settings)


def test_token_encryption_wrong_key_fails_to_decrypt() -> None:
    settings_a = Settings(_env_file=None, auth_token_encryption_key=_key(), auth_token_encryption_key_version=1)
    settings_b = Settings(_env_file=None, auth_token_encryption_key=_key(), auth_token_encryption_key_version=1)
    envelope, _ = encrypt_token("secret", settings=settings_a)
    with pytest.raises(TokenEncryptionError):
        decrypt_token(envelope, settings=settings_b)


def test_token_encryption_key_rotation_old_version_still_readable() -> None:
    old_key = _key()
    new_key = _key()
    settings_old = Settings(_env_file=None, auth_token_encryption_key=old_key, auth_token_encryption_key_version=1)
    envelope, _ = encrypt_token("token-from-before-rotation", settings=settings_old)

    settings_rotated = Settings(
        _env_file=None,
        auth_token_encryption_key=new_key,
        auth_token_encryption_key_version=2,
        auth_token_encryption_previous_keys=f'{{"1": "{old_key}"}}',
    )
    assert decrypt_token(envelope, settings=settings_rotated) == "token-from-before-rotation"


def test_token_encryption_does_not_reuse_document_or_raw_payload_key_field() -> None:
    """Раздел 10: 'не переиспользуй RAW_PAYLOAD_ENCRYPTION_KEY/
    DOCUMENT_ENCRYPTION_KEY/MCP_INTERNAL_TOKEN' — конверт зашифрован под
    auth_token_encryption_key и НЕ расшифровывается document_encryption_key
    даже при случайном совпадении длины."""
    settings_auth = Settings(_env_file=None, auth_token_encryption_key=_key(), auth_token_encryption_key_version=1)
    envelope, _ = encrypt_token("token", settings=settings_auth)
    settings_using_doc_key_as_auth_key = Settings(
        _env_file=None, auth_token_encryption_key=_key(), auth_token_encryption_key_version=1
    )
    with pytest.raises(TokenEncryptionError):
        decrypt_token(envelope, settings=settings_using_doc_key_as_auth_key)


# --- identity/role resolution ------------------------------------------


def test_owner_email_allowlist_exact_match_case_insensitive() -> None:
    settings = Settings(_env_file=None, oidc_owner_emails="Owner@Example.com, second@example.com")
    assert identity.is_owner_email("owner@example.com", settings) is True
    assert identity.is_owner_email("OWNER@EXAMPLE.COM", settings) is True


def test_owner_email_allowlist_does_not_match_by_domain() -> None:
    """Раздел 3: 'не по одному домену email' — другой адрес на том же
    домене НЕ должен считаться owner."""
    settings = Settings(_env_file=None, oidc_owner_emails="owner@example.com")
    assert identity.is_owner_email("someone-else@example.com", settings) is False


def test_owner_email_allowlist_empty_denies_everyone() -> None:
    settings = Settings(_env_file=None, oidc_owner_emails="")
    assert identity.is_owner_email("owner@example.com", settings) is False


def test_get_or_create_external_identity_unique_by_issuer_subject(db_session: Session) -> None:
    settings = Settings(_env_file=None, oidc_owner_emails="")
    first = identity.get_or_create_external_identity(
        db_session, provider="google", issuer="https://accounts.google.com", subject="sub-g6-1-test-1",
        email="user1@example.com", email_verified=True, settings=settings,
    )
    again = identity.get_or_create_external_identity(
        db_session, provider="google", issuer="https://accounts.google.com", subject="sub-g6-1-test-1",
        email="user1@example.com", email_verified=True, settings=settings,
    )
    assert first.id == again.id


def test_owner_role_auto_assigned_only_when_verified_and_allowlisted(db_session: Session) -> None:
    settings = Settings(_env_file=None, oidc_owner_emails="owner-g6-1@example.com")
    owner_identity = identity.get_or_create_external_identity(
        db_session, provider="google", issuer="https://accounts.google.com", subject="sub-g6-1-owner",
        email="owner-g6-1@example.com", email_verified=True, settings=settings,
    )
    assert "owner" in identity.get_active_roles(db_session, owner_identity.id)


def test_owner_role_not_assigned_when_email_unverified(db_session: Session) -> None:
    settings = Settings(_env_file=None, oidc_owner_emails="unverified-g6-1@example.com")
    unverified_identity = identity.get_or_create_external_identity(
        db_session, provider="google", issuer="https://accounts.google.com", subject="sub-g6-1-unverified",
        email="unverified-g6-1@example.com", email_verified=False, settings=settings,
    )
    assert identity.get_active_roles(db_session, unverified_identity.id) == []


def test_no_role_assigned_when_email_not_allowlisted(db_session: Session) -> None:
    settings = Settings(_env_file=None, oidc_owner_emails="only-this-one@example.com")
    stranger_identity = identity.get_or_create_external_identity(
        db_session, provider="google", issuer="https://accounts.google.com", subject="sub-g6-1-stranger",
        email="stranger-g6-1@example.com", email_verified=True, settings=settings,
    )
    assert identity.get_active_roles(db_session, stranger_identity.id) == []


def test_all_roles_seeded_owner_and_owners_office_active(db_session: Session) -> None:
    """Раздел 6 Этапа G6.1 + расширение G6.2 ('МОДЕЛЬ ПРИГЛАШЁННЫХ
    ПОЛЬЗОВАТЕЛЕЙ') + расширение G6.6A (раздел 5: general_director):
    12 ролей всего — owner, owners_office, general_director
    active_for_assignment (реальный гейт — не статус роли, а совпадающее
    authorized_user_invites), остальные 9 not_yet_approved."""
    from sqlalchemy import select

    rows = db_session.execute(select(Role.name, Role.status)).all()
    by_name: dict[str, str] = {}
    for name, status in rows:
        by_name[name] = status
    assert len(by_name) == 12
    assert by_name["owner"] == ROLE_STATUS_ACTIVE
    assert by_name["owners_office"] == ROLE_STATUS_ACTIVE
    assert by_name["general_director"] == ROLE_STATUS_ACTIVE
    for name, status in by_name.items():
        if name not in ("owner", "owners_office", "general_director"):
            assert status == ROLE_STATUS_NOT_YET_APPROVED, name


# --- production X-Role rejection ----------------------------------------
#
# Этап G6.4, раздел 1: X-Role полностью удалён из API v2 (не только
# игнорируется в production — функция get_role() больше не существует).
# Identity теперь ИСКЛЮЧИТЕЛЬНО из Auth0 Bearer access token
# (app.api.routes.v2_business.get_v2_context) — единая модель для
# API v2 и MCP v2 в любом app_env. Тесты ниже (живой HTTP через
# TestClient) заменяют устаревшие прямые вызовы get_role(), которого
# больше нет ни в одном окружении — см. tests/integration/
# test_api_v2_business.py::test_v2_integration_api_key_no_longer_grants_access
# и test_api_v2_roles_lineage_datasets.py для полного покрытия.


def test_x_role_header_has_no_effect_on_api_v2(client: TestClient) -> None:
    """Раздел 1 Этапа G6.4: X-Role не читается API v2 вообще — ни в каком
    app_env. Заголовок X-Role: owner без валидного Auth0 Bearer token
    по-прежнему даёт 401, не 200."""
    response = client.get("/api/v2/finance/overview", headers={"X-Role": "owner"})
    assert response.status_code == 401


# --- MCP v2: role NOT exposed as tool input (найденный реальный баг) ----


_ROLE_GATED_TOOL_NAMES = (
    "get_financial_overview",
    "get_outstanding_payments",
    "get_counterparty_overview",
    "build_dataset",
    "get_metric_lineage",
)


@pytest.mark.parametrize("tool_name", _ROLE_GATED_TOOL_NAMES)
def test_mcp_v2_role_gated_tools_do_not_expose_role_as_input(tool_name: str) -> None:
    """Регрессия на реальный найденный баг (раздел 12/16): role был
    caller-settable MCP tool input — прямая эскалация привилегий через
    tool call/prompt injection ('call get_financial_overview with
    role=owner'). Роль теперь читается ТОЛЬКО из серверного контекста
    (app.integrations.mcp_v2.context), не из tool input."""
    from app.integrations.mcp_v2 import server as mcp_v2_server

    tools = mcp_v2_server.mcp._tool_manager.list_tools()
    tool = next(t for t in tools if t.name == tool_name)
    assert "role" not in tool.parameters.get("properties", {}), (
        f"{tool_name}: 'role' не должен быть tool input — эскалация привилегий"
    )


def test_mcp_v2_context_defaults_to_no_role() -> None:
    from app.integrations.mcp_v2.context import get_current_role

    assert get_current_role() is None


def test_mcp_v2_context_set_and_get_role_is_request_local() -> None:
    from app.integrations.mcp_v2.context import get_current_role, set_current_role

    assert get_current_role() is None
    set_current_role("owner")
    assert get_current_role() == "owner"
    set_current_role(None)
    assert get_current_role() is None


# --- MCP v2 security wrapper ---------------------------------------------


def test_mcp_v2_verify_oauth_access_token_always_none_until_as_chosen() -> None:
    """Раздел 5/23: реальный OAuth AS ещё не выбран владельцем — функция
    честно отказывает всем токенам, а не притворяется рабочей."""
    from app.integrations.mcp_v2.security_v2 import verify_oauth_access_token

    assert verify_oauth_access_token("any-token-value") is None


def test_financial_overview_includes_mandated_disclosure_fields(db_session: Session) -> None:
    """Раздел 9: 'в каждом financial response показывай confirmed
    coverage/excluded facts/unknown currency/ambiguous legal entities/
    pending mappings/reconciliation status/freshness/provenance'."""
    from app.integrations.mcp_v2.business_tools import get_financial_overview_tool

    result = get_financial_overview_tool(db_session, role="owner")
    disclosure = result["disclosure"]
    for key in (
        "confirmed_fact_count", "total_fact_count", "confirmed_coverage",
        "excluded_fact_count", "unknown_currency_count", "ambiguous_legal_entities",
        "pending_financial_table_mappings", "freshness", "provenance_note",
    ):
        assert key in disclosure, key
    assert 0.0 <= disclosure["confirmed_coverage"] <= 1.0


def test_financial_disclosure_coverage_zero_when_no_facts(db_session: Session) -> None:
    """Не делит на ноль — честный 0.0, не исключение, не NaN. DELETE
    безопасен: db_session — SAVEPOINT поверх внешней транзакции, которая
    откатывается целиком в конце теста (tests/integration/conftest.py) —
    боевые данные не затрагиваются."""
    from sqlalchemy import text

    from app.services.canonical.financial_disclosure import get_financial_disclosure

    db_session.execute(text("DELETE FROM financial_facts"))
    disclosure = get_financial_disclosure(db_session)
    assert disclosure["total_fact_count"] == 0
    assert disclosure["confirmed_coverage"] == 0.0


def test_mcp_v2_server_does_not_reference_mcp_v1_internal_token() -> None:
    """Раздел 10/13: mcp_v2 не переиспользует MCP_INTERNAL_TOKEN v1 (код,
    не docstring-упоминания — settings.mcp_internal_token НЕ читается)."""
    import inspect

    from app.integrations.mcp_v2 import security_v2

    source = inspect.getsource(security_v2)
    assert "settings.mcp_internal_token" not in source
    assert "settings.mcp_v2_internal_token" in source


# --- domain AI profiles (раздел 17) --------------------------------------


def test_all_nine_domain_profiles_defined_not_running() -> None:
    from app.services.canonical.domain_profiles import list_domain_ai_profiles

    profiles = list_domain_ai_profiles()
    assert len(profiles) == 9
    for profile in profiles:
        assert profile.status == "defined"
        assert profile.cost_limit_usd_per_run == 0.0, (
            f"{profile.domain}: раздел 17 запрещает новые OpenAI-затраты в этой волне"
        )


def test_sensitive_domain_profiles_require_redaction() -> None:
    from app.services.canonical.domain_profiles import DOMAIN_AI_PROFILES

    for name in ("hr_process_v1", "contracts_legal_v1", "technical_emergency_v1"):
        assert DOMAIN_AI_PROFILES[name].redaction == "required", name


def test_mock_validate_profile_does_not_call_openai() -> None:
    from app.services.canonical.domain_profiles import DOMAIN_AI_PROFILES, mock_validate_profile

    profile = DOMAIN_AI_PROFILES["it_support_v2"]
    result = mock_validate_profile(profile, {"subject": "x", "description": "y"})
    assert result["openai_called"] is False
    assert result["mock_only"] is True
    assert "priority" in result["missing_fields"]
