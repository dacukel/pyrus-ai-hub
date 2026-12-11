"""Этап G6.6A: справочные данные для чекбокс-формы выдачи доступа
(домены/источники/инструменты/роли/пресеты) — Web UI больше не заставляет
администратора вручную вводить source ID/tool names (разделы 7-9).
Группировка инструментов — раздел 9, ровно текущие 27 tools MCP v2
(app/integrations/mcp_v2/server.py::TOOL_NAMES); если toolset изменится,
несоответствие ловит test_access_catalog_tool_groups_match_registry."""

from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.enums import SourceGovernanceStatus
from app.db.models.canonical import BusinessDomain, TaskFact
from app.db.models.source import PyrusSource

TOOL_GROUPS: dict[str, list[tuple[str, str, str]]] = {
    "Обзор": [
        ("get_company_overview", "Управленческая сводка по компании", "internal"),
        ("get_domain_overview", "Сводка по одному направлению", "internal"),
        ("get_attention_required", "Что требует внимания прямо сейчас", "internal"),
        ("compare_periods", "Сравнение периодов", "internal"),
    ],
    "Задачи": [
        ("get_open_tasks", "Открытые задачи", "internal"),
        ("get_overdue_tasks", "Просроченные задачи", "internal"),
        ("get_workload", "Загрузка по ответственным/подразделениям", "internal"),
        ("get_repeated_problems", "Повторяющиеся проблемы", "internal"),
        ("search_tasks", "Универсальный поиск задач", "internal"),
        ("get_task_details", "Полная карточка задачи + история согласований", "internal"),
        ("get_task_timeline", "Полная хронология задачи: все события одним потоком", "internal"),
        # GATE E.4D: полный контекст задачи — обязательное основание для
        # любого утверждения о дубле, ошибке или содержании документа.
        ("get_task_evidence", "Полный контекст задачи: поля, комментарии, вложения, пробелы", "internal"),
    ],
    "Финансы": [
        ("get_financial_overview_v2", "Финансовая сводка по платежам (каноническая)", "confidential"),
        ("get_financial_overview", "Сводка по денежным полям (legacy, ненадёжный итог)", "confidential"),
        ("get_outstanding_payments", "Неоплаченные платежи", "confidential"),
        ("get_payment_calendar", "Платёжный календарь: что предстоит (срок оплаты)", "confidential"),
        ("get_payment_register", "Платёжный регистр: что уже прошло (дата платежа)", "confidential"),
        # GATE E.4D: проверка дублей по ОСНОВАНИЮ платежа, а не по совпадению
        # суммы и даты. Без доступа к ним владелец снова получил бы вывод о
        # дубле, построенный на трёх совпавших полях.
        ("compare_payment_tasks", "Дубль ли это: сравнение двух платежей по полному контексту", "confidential"),
        ("find_similar_payments", "Кандидаты на дубль с обоснованным решением по каждому", "confidential"),
        ("get_payroll_coverage", "Есть ли в Pyrus факт выплаты зарплаты", "confidential"),
    ],
    "Контрагенты": [
        ("get_counterparty_overview", "Карточка контрагента: суммы, задачи, документы", "confidential"),
        ("resolve_counterparty", "Поиск контрагента по имени/алиасу/ИНН", "confidential"),
    ],
    "Документы": [
        ("search_documents", "Поиск документов (только с назначенной access_policy)", "confidential"),
        ("fetch_document", "Метаданные одного документа", "confidential"),
        ("fetch_document_file", "Оригинал вложения по временной одноразовой ссылке",
         "confidential"),
        ("search_participant_activity",
         "Задачи с участием сотрудников за период (по дате действия)", "internal"),
        ("get_sync_coverage",
         "Полнота синхронизации: очередь, темп, пробелы", "internal"),
        ("get_document_fragments", "Фрагменты документа", "confidential"),
        ("get_document_table", "Таблица из документа", "confidential"),
    ],
    "База знаний": [
        ("search_knowledge_base", "Поиск по базе знаний", "internal"),
        ("fetch_knowledge_article", "Статья базы знаний", "internal"),
    ],
    "Качество": [
        ("get_data_quality", "Сводка качества данных", "internal"),
    ],
    "Персонал": [
        # GATE E.4D: числа задач и факты о людях — разные вещи. Инструменты
        # возвращают события со ссылкой на то, что из них НЕ следует.
        ("get_hr_funnel", "Воронка кандидатов: события найма без выдуманных исходов", "confidential"),
        ("get_headcount", "Численность на дату с честным «не подтверждено»", "confidential"),
        # GATE E.4D.1C.3: кадровые данные закрытые, поэтому highly_restricted —
        # реестр содержит ФИО, даты приёма и ссылки на личные карточки.
        ("get_headcount_truth", "Численность как контракт доказательности, без вычитания", "highly_restricted"),
        ("get_employee_register", "Реестр сотрудников с уверенностью сопоставления личности", "highly_restricted"),
    ],
    "Экспорт": [
        ("build_dataset", "Выгрузка набора данных (CSV/XLSX)", "internal"),
        ("export_dataset", "Выгрузка файлом: xlsx/csv/json с провенансом", "confidential"),
    ],
    "Диагностика": [
        ("get_connection_info", "Техническая информация о подключении", "internal"),
        ("list_available_sources", "Список всех источников", "internal"),
        ("get_source_details", "Детали одного источника", "internal"),
        ("get_metric_lineage", "На какой задаче/поле основан показатель", "internal"),
        ("get_coverage_manifest", "Полнота выгрузки Pyrus: что есть и чего нет", "internal"),
        ("get_pipeline_status", "Состояние обработки документов: очередь, скорость, ETA", "internal"),
        # GATE E.4D.1C.3: состояние конвейеров по БД (переживает деплой) и
        # разбор источников, потерявших видимость в Pyrus.
        ("get_pipeline_state", "Состояние конвейеров по базе: отставания и предупреждения", "internal"),
        # Sprint 1, раздел 7: история изменений полей задачи.
        ("get_task_audit_trail", "Журнал изменений задачи: было, стало, кто, когда", "confidential"),
        # release candidate 2: массовый аудит изменений и сверка слоёв данных.
        ("get_material_changes", "Изменения существенных полей по циклу одним запросом", "confidential"),
        ("get_raw_canonical_consistency", "Сверка витрины и разобранных полей Pyrus", "internal"),
        ("get_source_access_report", "Формы, потерявшие доступ: история, свежесть, рекомендация", "internal"),
        ("export_source_access_report", "Книга решений по недоступным формам (XLSX)", "internal"),
    ],
    "Управленческий анализ": [
        # GATE E.4D.1D: единый вход, отвечающий классами утверждений.
        ("analyze_owner_question", "Ответ на управленческий вопрос с манифестом доказательств", "confidential"),
    ],
    "Сырые данные Pyrus": [
        # Доступ к неразмеченным полям: значение доступно владельцу, но его
        # каноническая роль остаётся null до подтверждения семантики.
        ("query_raw_fields", "Любое поле любой формы, включая неразмеченные", "confidential"),
        ("describe_form_schema", "Состав полей формы, покрытие разметкой, дрейф шаблона", "internal"),
    ],
}

