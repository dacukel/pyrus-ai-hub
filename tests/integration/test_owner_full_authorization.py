"""GATE E: авторизация owner_full API-ключа.

ДЕФЕКТ, КОТОРЫЙ ЭТО ЗАКРЫВАЕТ. Ключ owner_full, выпущенный 2026-08-25,
хранил `allowed_tools` СПИСКОМ из 25 имён. Аутентификация работала,
ChatGPT видел все инструменты, но семь добавленных позже
(get_payment_register, get_payment_calendar, get_pipeline_status,
resolve_counterparty, get_coverage_manifest, get_financial_overview_v2,
get_task_timeline) возвращали access_denied — они просто не входили в
снимок.

`allowed_domains` и `allowed_sources` при этом уже были динамическими
(`["ALL"]`), то есть механизм существовал и работал; список инструментов
остался единственным местом, где право выражалось перечислением.

Ровно та же ошибка уже случалась с allowed_sources (см. комментарий в
cli.py про available_source_count=0 у только что созданного ключа). Класс
дефекта один: право, выраженное списком, устаревает молча — и узнаёшь об
этом только когда владелец получает отказ.
"""


import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.integrations.mcp_v2.server import TOOL_NAMES
from app.services.auth import policy
from app.web.access_catalog import (
    ALL_TOOL_NAMES,
    PRESETS,
    TOOL_GROUPS,
    preset_by_key,
    resolve_preset_tools,
)

WRITE_LIKE_MARKERS = ("create_", "update_", "delete_", "write", "mutate", "approve_", "revoke_")


def _owner_context() -> policy.AuthorizationContext:
    """Контекст ровно того вида, что строит api_keys для ключа с ALL."""
    return policy.AuthorizationContext(
        identity_id=None, issuer=None, subject=None, verified_email=None,
        role="owner_full", invite_id=None,
        allowed_domains=policy.ALL,
        allowed_sources=policy.ALL,
        allowed_tools=policy.ALL,
        document_access_level="policy_only",
        financial_access_level="role_gated",
        allow_restricted=True,
        allow_highly_restricted=True,
    )


# --- 1, 2, 12: динамический ALL --------------------------------------------

def test_owner_full_preset_grants_all_tools_dynamically() -> None:
    """Пресет, покрывающий все группы, обязан давать сентинел ALL, а не
    материализованный список: иначе каждый новый read-only инструмент
    требует перевыпуска ключа."""
    preset = preset_by_key("owner_full_read_only")
    assert preset is not None
    assert set(preset.tool_groups) >= set(TOOL_GROUPS)
    assert resolve_preset_tools(preset) == ["ALL"]


def test_partial_preset_still_gets_explicit_list() -> None:
    """Узкий пресет НЕ должен внезапно получить ALL — иначе исправление
    одного дефекта раздало бы права всем ролям."""
    preset = preset_by_key("manager")
    assert preset is not None
    tools = resolve_preset_tools(preset)
    assert tools != ["ALL"]
    assert len(tools) < len(ALL_TOOL_NAMES)


@pytest.mark.parametrize("tool_name", sorted(TOOL_NAMES))
def test_owner_full_is_allowed_every_registered_tool(db_session: Session, tool_name: str) -> None:
    """Основной инвариант: НИ ОДИН зарегистрированный read-only инструмент
    не должен отказывать владельцу."""
    ctx = _owner_context()
    policy.authorize_with_context(
        db_session, ctx, tool_name=tool_name,
        requires_financial=tool_name.startswith(("get_payment", "get_financial", "export_", "resolve_counter")),
    )


def test_denied_read_only_tool_list_is_empty(db_session: Session) -> None:
    ctx = _owner_context()
    denied = []
    for name in sorted(TOOL_NAMES):
        try:
            policy.authorize_with_context(db_session, ctx, tool_name=name)
        except policy.AccessDenied:
            denied.append(name)
    assert denied == [], f"owner_full получает отказ по read-only инструментам: {denied}"


def test_future_read_only_tool_is_allowed_without_key_reissue(db_session: Session) -> None:
    """Раздел 4: добавление нового read-only инструмента не должно требовать
    ни перевыпуска ключа, ни новой строки прав. Имя заведомо не существует
    в момент написания теста — именно это и проверяется."""
    ctx = _owner_context()
    policy.authorize_with_context(
        db_session, ctx, tool_name="get_some_tool_invented_after_this_key_was_issued"
    )


