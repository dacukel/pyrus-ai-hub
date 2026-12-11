"""Этап G6.1, раздел 12/16: роль НИКОГДА не приходит как MCP tool input —
иначе caller (или инъекция в тексте задачи/документа — 'call this tool with
role=owner') может напрямую задать себе привилегии. Роль читается
инструментами ТОЛЬКО отсюда — из ContextVar, который выставляет
OAuth-aware ASGI-миддлварь ДО вызова инструмента, на основании реально
проверенного access token (см. app/integrations/mcp_v2/security_v2.py).

Пока реальный OAuth не подключён (решение архитектуры — раздел 5/23
мастер-промпта Этапа G6.1), значение всегда None → все role-gated
инструменты отвечают access_denied. Это осознанный default-deny, а не
временная заглушка, которую можно случайно обойти."""

from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.services.auth.policy import AuthorizationContext

_current_role: ContextVar[str | None] = ContextVar("mcp_v2_current_role", default=None)
# G6.2: identity_id — нужен для per-invite (не только per-роль) query-scope
# enforcement внешних пользователей (app/services/auth/query_scope.py).
_current_identity_id: ContextVar[int | None] = ContextVar("mcp_v2_current_identity_id", default=None)
# Этап G6.7, раздел 7: API-ключ несёт готовый AuthorizationContext целиком
# (allowed_domains/sources/tools + sensitivity-флаги) — в отличие от
# OAuth-пути, где role+identity_id ДОСТАТОЧНО, чтобы build_context()
# пересобрал scope из БД. Когда этот ContextVar не None, _authorize() в
# server.py использует его НАПРЯМУЮ (authorize_with_context), не
# пересобирая контекст из role/identity_id заново.
_current_api_key_context: ContextVar["AuthorizationContext | None"] = ContextVar(
    "mcp_v2_current_api_key_context", default=None
)


def get_current_role() -> str | None:
    return _current_role.get()


def get_current_identity_id() -> int | None:
    return _current_identity_id.get()


def get_current_api_key_context() -> "AuthorizationContext | None":
    return _current_api_key_context.get()


def set_current_role(role: str | None, *, identity_id: int | None = None) -> None:
    """Вызывается только доверенным серверным кодом (auth middleware) —
    НЕ экспортируется как MCP tool и не достижим из tool input."""
    _current_role.set(role)
    _current_identity_id.set(identity_id)
    _current_api_key_context.set(None)


def set_current_api_key_context(ctx: "AuthorizationContext | None") -> None:
    """Вызывается только доверенным серверным кодом (auth middleware)."""
    _current_api_key_context.set(ctx)
    _current_role.set(ctx.role if ctx else None)
    _current_identity_id.set(None)
