"""G2A: детальный read-only аудит источников Pyrus (раздел 5 мастер-промпта
Этапа G2). Полностью локальная, детерминированная классификация — без
OpenAI (раздел 2/3). Использует только подтверждённые endpoints
(GET /forms/{id}, GET /forms/{id}/register) — GET /forms/{id}/permissions
НЕ вызывается: не подтверждён ни документацией, ни живыми тестами
этапов интеграции (см. docs/SYNC_DESIGN.md) — выдумывать его раздел 5
прямо запрещает.

Sensitivity определяется по СОДЕРЖИМОМУ полей формы (типы + имена), а не
по правам доступа — это соответствует практическому смыслу раздела 8
(persональные/финансовые/юридические данные) и не требует
неподтверждённого endpoint'а.
"""

import dataclasses
import datetime
import re

from app.clients.pyrus import PyrusClient
from app.db.enums import Sensitivity, SourceGovernanceStatus

# --- Раздел 5: домены и их ключевые слова (совпадает с source_governance.py,
# но здесь дополнительно взвешивается сигналами по полям формы). ---
_DOMAIN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Пожарная безопасность", re.compile(r"пожарн", re.IGNORECASE)),
    ("Аварийные задачи", re.compile(r"аварийн", re.IGNORECASE)),
    ("Безопасность", re.compile(r"безопасност|чоп\b|охран", re.IGNORECASE)),
    ("Доверенности", re.compile(r"доверенност", re.IGNORECASE)),
    ("Юридический отдел", re.compile(r"юридич|\bсуд\b|исков|ответчик", re.IGNORECASE)),
    ("Договоры", re.compile(r"договор", re.IGNORECASE)),
    ("Согласование счетов", re.compile(r"согласование счет|согласование счёт", re.IGNORECASE)),
    ("Закупки и текущие затраты", re.compile(r"закупк|текущих затрат|поставщик", re.IGNORECASE)),
    ("Финансы и платежи", re.compile(r"платеж|платёж|\bоплат", re.IGNORECASE)),
    ("Бухгалтерия", re.compile(r"бухгалтер|налог|1с\b", re.IGNORECASE)),
    ("Основные средства", re.compile(r"основны[а-я]* средств|\bос\b.*(поступлен|перемещен|выбыти)", re.IGNORECASE)),
    ("Аренда и недвижимость", re.compile(r"аренд|недвижим", re.IGNORECASE)),
    ("Управление персоналом / Pyrus HRM", re.compile(
        r"\bhrm\b|кадр|сотрудник|отпуск|увольнени|вакан|собеседован|компетенц|кэдо", re.IGNORECASE
    )),
    ("Секретариат", re.compile(r"секретар|корреспонденци|подпис", re.IGNORECASE)),
    ("Руководство и поручения", re.compile(r"поручени|руководител", re.IGNORECASE)),
    ("IT и сервис", re.compile(
        r"внутренняя поддержка|\bit\b|доступ|принтер|видеонаблюдени", re.IGNORECASE
    )),
    ("Технический отдел", re.compile(r"техническ|ремонт|smr|смр", re.IGNORECASE)),
]

# Раздел 1: волны внедрения.
_DOMAIN_TO_WAVE: dict[str, int] = {
    "Руководство и поручения": 1,
    "Секретариат": 1,
    "IT и сервис": 2,
    "Технический отдел": 2,
    "Аварийные задачи": 2,
    "Пожарная безопасность": 2,
    "Закупки и текущие затраты": 3,
    "Основные средства": 3,
    "Аренда и недвижимость": 3,
    "Согласование счетов": 4,
    "Финансы и платежи": 4,
    "Бухгалтерия": 4,
    "Договоры": 5,
    "Юридический отдел": 5,
    "Доверенности": 5,
    "Безопасность": 5,
    "Управление персоналом / Pyrus HRM": 6,
}

