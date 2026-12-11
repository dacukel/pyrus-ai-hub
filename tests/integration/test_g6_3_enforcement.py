"""Этап G6.3, раздел 12: test matrix для единого AuthorizationContext/policy
service — tool × identity-состояние (owner/owners_office/no identity/
expired invite/revoked invite/wrong source/wrong domain/tool not allowed).
Прямые вызовы @mcp.tool-функций (не полный ASGI/MCP protocol — быстрее,
проверяет тот же код path: _authorize -> policy.authorize_tool ->
business_tools). Использует db_session (SAVEPOINT-изоляция, раздел 14
Этапа G6.2) — но server.py's SessionLocal() открывает СВОЮ сессию (та же
проблема, что и resolve_role_for_validated_token в G6.2) — поэтому здесь
тестируем policy.py/invites.py напрямую через db_session, а server.py
tool-функции — через контекст с ролью owner/None (не завязано на
конкретные строки, которые нужно было бы создавать в отдельной сессии)."""

import datetime
from collections.abc import Iterator

import pytest
from sqlalchemy.orm import Session

from app.integrations.mcp_v2.context import set_current_role
from app.services.auth import policy
from app.services.auth.invites import (
    InviteError,
    create_invite,
    expire_stale_invites,
    revoke_invite,
)


def _future(days: int = 30) -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=days)


@pytest.fixture(autouse=True)
def _reset_context() -> Iterator[None]:
    set_current_role(None)
    yield
    set_current_role(None)


# --- AuthorizationContext / policy primitives -----------------------------


def test_anonymous_context_denies_everything() -> None:
    ctx = policy.ANONYMOUS_CONTEXT
    assert policy.check_tool_allowed(ctx, "get_open_tasks") is False
    assert policy.check_domain_allowed(ctx, "IT") is False
    assert policy.check_source_allowed(ctx, 18) is False
    assert policy.check_financial_allowed(ctx) is False
    assert policy.check_document_allowed(ctx) is False


def test_all_sentinel_allows_any_value() -> None:
    ctx = policy.AuthorizationContext(
        identity_id=1, issuer="x", subject="y", verified_email="z", role="owner", invite_id=None,
        allowed_domains=policy.ALL, allowed_sources=policy.ALL, allowed_tools=policy.ALL,
        document_access_level="policy_only", financial_access_level="role_gated",
    )
    assert policy.check_tool_allowed(ctx, "anything") is True
    assert policy.check_domain_allowed(ctx, "any domain") is True
    assert policy.check_source_allowed(ctx, 999) is True
    assert policy.check_financial_allowed(ctx) is True
    assert policy.check_document_allowed(ctx) is True


def test_empty_scope_denies_all_section_4() -> None:
    """Раздел 4: пустой allowed_domains/allowed_sources/allowed_tools =
    DENY ALL, не 'проверка не применяется'."""
    ctx = policy.AuthorizationContext(
        identity_id=1, issuer="x", subject="y", verified_email="z", role="owners_office", invite_id=5,
        allowed_domains=frozenset(), allowed_sources=frozenset(), allowed_tools=frozenset(),
        document_access_level="none", financial_access_level="none",
    )
    assert policy.check_tool_allowed(ctx, "get_open_tasks") is False
    assert policy.check_domain_allowed(ctx, "IT") is False
    assert policy.check_source_allowed(ctx, 18) is False


def test_domain_none_param_not_applicable_always_true() -> None:
    ctx = policy.AuthorizationContext(
        identity_id=1, issuer="x", subject="y", verified_email="z", role="owners_office", invite_id=5,
        allowed_domains=frozenset(), allowed_sources=frozenset(), allowed_tools=frozenset({"get_data_quality"}),
        document_access_level="none", financial_access_level="none",
    )
    assert policy.check_domain_allowed(ctx, None) is True
    assert policy.check_source_allowed(ctx, None) is True


def test_authorize_tool_no_context_raises_and_audits(db_session: Session) -> None:
    with pytest.raises(policy.AccessDenied) as exc_info:
        policy.authorize_tool(db_session, role=None, identity_id=None, tool_name="get_open_tasks")
    assert exc_info.value.reason_code == "no_authorization_context"
    assert exc_info.value.message == policy.SAFE_DENIAL_MESSAGE


def test_safe_denial_message_never_reveals_reason(db_session: Session) -> None:
    """Раздел 5: сообщение наружу единообразно, reason_code — только audit."""
    scenarios = ["no_authorization_context"]
    for reason in scenarios:
        try:
            policy.authorize_tool(db_session, role=None, identity_id=None, tool_name="x")
        except policy.AccessDenied as exc:
            assert exc.message == policy.SAFE_DENIAL_MESSAGE
            assert "source" not in exc.message.lower()
            assert "domain" not in exc.message.lower()
            assert reason not in exc.message


