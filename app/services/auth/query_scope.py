"""Этап G6.2, раздел 12: role-aware query-layer enforcement. 'Даже owner
получает только явно утверждённые источники и документы' — проверяется в
SQL WHERE ДО загрузки запрещённых строк, не постфактум-фильтрацией уже
загруженных данных. Отсутствие ЛЮБОЙ записи в source_permissions/
domain_permissions для роли — default DENY (0 источников), не default
allow: раздел 7 требует явного гранта, широкий грант (pyrus_source_id=NULL,
allowed=True) — тоже явный, просто широкий (см. миграцию сидирования)."""

import datetime
from typing import TypedDict

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models.auth_v2 import AuthorizedUserInvite, DomainPermission, Role, SourcePermission

ALL_ALLOWED = "ALL"

ScopeResult = set[int] | str | None


def _role_id(db: Session, role_name: str) -> int | None:
    return db.execute(select(Role.id).where(Role.name == role_name)).scalar_one_or_none()


def _accepted_invite_for_identity(db: Session, external_identity_id: int) -> AuthorizedUserInvite | None:
    """Этап G6.6A, раздел 12: реальная проверка `expires_at` ЗДЕСЬ, на
    каждом запросе — раньше expiry проверялся только один раз, в момент
    accept (app/services/auth/identity.py::_assign_role_from_invite), и
    статус invite оставался 'active' навсегда после этого: доступ
    фактически никогда не истекал сам по себе, `expires_at` был
    декоративным полем. NULL (раздел 3: 'без срока', только для
    user_type='internal') — не истекает по определению."""
    invite = db.execute(
        select(AuthorizedUserInvite).where(
            AuthorizedUserInvite.accepted_identity_id == external_identity_id,
            AuthorizedUserInvite.status == "active",
        )
    ).scalar_one_or_none()
    if invite is None:
        return None
    if invite.expires_at is not None and invite.expires_at <= datetime.datetime.now(datetime.UTC):
        return None
    return invite


def _current_api_key_ctx() -> object | None:
    try:
        from app.integrations.mcp_v2.context import get_current_api_key_context
    except ImportError:
        return None
    return get_current_api_key_context()


def get_allowed_source_ids(db: Session, role_name: str, *, external_identity_id: int | None = None) -> ScopeResult:
    """Раздел 'МОДЕЛЬ ПРИГЛАШЁННЫХ ПОЛЬЗОВАТЕЛЕЙ': если identity пришла из
    принятого приглашения — invite.allowed_sources ОПРЕДЕЛЯЕТ доступ
    (более специфично, чем role-level SourcePermission), пустой список —
    честный deny-all, не 'проверка не применялась'.

    Этап G6.7, раздел 7: если текущий запрос аутентифицирован API-ключом,
    scope уже полностью построен в ctx.allowed_sources — НЕ пересобирать
    его через role_name/SourcePermission (owner_full и любая другая
    api-key-роль не имеют строк в auth_roles/SourcePermission — эта функция
    вернула бы 0 даже для ALL, реальный баг, найденный живым тестом первого
    owner_full ключа: available_source_count=0 при allowed_sources=ALL)."""
    api_ctx = _current_api_key_ctx()
    if api_ctx is not None:
        scope = api_ctx.allowed_sources  # type: ignore[attr-defined]
        if scope == "__ALL__":
            return ALL_ALLOWED
        return set(scope) if isinstance(scope, frozenset) and scope else None
    if external_identity_id is not None:
        invite = _accepted_invite_for_identity(db, external_identity_id)
        if invite is not None:
            return set(invite.allowed_sources) if invite.allowed_sources else None

    role_id = _role_id(db, role_name)
    if role_id is None:
        return None
    rows = db.execute(
        select(SourcePermission.pyrus_source_id, SourcePermission.allowed).where(
            SourcePermission.role_id == role_id
        )
    ).all()
    if not rows:
        return None
    explicit_ids: set[int] = set()
    for source_id, allowed in rows:
        if source_id is None and allowed:
            return ALL_ALLOWED
        if source_id is not None and allowed:
            explicit_ids.add(source_id)
    return explicit_ids or None


