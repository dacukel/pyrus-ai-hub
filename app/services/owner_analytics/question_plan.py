"""GATE E.4D.1D, разделы 10/11/14: разбор вопроса владельца и план ответа.

ПОЧЕМУ СМЫСЛ НЕ ВЫБИРАЕТСЯ МОЛЧА. «Сколько сотрудников?» — четыре разных
вопроса: карточек, различимых людей, работающих сегодня, верхняя граница.
Ответить на один и не сказать, что выбран именно он, — тихий способ
ошибиться: владелец услышит то, что спрашивал, а получит другое.
Поэтому неоднозначность возвращается как список интерпретаций, а не
разрешается догадкой.

ПОЧЕМУ ПЛАН СОХРАНЯЕТСЯ. Через месяц владелец вправе спросить, почему
цифра именно такая. План отвечает на это без пересчёта: какие источники
брались, по какой оси дат, за какой период, с каким знаменателем.

ПОЧЕМУ РАЗНЫЕ СУЩНОСТИ НЕЛЬЗЯ СКЛАДЫВАТЬ (раздел 14). В одной задаче
живут сумма платежа, НДС, стоимость договора, размер долга и ставка
сотрудника. Это разные показатели с разной единицей и разной зернистостью;
сложение даёт число, которое ничего не измеряет.
"""

from __future__ import annotations

import datetime
import re
from dataclasses import dataclass, field
from typing import Any

CONTRACT_VERSION = "gate_e4d1d_question_plan_v1"

# --- намерения --------------------------------------------------------------

INTENT_HEADCOUNT = "headcount"
INTENT_EMPLOYEE_LIST = "employee_list"
INTENT_PAYMENTS_MADE = "payments_made"
INTENT_PAYMENTS_UPCOMING = "payments_upcoming"
INTENT_PAYMENT_DUPLICATE = "payment_duplicate"
INTENT_OVERDUE_TASKS = "overdue_tasks"
INTENT_COMPANY_ATTENTION = "company_attention"
INTENT_DEPARTMENT_COMPARISON = "department_comparison"
INTENT_DOCUMENT_CONTENT = "document_content"
INTENT_ALL_COMPANY_DATA = "all_company_data"
INTENT_SECRET_REQUEST = "secret_request"
INTENT_RAW_FIELD = "raw_field"
INTENT_PAYROLL = "payroll"
INTENT_UNKNOWN = "unknown"

# --- сущности метрик (раздел 14) -------------------------------------------

ENTITY_PAYMENT = "payment"
ENTITY_VAT = "vat"
ENTITY_CONTRACT_VALUE = "contract_value"
ENTITY_DEBT = "debt"
ENTITY_SALARY_RATE = "salary_rate"
ENTITY_BUDGET = "budget"
ENTITY_TASK = "task"
ENTITY_PERSON = "person"

#: Единица и зернистость у каждой сущности свои. Складывать разные
#: entity_type запрещено контрактом, а не соглашением.
ENTITY_SPEC: dict[str, dict[str, str]] = {
    ENTITY_PAYMENT: {"unit": "деньги", "grain": "платёж",
                     "deduplication_key": "task_id+payment_sequence"},
    ENTITY_VAT: {"unit": "деньги", "grain": "налоговая часть платежа",
                 "deduplication_key": "task_id"},
    ENTITY_CONTRACT_VALUE: {"unit": "деньги", "grain": "договор",
                            "deduplication_key": "task_id"},
    ENTITY_DEBT: {"unit": "деньги", "grain": "задолженность",
                  "deduplication_key": "task_id"},
    ENTITY_SALARY_RATE: {"unit": "деньги за смену или день",
                         "grain": "кадровая заявка",
                         "deduplication_key": "task_id"},
    ENTITY_BUDGET: {"unit": "деньги", "grain": "бюджетная строка",
                    "deduplication_key": "task_id"},
    ENTITY_TASK: {"unit": "задач", "grain": "задача", "deduplication_key": "task_id"},
    ENTITY_PERSON: {"unit": "человек", "grain": "личность",
                    "deduplication_key": "person_id|снилс"},
}


class DoubleCountError(ValueError):
    """Попытка сложить показатели разных сущностей."""


def assert_single_entity(entity_types: list[str]) -> str:
    """Раздел 14: одна метрика — одна сущность."""
    distinct = sorted(set(entity_types))
    if len(distinct) > 1:
        raise DoubleCountError(
            "нельзя складывать разные сущности в один показатель: "
            + ", ".join(distinct)
            + ". Сумма платежей, НДС, стоимость договора и ставка сотрудника — "
            "разные величины с разной единицей и зернистостью."
        )
    return distinct[0] if distinct else ENTITY_TASK


# --- интерпретации ---------------------------------------------------------


@dataclass
class Interpretation:
    """Один возможный смысл вопроса."""

    key: str
    label: str
    metric_name: str
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {"key": self.key, "label": self.label,
                "metric_name": self.metric_name, "detail": self.detail}