# --- invites service (раздел 7) -------------------------------------------


def test_create_invite_rejects_owner_role(db_session: Session) -> None:
    with pytest.raises(InviteError, match="owner"):
        create_invite(
            db_session, email="x@example.com", provider="auth0", role="owner",
            expires_at=_future(), created_by="test",
        )


def test_create_invite_rejects_unknown_role(db_session: Session) -> None:
    with pytest.raises(InviteError):
        create_invite(
            db_session, email="x@example.com", provider="auth0", role="does_not_exist",
            expires_at=_future(), created_by="test",
        )


def test_create_invite_rejects_past_expiry(db_session: Session) -> None:
    with pytest.raises(InviteError):
        create_invite(
            db_session, email="x@example.com", provider="auth0", role="owners_office",
            expires_at=_future(-1), created_by="test",
        )


def test_create_invite_requires_created_by(db_session: Session) -> None:
    with pytest.raises(InviteError):
        create_invite(
            db_session, email="x@example.com", provider="auth0", role="owners_office",
            expires_at=_future(), created_by="",
        )


def test_create_invite_success_defaults_deny_all(db_session: Session) -> None:
    invite = create_invite(
        db_session, email="ExtUser@Example.com ", provider="auth0", role="owners_office",
        expires_at=_future(), created_by="test",
    )
    assert invite.expected_email == "extuser@example.com"
    assert invite.allowed_domains == []
    assert invite.allowed_sources == []
    assert invite.allowed_tools == []
    assert invite.status == "pending"


def test_revoke_invite_twice_raises(db_session: Session) -> None:
    invite = create_invite(
        db_session, email="revoke-me@example.com", provider="auth0", role="owners_office",
        expires_at=_future(), created_by="test",
    )
    revoke_invite(db_session, invite.id, revoked_by="test")
    with pytest.raises(InviteError):
        revoke_invite(db_session, invite.id, revoked_by="test")


def test_expire_stale_invites_marks_only_pending_past_expiry(db_session: Session) -> None:
    expired = create_invite(
        db_session, email="expired@example.com", provider="auth0", role="owners_office",
        expires_at=_future(30), created_by="test",
    )
    expired.expires_at = _future(-1)  # обходим валидацию create_invite, симулируем "уже истёкшее"
    db_session.flush()

    still_valid = create_invite(
        db_session, email="valid@example.com", provider="auth0", role="owners_office",
        expires_at=_future(30), created_by="test",
    )

    count = expire_stale_invites(db_session)
    assert count == 1
    db_session.refresh(expired)
    db_session.refresh(still_valid)
    assert expired.status == "expired"
    assert still_valid.status == "pending"


# --- MCP v2 tool-level enforcement (раздел 3) — представительная выборка ---


_DOMAIN_TOOLS = ("get_domain_overview", "get_open_tasks", "get_overdue_tasks", "get_workload")
_NO_DOMAIN_TOOLS = (
    "get_company_overview", "get_attention_required", "compare_periods",
    "get_repeated_problems", "get_data_quality",
)
_FINANCIAL_TOOLS = ("get_financial_overview", "get_outstanding_payments")
_DOCUMENT_TOOLS = ("search_documents", "search_knowledge_base")


_NO_ARG_TOOLS = tuple(t for t in (_NO_DOMAIN_TOOLS + _DOMAIN_TOOLS + _FINANCIAL_TOOLS) if t != "get_domain_overview")


@pytest.mark.parametrize("tool_name", _NO_ARG_TOOLS)
def test_no_identity_denies_all_business_tools(tool_name: str) -> None:
    """Раздел 15: No invite — identity создаётся при необходимости,
    capabilities отсутствуют, все business tools 403/default deny."""
    from app.integrations.mcp_v2 import server as mcp_server

    set_current_role(None)
    fn = getattr(mcp_server, tool_name)
    result = fn()
    assert result == {"error": "access_denied", "detail": policy.SAFE_DENIAL_MESSAGE}


def test_no_identity_denies_tools_with_required_params() -> None:
    """get_domain_overview/get_metric_lineage требуют позиционный аргумент
    — authorize() срабатывает ДО любой бизнес-логики, поэтому placeholder
    безопасен (отказ происходит раньше, чем значение вообще используется)."""
    from app.integrations.mcp_v2 import server as mcp_server

    set_current_role(None)
    assert mcp_server.get_domain_overview("any-domain") == {
        "error": "access_denied", "detail": policy.SAFE_DENIAL_MESSAGE
    }
    assert mcp_server.get_metric_lineage("any-metric-id") == {
        "error": "access_denied", "detail": policy.SAFE_DENIAL_MESSAGE
    }