ALL_TOOL_NAMES = frozenset(name for group in TOOL_GROUPS.values() for name, _, _ in group)
READ_ONLY_TOOL_NAMES = ALL_TOOL_NAMES  # writeback=false — write tools не зарегистрированы вовсе (раздел 9)

_SENSITIVE_GROUPS = {"Финансы", "Контрагенты", "Документы"}


@dataclass(frozen=True)
class Preset:
    key: str
    label: str
    role: str
    document_access_level: str
    financial_access_level: str
    tool_groups: tuple[str, ...]
    domain_names: tuple[str, ...] | None  # None = "утверждённые домены роли" (см. use_all_approved_domains)
    use_all_approved_domains: bool = False
    # Этап G6.7, раздел 6/17: только owner_full_read_only использует True —
    # остальные пресеты не получают restricted/highly_restricted источники
    # автоматически, даже если домен/источник иначе разрешён.
    allow_restricted: bool = False
    allow_highly_restricted: bool = False


PRESETS: list[Preset] = [
    # Раздел 5/14 (invite-форма): "Владелец" сознательно НЕ включён сюда —
    # owner нельзя назначить через приглашение (create_invite жёстко это
    # отклоняет). Владелец управляется только через /access/owners + CLI.
    # owner_full_read_only (Этап G6.7, раздел 6) — ОТДЕЛЬНЫЙ путь, только
    # для API-ключей (app/services/auth/api_keys.py), не для invite-формы;
    # role="owner_full" (не "owner") — namespace-разделение для audit.
    Preset(
        "owner_full_read_only", "Owner Full (API-ключ)", "owner_full", "policy_only", "role_gated",
        tuple(TOOL_GROUPS), None, True, True, True,
    ),
    Preset(
        "general_director", "Генеральный директор", "general_director", "policy_only", "role_gated",
        tuple(TOOL_GROUPS), None, True,
    ),
    Preset(
        "owners_office", "Owners Office", "owners_office", "policy_only", "role_gated",
        ("Обзор", "Задачи", "Финансы", "Контрагенты"), None, True,
    ),
    Preset(
        "manager", "Руководитель подразделения", "manager", "none", "none",
        ("Обзор", "Задачи", "Качество"), None, False,
    ),
    Preset(
        "finance", "Финансы", "finance", "policy_only", "role_gated",
        ("Обзор", "Задачи", "Финансы", "Контрагенты"), ("Финансы и платежи",), False,
    ),
    Preset(
        "accounting", "Бухгалтерия", "accounting", "policy_only", "role_gated",
        ("Обзор", "Задачи", "Финансы", "Контрагенты"), ("Финансы и платежи",), False,
    ),
    Preset(
        "legal", "Юридический отдел", "legal", "policy_only", "none",
        ("Обзор", "Задачи", "Документы"), ("Юридический отдел", "Договоры"), False,
    ),
    Preset(
        "hr", "HR", "hr", "policy_only", "none",
        ("Обзор", "Задачи", "Документы"), ("Управление персоналом / Pyrus HRM",), False,
    ),
    Preset(
        "it", "IT", "it", "none", "none",
        ("Обзор", "Задачи", "Качество", "Диагностика"), ("IT и сервис",), False,
    ),
    Preset(
        "technical", "Технический отдел", "technical", "none", "none",
        ("Обзор", "Задачи"), None, False,
    ),
    Preset(
        "auditor", "Аудитор", "auditor", "policy_only", "role_gated",
        tuple(TOOL_GROUPS), None, True,
    ),
    Preset(
        "viewer", "Только просмотр", "viewer", "none", "none",
        ("Обзор", "Задачи"), None, False,
    ),
]