def get_allowed_domain_ids(db: Session, role_name: str, *, external_identity_id: int | None = None) -> ScopeResult:
    """Раздел 2 Этапа G6.4 (исправление): invite.allowed_domains хранит
    ИМЕНА доменов (см. app/services/auth/invites.py::create_invite —
    list[str], используется policy.py для tool-level проверки по имени),
    а не business_domains.id. Для SQL-layer фильтрации (domain_scope_sql
    сравнивает с business_domain_id) имена нужно транслировать в ID —
    раньше это не делалось, что привело бы к типовой ошибке SQL
    (integer = text) при первом реальном запросе приглашённого
    пользователя с непустым allowed_domains.

    Этап G6.7, раздел 7: тот же api-key override, что get_allowed_source_
    ids — allowed_domains у ключа тоже хранит ИМЕНА (тот же формат, что
    invite.allowed_domains), транслируем в ID тем же способом ниже."""
    api_ctx = _current_api_key_ctx()
    if api_ctx is not None:
        scope = api_ctx.allowed_domains  # type: ignore[attr-defined]
        if scope == "__ALL__":
            return ALL_ALLOWED
        if not isinstance(scope, frozenset) or not scope:
            return None
        from app.db.models.canonical import BusinessDomain

        domain_ids = set(
            db.execute(select(BusinessDomain.id).where(BusinessDomain.name.in_(scope))).scalars().all()
        )
        return domain_ids or None
    if external_identity_id is not None:
        invite = _accepted_invite_for_identity(db, external_identity_id)
        if invite is not None:
            if not invite.allowed_domains:
                return None
            from app.db.models.canonical import BusinessDomain

            domain_ids = set(
                db.execute(
                    select(BusinessDomain.id).where(BusinessDomain.name.in_(invite.allowed_domains))
                ).scalars().all()
            )
            return domain_ids or None

    role_id = _role_id(db, role_name)
    if role_id is None:
        return None
    rows = db.execute(
        select(DomainPermission.business_domain_id, DomainPermission.allowed).where(
            DomainPermission.role_id == role_id
        )
    ).all()
    if not rows:
        return None
    explicit_ids: set[int] = set()
    for domain_id, allowed in rows:
        if domain_id is None and allowed:
            return ALL_ALLOWED
        if domain_id is not None and allowed:
            explicit_ids.add(domain_id)
    return explicit_ids or None


class SourceScopeDiagnostics(TypedDict):
    """Этап G6.5, раздел 4: технические поля для диагностики "какой scope
    реально видит этот вызывающий" — не для показа пользователю
    ChatGPT напрямую, а чтобы отличить 'v2 показывает мало данных, потому
    что scope реально узкий' от 'v2 сломан/использует не тот scope'
    (раздел 1 — именно так была ошибочно продиагностирована путаница
    между legacy chat_visible-scope и v2's ролевым scope)."""

    discovered_source_count: int
    enabled_source_count: int
    available_source_count: int


def get_source_scope_diagnostics(
    db: Session, role: str | None, *, external_identity_id: int | None = None
) -> SourceScopeDiagnostics:
    """Раздел G6.7 (найдено живым owner_full acceptance-тестом реального
    ChatGPT-запроса, раздел 29): available считался как "все enabled",
    даже для scope=ALL_ALLOWED — включая enabled=true источники с
    governance_status=pending_review (сейчас 2: CRM id=85, "C|G
    Контрагенты" id=19 — см. docs/PYRUS_SOURCE_CATALOG_FINAL.md), которые
    НЕ должны считаться доступными ни в одном другом месте кода
    (app/integrations/mcp_v2/catalog_tools.py::_AVAILABLE_STATUSES). Давало
    расхождение 30 (этот баг) vs 28 (везде остальное) — владелец поймал
    его напрямую в живом ответе get_company_overview, не через инспекцию
    кода. Теперь approved-фильтр применяется единообразно во всех ветках."""
    from app.db.enums import SourceGovernanceStatus
    from app.db.models.source import PyrusSource

    approved_statuses = (SourceGovernanceStatus.APPROVED_ACTIVE, SourceGovernanceStatus.APPROVED_LOW_ACTIVITY)

    discovered = db.execute(select(func.count()).select_from(PyrusSource)).scalar() or 0
    enabled = db.execute(
        select(func.count()).select_from(PyrusSource).where(PyrusSource.enabled.is_(True))
    ).scalar() or 0
    approved_enabled_ids = set(
        db.execute(
            select(PyrusSource.id).where(
                PyrusSource.enabled.is_(True), PyrusSource.governance_status.in_(approved_statuses)
            )
        ).scalars().all()
    )

    if role is None:
        available = len(approved_enabled_ids)
    else:
        scope = get_allowed_source_ids(db, role, external_identity_id=external_identity_id)
        if scope == ALL_ALLOWED:
            available = len(approved_enabled_ids)
        elif not scope or not isinstance(scope, set):
            available = 0
        else:
            available = len(approved_enabled_ids & scope)

    return {
        "discovered_source_count": discovered,
        "enabled_source_count": enabled,
        "available_source_count": available,
    }


def source_scope_sql(scope: ScopeResult, *, column: str = "tf.source_id") -> tuple[str, dict]:
    """SQL-условие для встраивания в WHERE ДО выполнения запроса."""
    if scope == ALL_ALLOWED:
        return "1=1", {}
    if not scope:
        return "1=0", {}
    return f"{column} = ANY(:_allowed_source_ids)", {"_allowed_source_ids": sorted(scope)}


def domain_scope_sql(scope: ScopeResult, *, column: str = "tf.business_domain_id") -> tuple[str, dict]:
    if scope == ALL_ALLOWED:
        return "1=1", {}
    if not scope:
        return "1=0", {}
    return f"{column} = ANY(:_allowed_domain_ids)", {"_allowed_domain_ids": sorted(scope)}
