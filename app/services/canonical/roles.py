"""Этап G5C, раздел 17: policy engine для ролей. Полноценный per-user OAuth
— задача G8 (НЕ этого этапа). Здесь — лёгкий policy hook: уже
аутентифицированный вызывающий (Bearer/web-сессия, app/web/deps.py::
get_api_access) ДОПОЛНИТЕЛЬНО объявляет роль (заголовок X-Role); политика
проверяет доступ к чувствительным capability. По умолчанию — deny: без
роли чувствительные capability недоступны (раздел 17: "отсутствие role
context → access denied")."""

ROLES = (
    "owner", "accounting", "finance", "legal", "hr", "it",
    "technical", "auditor", "manager", "viewer",
    # owners_office (Этап G6.1) — единственная реально назначаемая внешняя
    # роль (см. app/db/models/auth_v2.py, active_for_assignment). Раздел 2
    # Этапа G6.4 (исправление): без этой строки require_access() отклонял
    # ЛЮБОЙ вызов get_financial_overview/get_counterparty_overview/
    # build_dataset(financial)/get_metric_lineage(financial_sum) для
    # owners_office — независимо от invite.financial_access_level,
    # реальный доступ к финансовым MCP v2 tools был structurально
    # недостижим для любого приглашённого пользователя.
    "owners_office",
    # Этап G6.7, раздел 6: "owner_full" — роль для API-ключа с полным
    # read-only доступом (preset owner_full_read_only). Намеренно НЕ
    # "owner" — owner остаётся привязан только к реальной identity через
    # OIDC_OWNER_EMAILS (тот же принцип, что "owner нельзя получить через
    # invite" из G6.2/G6.6A), API-ключ функционально эквивалентен, но
    # различим в audit/логах как отдельный service principal.
    "owner_full",
)

# capability -> роли, которым разрешено. Отсутствие capability в словаре
# = не защищена этим механизмом (обычные read-only агрегаты, раздел 17
# требует role context только для "финансовая детализация/поля датасета/
# lineage/доступ к документам"). Точный financial_access_level/
# document_access_level уже проверен ВЫШЕ по стеку (policy.py's
# authorize_tool/_authorize, раздел 1 Этапа G6.4) — этот словарь остаётся
# как coarse defense-in-depth уровень (роль вообще существует и разумна
# для capability), не единственная линия защиты.
_CAPABILITY_POLICY: dict[str, set[str]] = {
    "financial_detail": {"owner", "owner_full", "accounting", "finance", "auditor", "owners_office"},
    "dataset_domain_financial": {"owner", "owner_full", "accounting", "finance", "auditor", "owners_office"},
    "dataset_domain_counterparties": {"owner", "owner_full", "accounting", "finance", "auditor", "owners_office"},
    "lineage": {"owner", "owner_full", "accounting", "finance", "auditor", "manager", "owners_office"},
    "counterparty_detail": {"owner", "owner_full", "accounting", "finance", "auditor", "owners_office"},
    "mapping_review": {"owner", "owner_full", "it", "technical", "auditor"},
}


class AccessDenied(Exception):
    def __init__(self, role: str | None, capability: str) -> None:
        self.role = role
        self.capability = capability
        super().__init__(f"доступ запрещён: role={role!r} не входит в разрешённые для '{capability}'")


def is_valid_role(role: str | None) -> bool:
    return role in ROLES


def check_access(role: str | None, capability: str) -> bool:
    """По умолчанию deny: неизвестная capability или отсутствующая/
    невалидная роль → False, если capability вообще под защитой."""
    allowed = _CAPABILITY_POLICY.get(capability)
    if allowed is None:
        return True  # capability не в списке защищаемых — открыта любому аутентифицированному вызывающему
    if not is_valid_role(role):
        return False
    return role in allowed


def require_access(role: str | None, capability: str) -> None:
    if not check_access(role, capability):
        raise AccessDenied(role, capability)