# Раздел 8: детерминированные признаки чувствительности по СОДЕРЖИМОМУ полей.
_HIGHLY_RESTRICTED_NAME_RE = re.compile(
    r"паспорт|снилс|\bинн\b|банковск.*счет|банковск.*счёт|реквизит.*банк|"
    r"зарплат|оклад|мед\w*справк|эцп|электронн\w* подпис",
    re.IGNORECASE,
)
_RESTRICTED_DOMAINS = {
    "Финансы и платежи", "Бухгалтерия", "Согласование счетов",
    "Юридический отдел", "Доверенности", "Безопасность",
}
_CONFIDENTIAL_DOMAINS = {"Договоры", "Руководство и поручения", "Закупки и текущие затраты"}


@dataclasses.dataclass
class FieldSignals:
    total_fields: int
    money_fields: int
    person_fields: int
    file_fields: int
    catalog_fields: int
    contact_fields: int  # email/phone
    highly_restricted_hit: bool
    field_type_counts: dict[str, int]


@dataclasses.dataclass
class RegisterSignals:
    task_count_active_sample: int
    task_count_all_sample: int
    active_capped: bool
    all_capped: bool
    last_activity_at: datetime.datetime | None
    earliest_task_at: datetime.datetime | None
    has_comments_signal: bool  # last_note_id > 0 на хотя бы одной задаче


@dataclasses.dataclass
class SourceAuditResult:
    source_id: int
    pyrus_source_id: str
    name: str
    fields: FieldSignals | None
    register: RegisterSignals | None
    error: str | None
    recommended_domain: str | None
    recommended_sensitivity: Sensitivity
    recommended_status: SourceGovernanceStatus
    recommended_wave: int | None
    reason: str


_SAMPLE_SIZE = 200


def _classify_fields(form_template: dict) -> FieldSignals:
    fields = form_template.get("fields") or []
    type_counts: dict[str, int] = {}
    money = person = files = catalog = contact = 0
    highly_restricted = False

    def _walk(field_list: list) -> None:
        nonlocal money, person, files, catalog, contact, highly_restricted
        for f in field_list:
            if not isinstance(f, dict):
                continue
            ftype = f.get("type") or "unknown"
            type_counts[ftype] = type_counts.get(ftype, 0) + 1
            name = f.get("name") or ""
            if ftype == "money":
                money += 1
            elif ftype == "person":
                person += 1
            elif ftype == "file":
                files += 1
            elif ftype == "catalog":
                catalog += 1
            elif ftype in ("email", "phone"):
                contact += 1
            if _HIGHLY_RESTRICTED_NAME_RE.search(name):
                highly_restricted = True
            # form_link/embedded fields can nest child fields (Pyrus multi-level forms)
            children = f.get("info", {}).get("fields") if isinstance(f.get("info"), dict) else None
            if isinstance(children, list):
                _walk(children)

    _walk(fields)
    return FieldSignals(
        total_fields=sum(type_counts.values()),
        money_fields=money,
        person_fields=person,
        file_fields=files,
        catalog_fields=catalog,
        contact_fields=contact,
        highly_restricted_hit=highly_restricted,
        field_type_counts=type_counts,
    )