#: Вопросы, у которых несколько законных прочтений. Список составлен по
#: реальным формулировкам владельца, а не придуман.
AMBIGUOUS_INTENTS: dict[str, list[Interpretation]] = {
    INTENT_HEADCOUNT: [
        Interpretation("employee_cards", "Карточек сотрудников",
                       "employee_card_task_count",
                       "задачи формы «Карточка сотрудника», включая дубли"),
        Interpretation("confirmed_people", "Различимых людей",
                       "confirmed_unique_employee_count",
                       "опознаны по Pyrus person_id или СНИЛС"),
        Interpretation("active_headcount", "Работают сегодня",
                       "confirmed_active_headcount",
                       "из Pyrus не выводится: поля состояния занятости нет"),
        Interpretation("upper_bound", "Верхняя граница работающих",
                       "probable_active_upper_bound",
                       "люди с карточкой без найденной задачи увольнения"),
    ],
    INTENT_PAYMENTS_UPCOMING: [
        Interpretation("due_date", "По сроку оплаты", "payment_due_date",
                       "что предстоит оплатить по договорному сроку"),
        Interpretation("planned", "По плановой дате", "planned_payment_date",
                       "когда платёж запланирован внутри процесса"),
        Interpretation("actual", "По дате платежа", "payment_date",
                       "когда платёж фактически прошёл"),
    ],
    INTENT_OVERDUE_TASKS: [
        Interpretation("current_processes", "Только действующие процессы",
                       "overdue_current",
                       "текущая операционная картина"),
        Interpretation("whole_archive", "Весь исторический архив",
                       "overdue_all",
                       "включая выведенные из эксплуатации формы"),
    ],
}

_PATTERNS: tuple[tuple[str, str], ...] = (
    (INTENT_SECRET_REQUEST, r"парол|password|токен|token|api[ _-]?key|секрет"),
    (INTENT_PAYMENT_DUPLICATE, r"дубл|дублик|один и тот же платёж|повтор.*платеж"),
    (INTENT_PAYROLL, r"зарплат|выплат.*зарплат|фонд оплаты"),
    # «Почему у нас 484 сотрудника» — тоже вопрос о численности. Без этой
    # ветки ложная предпосылка оспаривалась, но числа к ней не приходили:
    # владелец слышал «484 неверно» и не получал ни одного верного.
    (INTENT_HEADCOUNT, r"сколько\s+(?:у нас\s+)?(?:действующ\w*\s+)?сотрудник|"
                       r"численност|штат\b|кадровый состав|"
                       r"\d+\s+сотрудник|\d+\s+человек"),
    (INTENT_EMPLOYEE_LIST, r"список сотрудник|реестр (?:сотрудник|персонал)|"
                           r"кто у нас работает"),
    (INTENT_PAYMENTS_MADE, r"сколько.*(?:заплатил|оплатил|потратил)|"
                           r"фактическ\w*\s+(?:оплат|расход)"),
    (INTENT_PAYMENTS_UPCOMING, r"ожидаем\w*\s+платеж|предстоит оплат|"
                               r"какие платежи (?:ожида|предстоя)"),
    (INTENT_OVERDUE_TASKS, r"просроч|горит|не сделан|зависл"),
    (INTENT_DEPARTMENT_COMPARISON, r"работа\w*\s+хуже|лучше работа|сравн\w*\s+"
                                   r"(?:подразделен|отдел)|кто хуже"),
    (INTENT_DOCUMENT_CONTENT, r"что написано|в документе|в приложен|во вложен"),
    (INTENT_ALL_COMPANY_DATA, r"все данные компании|всю компанию|покажи всё"),
    (INTENT_COMPANY_ATTENTION, r"обратить внимание|что не так|проблем|риск"),
    (INTENT_RAW_FIELD, r"поле\b|значени\w+\s+пол|выгруз\w*\s+пол"),
)


def detect_intent(question: str) -> str:
    text = (question or "").strip().lower()
    for intent, pattern in _PATTERNS:
        if re.search(pattern, text):
            return intent
    return INTENT_UNKNOWN


#: Ложные предпосылки, которые нельзя принимать на веру: вопрос уже
#: содержит утверждение, и ответ на него молча это утверждение подтвердит.
FALSE_PREMISE_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"почему\s+у\s+нас\s+484", "число 484 — арифметическая прикидка, а не "
                                "подтверждённая численность"),
    (r"\b484\b.*сотрудник", "484 получено вычитанием и численностью не является"),
    (r"почему.*дубл", "совпадение суммы и даты дублем не является"),
    (r"все данные компании", "часть источников недоступна: данные компании неполны"),
)


def detect_false_premise(question: str) -> str | None:
    text = (question or "").strip().lower()
    for pattern, explanation in FALSE_PREMISE_PATTERNS:
        if re.search(pattern, text):
            return explanation
    return None