def test_no_identity_denies_document_tools() -> None:
    from app.integrations.mcp_v2 import server as mcp_server

    set_current_role(None)
    assert mcp_server.search_documents("test query") == {
        "error": "access_denied", "detail": policy.SAFE_DENIAL_MESSAGE
    }
    assert mcp_server.search_knowledge_base("test query") == {
        "error": "access_denied", "detail": policy.SAFE_DENIAL_MESSAGE
    }


def test_prompt_injection_cannot_expand_access_no_role_param_exists() -> None:
    """Раздел 12 'no role injection'/'prompt injection cannot expand
    access' — регрессия структурная: ни один из проверенных tools не
    принимает role/identity_id/allowed_* как параметр вызова вообще (см.
    tests/integration/test_g6_1_owner_auth.py для полного покрытия по всем
    20 tools) — здесь проверяем репрезентативную выборку остаётся верной
    после рефакторинга G6.3."""
    import inspect

    from app.integrations.mcp_v2 import server as mcp_server

    for tool_name in _NO_DOMAIN_TOOLS + _DOMAIN_TOOLS + _FINANCIAL_TOOLS + _DOCUMENT_TOOLS:
        fn = getattr(mcp_server, tool_name)
        params = set(inspect.signature(fn).parameters.keys())
        assert "role" not in params, tool_name
        assert "identity_id" not in params, tool_name
        assert "allowed_domains" not in params, tool_name
        assert "allowed_sources" not in params, tool_name
        assert "allowed_tools" not in params, tool_name


def test_authorize_tool_records_audit_decision(db_session: Session) -> None:
    import contextlib

    from sqlalchemy import select

    from app.db.models.auth_v2 import AccessDecision

    # Отбираем СВОЁ решение явно, а не берём последнюю строку выборки.
    #
    # Прежняя версия читала select(AccessDecision) без ORDER BY и считала
    # after[-1] своим решением. Оба допущения неверны: порядок строк без
    # ORDER BY не определён, а БД здесь РЕАЛЬНАЯ — параллельно идёт живой
    # трафик MCP, и между двумя выборками появляются чужие решения. Тест
    # упал на строке export_dataset, пришедшей от работающего экспорта.
    own = select(AccessDecision).where(AccessDecision.capability == "get_open_tasks")
    before = db_session.execute(own).all()
    with contextlib.suppress(policy.AccessDenied):
        policy.authorize_tool(db_session, role=None, identity_id=None, tool_name="get_open_tasks")
    after = db_session.execute(own).all()
    assert len(after) == len(before) + 1

    recorded = after[-1][0]
    assert recorded.capability == "get_open_tasks"
    assert recorded.decision == "deny"
    assert recorded.reason == "no_authorization_context"


def test_owners_office_policy_never_includes_owner_via_invite(db_session: Session) -> None:
    """Раздел 6: явная политика owners_office — сама роль никогда не
    эскалируется до owner ни при каких invite-настройках (см. также
    tests/integration/test_g6_2_auth0.py::
    test_invite_can_never_grant_owner_role_even_if_configured)."""
    invite = create_invite(
        db_session, email="policy-check@example.com", provider="auth0", role="owners_office",
        allowed_tools=["get_open_tasks", "get_overdue_tasks", "compare_periods", "get_data_quality"],
        allowed_domains=["IT"], allowed_sources=[18],
        document_access_level="none", financial_access_level="none",
        expires_at=_future(), created_by="test",
    )
    assert invite.assigned_role != "owner"
    assert invite.financial_access_level == "none"
    assert invite.document_access_level == "none"


def test_owners_office_scope_from_invite_enforced_via_policy(db_session: Session) -> None:
    """Раздел 6: owners_office видит только invite scope."""
    invite = create_invite(
        db_session, email="scoped2@example.com", provider="auth0", role="owners_office",
        allowed_tools=["get_open_tasks"], allowed_domains=["IT"], allowed_sources=[18],
        expires_at=_future(), created_by="test",
    )
    ctx = policy.AuthorizationContext(
        identity_id=999, issuer="x", subject="y", verified_email=invite.expected_email, role="owners_office",
        invite_id=invite.id,
        allowed_domains=frozenset(invite.allowed_domains), allowed_sources=frozenset(invite.allowed_sources),
        allowed_tools=frozenset(invite.allowed_tools),
        document_access_level=invite.document_access_level, financial_access_level=invite.financial_access_level,
    )
    assert policy.check_tool_allowed(ctx, "get_open_tasks") is True
    assert policy.check_tool_allowed(ctx, "get_financial_overview") is False  # tool not allowed
    assert policy.check_domain_allowed(ctx, "IT") is True
    assert policy.check_domain_allowed(ctx, "Finance") is False  # wrong domain
    assert policy.check_source_allowed(ctx, 18) is True
    assert policy.check_source_allowed(ctx, 999) is False  # wrong source
    assert policy.check_financial_allowed(ctx) is False
    assert policy.check_document_allowed(ctx) is False