def get_domain_checklist(db: Session) -> list[dict[str, Any]]:
    approved = (SourceGovernanceStatus.APPROVED_ACTIVE, SourceGovernanceStatus.APPROVED_LOW_ACTIVITY)
    rows = db.execute(select(BusinessDomain.id, BusinessDomain.name).order_by(BusinessDomain.name)).all()
    approved_counts: dict[str | None, int] = {
        r[0]: r[1]
        for r in db.execute(
            select(PyrusSource.business_domain, func.count())
            .where(PyrusSource.governance_status.in_(approved), PyrusSource.enabled.is_(True))
            .group_by(PyrusSource.business_domain)
        ).all()
    }
    pending_counts: dict[str | None, int] = {
        r[0]: r[1]
        for r in db.execute(
            select(PyrusSource.business_domain, func.count())
            .where(PyrusSource.governance_status == SourceGovernanceStatus.PENDING_REVIEW)
            .group_by(PyrusSource.business_domain)
        ).all()
    }
    task_counts: dict[int | None, int] = {
        r[0]: r[1]
        for r in db.execute(select(TaskFact.business_domain_id, func.count()).group_by(TaskFact.business_domain_id)).all()
    }
    return [
        {
            "id": domain_id,
            "name": name,
            "approved_source_count": approved_counts.get(name, 0),
            "pending_source_count": pending_counts.get(name, 0),
            "task_count": task_counts.get(domain_id, 0),
            "fully_governed": pending_counts.get(name, 0) == 0,
        }
        for domain_id, name in rows
    ]


def get_source_checklist(db: Session, *, include_pending_excluded: bool = False) -> list[dict[str, Any]]:
    approved = (SourceGovernanceStatus.APPROVED_ACTIVE, SourceGovernanceStatus.APPROVED_LOW_ACTIVITY)
    q = select(PyrusSource).order_by(PyrusSource.business_domain, PyrusSource.name)
    if not include_pending_excluded:
        q = q.where(PyrusSource.governance_status.in_(approved))
    sources = db.execute(q).scalars().all()
    task_counts: dict[int | None, int] = {
        r[0]: r[1] for r in db.execute(select(TaskFact.source_id, func.count()).group_by(TaskFact.source_id)).all()
    }
    return [
        {
            "id": s.id,
            "name": s.name,
            "pyrus_source_id": s.pyrus_source_id,
            "business_domain": s.business_domain,
            "governance_status": s.governance_status.value,
            "sensitivity": s.sensitivity.value,
            "enabled": s.enabled,
            "task_count": task_counts.get(s.id, 0),
            "is_sensitive_choice": s.governance_status not in approved or s.sensitivity.value in ("restricted", "highly_restricted"),
        }
        for s in sources
    ]


def get_role_choices(db: Session) -> list[dict[str, str]]:
    from app.db.models.auth_v2 import ROLE_STATUS_ACTIVE, Role

    rows = db.execute(select(Role.name, Role.description).where(Role.status == ROLE_STATUS_ACTIVE).order_by(Role.name)).all()
    return [{"name": name, "description": description or ""} for name, description in rows if name != "owner"]


def preset_by_key(key: str) -> Preset | None:
    return next((p for p in PRESETS if p.key == key), None)


def resolve_preset_tools(preset: Preset) -> list[str]:
    """Список инструментов для пресета.

    GATE E: пресет, покрывающий ВСЕ группы, означает «все read-only
    инструменты», а не «те, что существовали в момент выпуска ключа».
    Раньше здесь материализовался снимок TOOL_GROUPS, и ключ owner_full,
    выпущенный 2026-08-25, знал 25 инструментов из 32: семь добавленных
    позже (get_payment_register, get_payment_calendar, get_pipeline_status,
    resolve_counterparty, get_coverage_manifest, get_financial_overview_v2,
    get_task_timeline) возвращали access_denied, хотя ChatGPT их видел.

    Сентинел ALL хранится в БД явно и разворачивается в policy.ALL — тем же
    механизмом, что уже используется для allowed_domains/allowed_sources.
    Это НЕ implicit bypass: право «все read-only» записано в ключе.

    Ровно та же ошибка уже случалась с allowed_sources (см. комментарий в
    cli.py про available_source_count=0). Класс дефекта один: право,
    выраженное списком, устаревает молча.
    """
    if set(preset.tool_groups) >= set(TOOL_GROUPS):
        return ["ALL"]
    return [name for group in preset.tool_groups for name, _, _ in TOOL_GROUPS.get(group, [])]