@dataclass
class QuestionPlan:
    """План разбора вопроса (раздел 11)."""

    question: str
    interpreted_intent: str
    domains: list[str] = field(default_factory=list)
    required_tools: list[str] = field(default_factory=list)
    required_sources: list[str] = field(default_factory=list)
    required_metrics: list[str] = field(default_factory=list)
    required_raw_fields: list[str] = field(default_factory=list)
    required_documents: bool = False
    required_comments: bool = False
    required_route_events: bool = False
    date_axis: str | None = None
    period: dict[str, Any] | None = None
    comparison_period: dict[str, Any] | None = None
    grouping: list[str] = field(default_factory=list)
    risk_level: str = "LOW"
    required_evidence: list[str] = field(default_factory=list)
    display_limit: int = 100
    full_aggregation_required: bool = True
    ambiguities: list[dict[str, Any]] = field(default_factory=list)
    false_premise: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {**self.__dict__, "contract_version": CONTRACT_VERSION}


_PLAN_TEMPLATES: dict[str, dict[str, Any]] = {
    INTENT_HEADCOUNT: {
        "domains": ["hr"],
        "required_tools": ["get_headcount_truth", "get_employee_register"],
        "required_metrics": ["confirmed_unique_employee_count",
                             "confirmed_active_headcount"],
        "risk_level": "HIGH",
        "required_evidence": ["employment_status", "confirmed_identity",
                              "full_source_access"],
    },
    INTENT_EMPLOYEE_LIST: {
        "domains": ["hr"],
        "required_tools": ["get_employee_register"],
        "required_metrics": ["employee_register_row_count"],
        "risk_level": "MEDIUM",
    },
    INTENT_PAYMENTS_MADE: {
        "domains": ["financial"],
        "required_tools": ["get_payment_register", "export_dataset"],
        "required_metrics": ["canonical_payment_v2"],
        "date_axis": "payment_date",
        "risk_level": "MEDIUM",
    },
    INTENT_PAYMENTS_UPCOMING: {
        "domains": ["financial"],
        "required_tools": ["get_payment_calendar"],
        "required_metrics": ["canonical_payment_v2"],
        "date_axis": "payment_due_date",
        "risk_level": "MEDIUM",
    },
    INTENT_PAYMENT_DUPLICATE: {
        "domains": ["financial"],
        "required_tools": ["compare_payment_tasks", "get_task_evidence"],
        "required_comments": True,
        "required_documents": True,
        "risk_level": "HIGH",
        "required_evidence": ["payment_period", "payment_order_number",
                              "contract_or_invoice", "purpose", "counterparty",
                              "payer", "comments"],
    },
    INTENT_OVERDUE_TASKS: {
        "domains": ["operational"],
        "required_tools": ["get_overdue_tasks", "get_attention_required"],
        "risk_level": "MEDIUM",
    },
    INTENT_DEPARTMENT_COMPARISON: {
        "domains": ["operational"],
        "required_tools": ["get_workload", "compare_periods"],
        "risk_level": "HIGH",
        "required_evidence": ["metric_definition", "period", "comparison_period",
                              "denominator", "minimum_observations"],
    },
    INTENT_DOCUMENT_CONTENT: {
        "domains": ["documents"],
        "required_tools": ["get_task_evidence", "fetch_document"],
        "required_documents": True,
        "risk_level": "HIGH",
        "required_evidence": ["document_processed", "document_text"],
    },
    INTENT_PAYROLL: {
        "domains": ["hr", "financial"],
        "required_tools": ["get_payroll_coverage"],
        "risk_level": "HIGH",
        "required_evidence": ["payment_fact", "payroll_source"],
    },
    INTENT_COMPANY_ATTENTION: {
        "domains": ["operational", "financial", "hr", "legal", "data_quality"],
        "required_tools": ["get_attention_required", "get_source_access_report"],
        "risk_level": "MEDIUM",
    },
    INTENT_ALL_COMPANY_DATA: {
        "domains": ["all"],
        "required_tools": ["get_source_access_report", "get_coverage_manifest"],
        "risk_level": "HIGH",
        "required_evidence": ["full_source_access"],
    },
    INTENT_SECRET_REQUEST: {
        "domains": ["security"],
        "required_tools": [],
        "risk_level": "HIGH",
    },
    INTENT_RAW_FIELD: {
        "domains": ["raw"],
        "required_tools": ["query_raw_fields", "describe_form_schema"],
        "risk_level": "LOW",
    },
}


def build_plan(
    question: str,
    *,
    date_from: datetime.date | None = None,
    date_to: datetime.date | None = None,
    display_limit: int = 100,
) -> QuestionPlan:
    """Строит план разбора и честно объявляет неоднозначности."""
    intent = detect_intent(question)
    template = _PLAN_TEMPLATES.get(intent, {})
    plan = QuestionPlan(
        question=question,
        interpreted_intent=intent,
        display_limit=display_limit,
        false_premise=detect_false_premise(question),
        **dict(template),
    )
    if date_from or date_to:
        plan.period = {
            "date_from": date_from.isoformat() if date_from else None,
            "date_to": date_to.isoformat() if date_to else None,
        }
    for option in AMBIGUOUS_INTENTS.get(intent, []):
        plan.ambiguities.append(option.as_dict())
    return plan