def _parse_dt(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _classify_register(active_page: dict, all_page: dict) -> RegisterSignals:
    active_tasks = active_page.get("tasks") or []
    all_tasks = all_page.get("tasks") or []
    raw_dates = [_parse_dt(t.get("last_modified_date")) for t in all_tasks]
    dates: list[datetime.datetime] = [d for d in raw_dates if d is not None]
    raw_created = [_parse_dt(t.get("create_date")) for t in all_tasks]
    created: list[datetime.datetime] = [d for d in raw_created if d is not None]
    has_comments = any((t.get("last_note_id") or 0) > 0 for t in all_tasks)
    return RegisterSignals(
        task_count_active_sample=len(active_tasks),
        task_count_all_sample=len(all_tasks),
        active_capped=len(active_tasks) >= _SAMPLE_SIZE,
        all_capped=len(all_tasks) >= _SAMPLE_SIZE,
        last_activity_at=max(dates) if dates else None,
        earliest_task_at=min(created) if created else None,
        has_comments_signal=has_comments,
    )


def _recommend(
    name: str,
    name_domain_hint: str | None,
    fields: FieldSignals,
    register: RegisterSignals,
    is_already_deprecated: bool,
) -> tuple[str | None, Sensitivity, SourceGovernanceStatus, int | None, str]:
    domain = name_domain_hint
    if domain is None and fields.money_fields > 0:
        domain = "Финансы и платежи"
    if domain is None and fields.person_fields > 0:
        domain = "Управление персоналом / Pyrus HRM"

    # Домен HRM сам по себе достаточный сигнал highly_restricted — не полагаемся
    # только на структурный тип поля person или ключевые слова: реальная форма
    # увольнения (id=104, "Увольнение линейного персонала") хранит ФИО
    # сотрудника в обычном text-поле "ФИО Сотрудника", без типа person и без
    # совпадения с _HIGHLY_RESTRICTED_NAME_RE — раньше это давало ложный
    # CONFIDENTIAL/approved_active для формы с реальными кадровыми данными.
    if fields.highly_restricted_hit or domain == "Управление персоналом / Pyrus HRM":
        sensitivity = Sensitivity.HIGHLY_RESTRICTED
    elif domain in _RESTRICTED_DOMAINS or fields.money_fields > 0:
        sensitivity = Sensitivity.RESTRICTED
    elif domain in _CONFIDENTIAL_DOMAINS or fields.catalog_fields > 0:
        sensitivity = Sensitivity.CONFIDENTIAL
    else:
        sensitivity = Sensitivity.INTERNAL

    wave = _DOMAIN_TO_WAVE.get(domain) if domain else None

    if is_already_deprecated:
        return domain, sensitivity, SourceGovernanceStatus.EXCLUDED_DEPRECATED, wave, "маркер в названии (без изменений)"

    if register.task_count_all_sample == 0:
        return (
            domain, sensitivity, SourceGovernanceStatus.PENDING_REVIEW, wave,
            "нет задач — активность не подтверждена, форма не исключена (раздел 6)",
        )

    if domain is None:
        return (
            domain, sensitivity, SourceGovernanceStatus.PENDING_REVIEW, wave,
            "домен не определён по названию/полям — нужен ручной разбор",
        )

    if sensitivity in (Sensitivity.RESTRICTED, Sensitivity.HIGHLY_RESTRICTED):
        return (
            domain, sensitivity, SourceGovernanceStatus.PENDING_REVIEW, wave,
            f"чувствительность {sensitivity.value} — требует решения владельца процесса до подключения",
        )

    return (
        domain, sensitivity, SourceGovernanceStatus.APPROVED_ACTIVE, wave,
        f"есть задачи ({register.task_count_all_sample}{'+'  if register.all_capped else ''}), "
        f"домен определён, sensitivity={sensitivity.value} — подходит для локальной синхронизации",
    )


async def audit_source(
    client: PyrusClient, source_id: int, pyrus_source_id: str, name: str, name_domain_hint: str | None,
    is_already_deprecated: bool,
) -> SourceAuditResult:
    try:
        form_id = int(pyrus_source_id)
        form_template = await client.get_form(form_id)
        fields = _classify_fields(form_template)

        active_page = await client.get_form_register(form_id, item_count=_SAMPLE_SIZE, sort="id")
        all_page = await client.get_form_register(
            form_id, item_count=_SAMPLE_SIZE, include_archived=True, sort="id"
        )
        register = _classify_register(active_page, all_page)

        domain, sensitivity, status, wave, reason = _recommend(
            name, name_domain_hint, fields, register, is_already_deprecated
        )
        return SourceAuditResult(
            source_id=source_id, pyrus_source_id=pyrus_source_id, name=name,
            fields=fields, register=register, error=None,
            recommended_domain=domain, recommended_sensitivity=sensitivity,
            recommended_status=status, recommended_wave=wave, reason=reason,
        )
    except Exception as exc:  # noqa: BLE001 - ошибка одной формы не должна останавливать весь G2A (раздел 13)
        return SourceAuditResult(
            source_id=source_id, pyrus_source_id=pyrus_source_id, name=name,
            fields=None, register=None, error=str(exc)[:300],
            recommended_domain=name_domain_hint, recommended_sensitivity=Sensitivity.INTERNAL,
            recommended_status=SourceGovernanceStatus.ERROR, recommended_wave=None,
            reason=f"ошибка аудита: {str(exc)[:150]}",
        )


# --- Раздел 7: дубли и версии форм — чисто локальная эвристика по именам,
# без обращений к Pyrus. Группировка — рекомендация, не решение. ---

_VERSION_RE = re.compile(r"\bv\.?\s?\d+(\.\d+)*\b", re.IGNORECASE)
# Скобки удаляются целиком только если их содержимое похоже на версионную
# метку (число/"версия"/"новая"/"архив"/...) — иначе скобки удаляются, а
# СОДЕРЖИМОЕ остаётся в имени. Иначе разные формы, отличающиеся только
# уточнением в скобках (например, разные подразделения: "Табель учета
# рабочего времени (Офис)" vs "(Клининг)"), ошибочно считались бы версиями
# одной формы — найдено при проверке реального вывода Группы 2.
_BRACKET_CONTENT_RE = re.compile(r"[\[\(]([^\]\)]*)[\]\)]")
_VERSION_HINT_RE = re.compile(
    r"\d|верси|new|old|нов|стар|актуальн|архив|черновик|draft", re.IGNORECASE
)
_VERSION_WORDS_RE = re.compile(r"\b(новая|старая|старой версии|версия|новый|old|new)\b", re.IGNORECASE)
_PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)
_SPACES_RE = re.compile(r"\s+")