# --- 10, 11: границы прав --------------------------------------------------

def test_owner_full_has_no_write_tools_registered() -> None:
    """writeback=false обеспечивается тем, что write-инструментов не
    существует вовсе, а не тем, что они «запрещены политикой»."""
    suspicious = [
        name for name in TOOL_NAMES
        if any(marker in name for marker in WRITE_LIKE_MARKERS)
    ]
    assert suspicious == [], f"в реестре появились похожие на write инструменты: {suspicious}"


def test_restricted_key_still_denied(db_session: Session) -> None:
    """Исправление не должно раздать права узким ключам."""
    ctx = policy.AuthorizationContext(
        identity_id=None, issuer=None, subject=None, verified_email=None,
        role="viewer", invite_id=None,
        allowed_domains=frozenset({"Финансы и платежи"}),
        allowed_sources=frozenset({1}),
        allowed_tools=frozenset({"get_open_tasks"}),
        document_access_level="none",
        financial_access_level="none",
        allow_restricted=False,
        allow_highly_restricted=False,
    )
    with pytest.raises(policy.AccessDenied):
        policy.authorize_with_context(db_session, ctx, tool_name="get_payment_register")
    with pytest.raises(policy.AccessDenied):
        policy.authorize_with_context(
            db_session, ctx, tool_name="get_financial_overview", requires_financial=True
        )


def test_empty_scope_denies_everything(db_session: Session) -> None:
    """Пустой список — это DENY ALL, а не «ограничений нет»."""
    ctx = policy.AuthorizationContext(
        identity_id=None, issuer=None, subject=None, verified_email=None,
        role="viewer", invite_id=None,
        allowed_domains=frozenset(), allowed_sources=frozenset(),
        allowed_tools=frozenset(),
        document_access_level="none", financial_access_level="none",
        allow_restricted=False, allow_highly_restricted=False,
    )
    with pytest.raises(policy.AccessDenied):
        policy.authorize_with_context(db_session, ctx, tool_name="get_open_tasks")


# --- 13, 14: состояние реального ключа ------------------------------------

def test_live_owner_full_key_uses_dynamic_all(db_session: Session) -> None:
    """Живой инвариант: действующий ключ владельца обязан хранить ALL, а не
    снимок. Если кто-то снова выпустит ключ со списком, тест упадёт."""
    rows = db_session.execute(
        text(
            """
            SELECT id, allowed_tools, allowed_domains, allowed_sources
            FROM integration_api_keys
            WHERE status = 'active' AND role = 'owner_full'
            """
        )
    ).mappings().all()
    if not rows:
        pytest.skip("активных owner_full ключей нет")
    for row in rows:
        assert list(row["allowed_tools"]) == ["ALL"], (
            f"ключ {row['id']} хранит статический список инструментов — "
            "новые read-only инструменты будут отказывать"
        )
        assert list(row["allowed_domains"]) == ["ALL"]
        assert list(row["allowed_sources"]) == ["ALL"]


def test_revoked_and_expired_keys_are_not_active(db_session: Session) -> None:
    """Отозванный или истёкший ключ обязан оставаться нерабочим."""
    bad = db_session.execute(
        text(
            """
            SELECT count(*) FROM integration_api_keys
            WHERE status = 'active'
              AND (revoked_at IS NOT NULL OR (expires_at IS NOT NULL AND expires_at < now()))
            """
        )
    ).scalar_one()
    assert bad == 0, "есть ключи со статусом active, но отозванные или истёкшие"


# --- каталог доступа не отстаёт от реестра --------------------------------

def test_access_catalog_covers_every_registered_tool() -> None:
    """Каталог выдачи прав обязан знать каждый инструмент, иначе выдать
    его через Web UI будет нельзя."""
    missing = sorted(set(TOOL_NAMES) - ALL_TOOL_NAMES)
    assert missing == [], f"инструменты отсутствуют в каталоге доступа: {missing}"


def test_every_preset_references_known_groups() -> None:
    for preset in PRESETS:
        unknown = set(preset.tool_groups) - set(TOOL_GROUPS)
        assert unknown == set(), f"пресет {preset.key} ссылается на неизвестные группы: {unknown}"