def _strip_version_brackets(text: str) -> str:
    def repl(m: re.Match[str]) -> str:
        return " " if _VERSION_HINT_RE.search(m.group(1)) else f" {m.group(1)} "

    return _BRACKET_CONTENT_RE.sub(repl, text)


def normalize_name_for_grouping(name: str) -> str:
    n = name.lower()
    n = _strip_version_brackets(n)
    n = _VERSION_RE.sub(" ", n)
    n = _VERSION_WORDS_RE.sub(" ", n)
    n = _PUNCT_RE.sub(" ", n)
    n = _SPACES_RE.sub(" ", n).strip()
    return n


@dataclasses.dataclass
class DuplicateGroup:
    normalized_name: str
    members: list[SourceAuditResult]
    active_candidate_source_id: int | None
    historical_source_ids: list[int]


def find_duplicate_groups(
    results: list[SourceAuditResult],
    already_deprecated: dict[int, bool],
    task_counts: dict[int, int],
) -> list[DuplicateGroup]:
    buckets: dict[str, list[SourceAuditResult]] = {}
    for r in results:
        key = normalize_name_for_grouping(r.name)
        if not key:
            continue
        buckets.setdefault(key, []).append(r)

    groups: list[DuplicateGroup] = []
    for key, members in buckets.items():
        if len(members) < 2:
            continue
        # Кандидат "действующая версия": не excluded_deprecated и с наибольшим
        # числом задач среди группы; при отсутствии явного лидера — "неизвестно".
        candidates = [m for m in members if not already_deprecated.get(m.source_id, False)]
        active_id = None
        if candidates:
            active_id = max(candidates, key=lambda m: task_counts.get(m.source_id, 0)).source_id
        historical_ids = [m.source_id for m in members if m.source_id != active_id]
        groups.append(
            DuplicateGroup(
                normalized_name=key, members=members,
                active_candidate_source_id=active_id, historical_source_ids=historical_ids,
            )
        )
    return groups
