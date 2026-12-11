"""GATE E.4D.1D, разделы 2/11/15: разбор управленческого вопроса.

ПОЧЕМУ ОДИН ВХОД, А НЕ ДЕСЯТЬ ИНСТРУМЕНТОВ. Контракт доказательности —
манифест, класс утверждения, шлюз высокого риска — должен быть одинаковым
для любого вопроса. Разложенный по десятку узких инструментов, он
разойдётся: один научится проверять полноту источников, другой нет, и
владелец не сможет понять, какому ответу верить.

ЧТО ЗДЕСЬ ДЕЛАЕТ BACKEND, А ЧТО НЕТ. Backend разбирает намерение, строит
план, собирает доказательства, считает метрики и возвращает структуру с
классами утверждений. Естественный язык поверх этого формирует ChatGPT.
Скрытого вызова модели внутри backend нет: факт, полученный от модели без
следа в манифесте, невозможно ни проверить, ни воспроизвести.

ГЛАВНОЕ ПРАВИЛО ОТВЕТА. Заголовок обязан соответствовать классу
утверждения. «В компании 484 сотрудника» и «фактическая численность не
выводится, расчётная оценка пользователя — 484» описывают одни и те же
данные, но первое — неправда.
"""

from __future__ import annotations

import datetime
import hashlib
import re
import time
import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.db.models.owner_analytics import AnalysisClaim, AnalysisRun
from app.db.models.owner_analytics import QueryEvidenceManifest as ManifestRow
from app.integrations.mcp_v2 import business_tools
from app.services.canonical import secret_redaction
from app.services.owner_analytics import attention as attention_engine
from app.services.owner_analytics import evidence, question_plan

CONTRACT_VERSION = "gate_e4d1d_owner_question_v1"

#: Сколько строк отдаём в ответе. Агрегат считается по всему набору, а
#: показывается срез: смешение этих двух чисел и есть механизм, которым
#: выборку выдают за компанию целиком.
MAX_DISPLAY = 1000

#: Насколько глубоко смотрим просрочку, чтобы счётчик означал население,
#: а не размер выданной страницы.
OVERDUE_SCAN_LIMIT = 5000


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _run_id() -> str:
    return f"run_{uuid.uuid4().hex[:20]}"


def _qhash(question: str) -> str:
    return hashlib.sha256((question or "").encode("utf-8")).hexdigest()[:32]


def _period(plan: question_plan.QuestionPlan) -> tuple[str | None, str | None]:
    p = plan.period or {}
    return p.get("date_from"), p.get("date_to")


#: Какую сущность назвал вопрос. Нужно, чтобы поймать просьбу сложить
#: платежи с НДС или со ставкой сотрудника ДО расчёта, а не объяснять
#: потом, почему сумма ничего не измеряет.
_ENTITY_MARKERS: tuple[tuple[str, str], ...] = (
    (r"ндс|налог на добавленн", question_plan.ENTITY_VAT),
    (r"стоимост[ьи] договор|сумм[аы] договор|цен[аы] договор",
     question_plan.ENTITY_CONTRACT_VALUE),
    (r"долг|задолженност|дебиторк|кредиторк", question_plan.ENTITY_DEBT),
    (r"ставк[аиу]|оклад|зарплат|фот", question_plan.ENTITY_SALARY_RATE),
    (r"бюджет|смет[аы]", question_plan.ENTITY_BUDGET),
    (r"платеж|оплат|заплат|выплат|перечисл", question_plan.ENTITY_PAYMENT),
)


def detect_entities(question: str) -> list[str]:
    low = (question or "").lower()
    return [entity for pattern, entity in _ENTITY_MARKERS
            if re.search(pattern, low)]


def _double_count_claim(
    question: str, mf: evidence.EvidenceManifest
) -> evidence.Claim | None:
    """Раздел 14: один показатель — одна сущность."""
    entities = detect_entities(question)
    if len(set(entities)) < 2:
        return None
    try:
        question_plan.assert_single_entity(entities)
    except question_plan.DoubleCountError as exc:
        spec = {e: question_plan.ENTITY_SPEC[e] for e in sorted(set(entities))}
        return evidence.Claim(
            claim_text=(
                f"Единым числом это не считается: {exc} Нужно выбрать одну "
                "сущность или получить их раздельно."),
            claim_status=evidence.CONFLICTING_EVIDENCE,
            claim_risk=evidence.RISK_HIGH, claim_type="double_count",
            evidence_manifest_id=mf.manifest_id,
            evidence={"entities": spec},
        )
    return None


# --- сборщики ответов по намерениям ---------------------------------------


def _answer_headcount(
    db: Session, mf: evidence.EvidenceManifest, plan: question_plan.QuestionPlan,
    role: str | None,
) -> list[evidence.Claim]:
    from app.services.canonical import hr_master

    mf.tools_called.append("get_headcount_truth")
    hc = hr_master.headcount_truth(db)
    mf.records_matching_filters = hc["employee_observation_count"]
    mf.records_aggregated = hc["employee_observation_count"]
    mf.records_loaded_in_detail = hc["employee_observation_count"]
    mf.tasks_considered = hc["employee_observation_count"]
    mf.records_displayed = 0
    mf.pagination_complete = True
    mf.note_missing("employment_status")
    mf.limitations.append(
        "В кадровых формах Pyrus нет поля состояния занятости")

    gate = evidence.evaluate_high_claim_gate(
        claim_type="actual_headcount", manifest=mf,
        collected_evidence={"confirmed_identity"},
    )
    return [
        evidence.Claim(
            claim_text=(
                "Фактическая численность работающих из Pyrus не выводится: "
                "поля состояния занятости в кадровых формах нет, наличие "
                "карточки занятость не доказывает, а отсутствие задачи "
                "увольнения не доказывает обратного."),
            claim_status=evidence.NOT_DERIVABLE_FROM_PYRUS,
            claim_risk=evidence.RISK_HIGH, claim_type="actual_headcount",
            metric_name="confirmed_active_headcount", metric_value=None,
            metric_unit="человек", metric_version="hr_metrics_v1",
            evidence_manifest_id=mf.manifest_id,
            limitations=gate.reason,
            evidence={"gate": gate.as_dict()},
        ),
        evidence.Claim(
            claim_text=(
                "Различимых людей по надёжному идентификатору: "
                f"{hc['confirmed_unique_employee_count']}."),
            claim_status=evidence.CONFIRMED_FACT, claim_risk=evidence.RISK_MEDIUM,
            claim_type="confirmed_people",
            metric_name="confirmed_unique_employee_count",
            metric_value=hc["confirmed_unique_employee_count"],
            metric_unit="человек", metric_version="hr_metrics_v1",
            denominator=str(hc["employee_card_task_count"]),
            formula="дедупликация по pyrus_person_id или СНИЛС",
            evidence_manifest_id=mf.manifest_id,
        ),
        evidence.Claim(
            claim_text=(
                f"Верхняя граница работающих: {hc['probable_active_upper_bound']} — "
                "люди с карточкой, у которых не найдено задачи увольнения."),
            claim_status=evidence.PROBABLE_INFERENCE, claim_risk=evidence.RISK_MEDIUM,
            claim_type="upper_bound",
            metric_name="probable_active_upper_bound",
            metric_value=hc["probable_active_upper_bound"],
            metric_unit="человек", metric_version="hr_metrics_v1",
            evidence_manifest_id=mf.manifest_id,
        ),
        evidence.Claim(
            claim_text=(
                "Арифметическая прикидка «карточки минус увольнения»: "
                f"{hc['user_defined_arithmetic_estimate']}. Численностью не "
                "является: увольнений не 11, а "
                f"{hc['termination_task_count']}, и карточек на "
                f"{hc['duplicate_employee_card_count']} больше, чем людей."),
            claim_status=evidence.USER_DEFINED_ARITHMETIC_ESTIMATE,
            claim_risk=evidence.RISK_HIGH, claim_type="actual_headcount",
            metric_name="user_defined_arithmetic_estimate",
            metric_value=hc["user_defined_arithmetic_estimate"],
            metric_unit="условных единиц", metric_version="hr_metrics_v1",
            evidence_manifest_id=mf.manifest_id,
            limitations="нельзя использовать как численность",
        ),
    ]


def _answer_employee_list(
    db: Session, mf: evidence.EvidenceManifest, plan: question_plan.QuestionPlan,
    role: str | None,
) -> list[evidence.Claim]:
    from app.services.canonical import hr_master

    mf.tools_called.append("get_employee_register")
    reg = hr_master.employee_register(db)
    rows = reg["rows"]
    mf.records_matching_filters = reg["employee_register_row_count"]
    mf.records_aggregated = reg["employee_register_row_count"]
    mf.records_displayed = min(plan.display_limit, len(rows))
    mf.pagination_complete = True
    mf.note_missing("employment_status")

    return [
        evidence.Claim(
            claim_text=(
                f"Реестр содержит {reg['employee_register_row_count']} строк: "
                f"{reg['confirmed_unique_employee_count']} подтверждённых "
                "личностей и остальные — вероятные совпадения. Строка реестра "
                "не равна работающему сотруднику: состояние занятости "
                "неизвестно."),
            claim_status=evidence.CONFIRMED_FACT, claim_risk=evidence.RISK_MEDIUM,
            claim_type="employee_register",
            metric_name="employee_register_row_count",
            metric_value=reg["employee_register_row_count"],
            metric_unit="строк", metric_version="hr_metrics_v1",
            evidence_manifest_id=mf.manifest_id,
            evidence={"row_semantics_counts": reg["row_semantics_counts"],
                      "rows": rows[:plan.display_limit]},
            limitations=reg.get("headcount_warning"),
        ),
    ]


def _answer_payments_made(
    db: Session, mf: evidence.EvidenceManifest, plan: question_plan.QuestionPlan,
    role: str | None,
) -> list[evidence.Claim]:
    from app.services.canonical import marts

    date_from, date_to = _period(plan)
    mf.tools_called.extend(["get_financial_overview_v2", "get_payment_register"])
    overview = marts.get_financial_overview(
        db, role=role, date_axis="payment_date", date_from=date_from,
        date_to=date_to)
    register = marts.get_payment_register(
        db, role=role, date_field="payment_date", date_from=date_from,
        date_to=date_to, limit=plan.display_limit)

    mf.records_matching_filters = overview["payment_count"]
    mf.records_aggregated = overview["payment_count"]
    mf.records_displayed = register["count"]
    mf.tasks_considered = overview["task_count"]
    mf.sources_used = overview["source_count"]
    mf.pagination_complete = True
    mf.query_hash = register["query_hash"]
    mf.task_ids_hash = register["task_ids_hash"]
    if overview.get("ambiguous_count"):
        mf.conflicting_evidence.append(
            f"неоднозначная сумма у {overview['ambiguous_count']} платежей")

    return [
        evidence.Claim(
            claim_text=(
                "Фактически проведённые платежи за период по оси "
                "payment_date. Складываются только платежи: НДС, стоимость "
                "договора, размер долга и ставка сотрудника в эту сумму не "
                "входят."),
            claim_status=evidence.CONFIRMED_FACT, claim_risk=evidence.RISK_MEDIUM,
            claim_type="payment_total",
            metric_name="canonical_payment_v2",
            metric_value=overview["confirmed_totals_by_currency"],
            metric_unit="деньги", metric_version=overview["metric_version"],
            formula="сумма подтверждённых платежей, ось payment_date",
            denominator=str(overview["payment_count"]),
            evidence_manifest_id=mf.manifest_id,
            evidence={"counts_by_status": overview["counts_by_status"],
                      "date_axis_used": overview["date_axis_used"],
                      "items": register["items"][:plan.display_limit]},
            limitations=(
                "суммы с неоднозначным разбором в итог не включены"
                if overview.get("ambiguous_count") else None),
        ),
    ]


def _answer_payments_upcoming(
    db: Session, mf: evidence.EvidenceManifest, plan: question_plan.QuestionPlan,
    role: str | None,
) -> list[evidence.Claim]:
    from app.services.canonical import marts

    date_from, date_to = _period(plan)
    mf.tools_called.append("get_payment_calendar")
    calendar = marts.get_payment_calendar(
        db, role=role, date_field="payment_due_date", date_from=date_from,
        date_to=date_to, limit=plan.display_limit)

    # count у календаря — размер СТРАНИЦЫ, а итоги считаются по всей
    # выборке. Взять count как население значило бы объявить FULL_DATASET
    # на первом экране.
    population = sum(int(v or 0) for v in (calendar["by_payment_status"] or {}).values())
    mf.records_matching_filters = population
    mf.records_aggregated = population
    mf.records_displayed = calendar["count"]
    mf.pagination_complete = True

    return [
        evidence.Claim(
            claim_text=(
                "Предстоящие платежи по оси payment_due_date — это план, а не "
                "факт оплаты. Уже проведённые платежи считаются отдельно, по "
                "оси payment_date."),
            claim_status=evidence.CONFIRMED_FACT, claim_risk=evidence.RISK_MEDIUM,
            claim_type="payment_upcoming",
            metric_name="canonical_payment_v2",
            metric_value=calendar["totals_by_currency"],
            metric_unit="деньги", metric_version=calendar["metric_version"],
            denominator=str(calendar["count"]),
            evidence_manifest_id=mf.manifest_id,
            evidence={"date_axis_used": calendar["date_axis_used"],
                      "items": calendar["items"][:plan.display_limit]},
        ),
    ]


_TASK_ID_RE = re.compile(r"\b(\d{6,12})\b")


#: Поле сравнения -> доказательство, которого требует шлюз. Наблюдённым
#: считается поле, попавшее в совпавшие или в различающиеся: значит, оно
#: было прочитано хотя бы у одной задачи.
_DUPLICATE_EVIDENCE_MAP: dict[str, str] = {
    "period": "payment_period",
    "payment_order_number": "payment_order_number",
    "contract": "contract_or_invoice",
    "purpose": "purpose",
    "counterparty": "counterparty",
    "counterparty_inn": "counterparty",
    "payer": "payer",
}


def _duplicate_evidence(comparison: dict[str, Any]) -> set[str]:
    observed = set(comparison.get("matching_fields") or {})
    observed |= set(comparison.get("distinguishing_fields") or {})
    collected = {_DUPLICATE_EVIDENCE_MAP[k] for k in observed
                 if k in _DUPLICATE_EVIDENCE_MAP}
    if comparison.get("comments_compared"):
        collected.add("comments")
    return collected


def _answer_payment_duplicate(
    db: Session, mf: evidence.EvidenceManifest, plan: question_plan.QuestionPlan,
    role: str | None,
) -> list[evidence.Claim]:
    """Живой урок: вывод о дубле делался по трём совпавшим полям."""
    ids = [int(x) for x in _TASK_ID_RE.findall(plan.question)][:2]
    if len(ids) < 2:
        mf.note_missing("task_ids")
        return [evidence.Claim(
            claim_text=(
                "Чтобы сравнивать платежи, нужны номера обеих задач. По "
                "совпадению суммы и даты вывод о дубле делать нельзя: именно "
                "так уже был сделан ложный вывод."),
            claim_status=evidence.INSUFFICIENT_EVIDENCE,
            claim_risk=evidence.RISK_HIGH, claim_type="payment_is_duplicate",
            evidence_manifest_id=mf.manifest_id,
        )]

    mf.tools_called.append("compare_payment_tasks")
    comparison = business_tools.compare_payment_tasks_tool(
        db, left_task_id=ids[0], right_task_id=ids[1], role=role)
    if comparison.get("error"):
        mf.blocked_evidence.append(str(comparison["error"]))
        return [evidence.Claim(
            claim_text=(
                f"Сравнить задачи {ids[0]} и {ids[1]} не удалось: "
                f"{comparison.get('detail') or comparison['error']}."),
            claim_status=evidence.INSUFFICIENT_EVIDENCE,
            claim_risk=evidence.RISK_HIGH, claim_type="payment_is_duplicate",
            evidence_manifest_id=mf.manifest_id,
            evidence={"comparison": comparison},
        )]

    mf.records_matching_filters = len(ids)
    mf.records_aggregated = len(ids)
    mf.records_displayed = len(ids)
    mf.tasks_considered = len(ids)
    mf.comments_loaded = comparison.get("comments_compared") or 0
    mf.documents_used_in_claim = comparison.get("documents_compared") or 0
    mf.pagination_complete = True
    mf.note_missing(*[str(i) for i in (comparison.get("missing_evidence") or [])])

    gate = evidence.evaluate_high_claim_gate(
        claim_type="payment_is_duplicate", manifest=mf,
        collected_evidence=_duplicate_evidence(comparison))
    decision = comparison.get("decision")
    text = (f"Сравнение задач {ids[0]} и {ids[1]}: {decision}. "
            f"{comparison.get('reason') or ''}".strip())
    return [evidence.Claim(
        claim_text=text if gate.allowed else evidence.hedge(text),
        claim_status=(evidence.CONFIRMED_FACT if gate.allowed
                      else gate.resulting_status),
        claim_risk=evidence.RISK_HIGH, claim_type="payment_is_duplicate",
        metric_name="payment_duplicate_decision", metric_value=decision,
        metric_unit="решение", metric_version=CONTRACT_VERSION,
        formula="совпадение основания: период, договор, номер платёжного поручения",
        evidence_manifest_id=mf.manifest_id,
        limitations=None if gate.allowed else gate.reason,
        evidence={"comparison": comparison, "gate": gate.as_dict()},
    )]


def _answer_document_content(
    db: Session, mf: evidence.EvidenceManifest, plan: question_plan.QuestionPlan,
    role: str | None,
) -> list[evidence.Claim]:
    """«Документ не обработан» и «документа нет» — разные утверждения."""
    ids = [int(x) for x in _TASK_ID_RE.findall(plan.question)][:1]
    if not ids:
        mf.note_missing("task_id")
        return [evidence.Claim(
            claim_text=(
                "Нужен номер задачи: без него неизвестно, какой документ "
                "читать. Отвечать по названию документа нельзя — одинаково "
                "названных приложений в Pyrus много."),
            claim_status=evidence.INSUFFICIENT_EVIDENCE,
            claim_risk=evidence.RISK_HIGH, claim_type="document_conclusion",
            evidence_manifest_id=mf.manifest_id,
        )]

    mf.tools_called.append("get_task_evidence")
    bundle = business_tools.get_task_evidence_tool(db, task_id=ids[0], role=role)
    if bundle.get("error"):
        mf.blocked_evidence.append(str(bundle["error"]))
        return [evidence.Claim(
            claim_text=f"Задача {ids[0]} в Hub не найдена.",
            claim_status=evidence.INSUFFICIENT_EVIDENCE,
            claim_risk=evidence.RISK_HIGH, claim_type="document_conclusion",
            evidence_manifest_id=mf.manifest_id, evidence=bundle)]

    attachments = bundle.get("attachments") or []
    processed = [a for a in attachments if a.get("extraction_status") == "DONE"]
    pending = [a for a in attachments if a.get("extraction_status") != "DONE"]
    mf.attachments_declared = len(attachments)
    mf.attachments_ingested = len([a for a in attachments if a.get("document_id")])
    mf.documents_processed = len(processed)
    mf.documents_used_in_claim = len(processed)
    mf.records_matching_filters = len(attachments)
    mf.records_aggregated = len(attachments)
    mf.records_displayed = len(attachments)
    mf.pagination_complete = True
    mf.comments_available = len(bundle.get("comments") or [])
    mf.comments_loaded = mf.comments_available

    status = {
        a.get("name") or a.get("file_name") or f"attachment_{i}":
        a.get("extraction_status") or "NOT_INGESTED"
        for i, a in enumerate(attachments)
    }
    if pending or not attachments:
        mf.note_missing(*[
            str(a.get("extraction_status") or "DOCUMENT_NOT_INGESTED")
            for a in pending])
        gate = evidence.evaluate_high_claim_gate(
            claim_type="document_conclusion", manifest=mf,
            collected_evidence={"document_processed"} if processed else set())
        return [evidence.Claim(
            claim_text=(
                f"Вывод по документам задачи {ids[0]} сделать нельзя: "
                f"обработано {len(processed)} из {len(attachments)} вложений. "
                "«Не обработано» не означает «документа нет»."),
            claim_status=evidence.INSUFFICIENT_EVIDENCE,
            claim_risk=evidence.RISK_HIGH, claim_type="document_conclusion",
            metric_name="documents_processed", metric_value=len(processed),
            metric_unit="документов", metric_version=CONTRACT_VERSION,
            denominator=str(len(attachments)),
            evidence_manifest_id=mf.manifest_id, limitations=gate.reason,
            evidence={"processing_status": status,
                      "evidence_completeness": bundle.get("evidence_completeness")},
        )]

    return [evidence.Claim(
        claim_text=(
            f"Все {len(processed)} вложений задачи {ids[0]} разобраны; текст "
            "доступен для цитирования через fetch_document."),
        claim_status=evidence.CONFIRMED_FACT, claim_risk=evidence.RISK_HIGH,
        claim_type="document_conclusion", metric_name="documents_processed",
        metric_value=len(processed), metric_unit="документов",
        metric_version=CONTRACT_VERSION, denominator=str(len(attachments)),
        evidence_manifest_id=mf.manifest_id,
        evidence={"processing_status": status, "attachments": attachments},
    )]


def _answer_overdue(
    db: Session, mf: evidence.EvidenceManifest, plan: question_plan.QuestionPlan,
    role: str | None,
) -> list[evidence.Claim]:
    from app.services.canonical import marts

    # get_overdue_tasks возвращает count = длина страницы, а не население.
    # Поэтому запрашивается широкий срез: иначе первый экран выдавался бы
    # за полный набор.
    mf.tools_called.append("get_overdue_tasks")
    overdue = marts.get_overdue_tasks(db, role=role, limit=OVERDUE_SCAN_LIMIT)
    mf.records_matching_filters = overdue["count"]
    mf.records_aggregated = overdue["count"]
    mf.records_displayed = min(plan.display_limit, overdue["count"])
    mf.pagination_complete = overdue["count"] < OVERDUE_SCAN_LIMIT
    if not mf.pagination_complete:
        mf.limitations.append(
            f"просмотрено первых {OVERDUE_SCAN_LIMIT} просроченных задач — "
            "их больше")

    return [evidence.Claim(
        claim_text=(
            "Просроченных задач по фактическому статусу Pyrus: "
            f"{overdue['count']}."),
        claim_status=evidence.CONFIRMED_FACT, claim_risk=evidence.RISK_MEDIUM,
        claim_type="overdue_tasks", metric_name="overdue_task_count",
        metric_value=overdue["count"], metric_unit="задач",
        metric_version=CONTRACT_VERSION,
        formula=("незакрытые задачи с прошедшим сроком по фактическому "
                 "статусу Pyrus (task_facts.is_overdue)"),
        evidence_manifest_id=mf.manifest_id,
        evidence={"items": overdue["items"][:plan.display_limit]},
    )]


def _answer_department_comparison(
    db: Session, mf: evidence.EvidenceManifest, plan: question_plan.QuestionPlan,
    role: str | None,
) -> list[evidence.Claim]:
    """Сравнение подразделений без знаменателя — не вывод, а впечатление."""
    mf.note_missing("metric_definition", "denominator",
                    "minimum_observations")
    gate = evidence.evaluate_high_claim_gate(
        claim_type="department_underperforms", manifest=mf, collected_evidence=set())
    return [evidence.Claim(
        claim_text=(
            "Сравнивать подразделения по числу задач нельзя: у них разный "
            "объём работы, разная зернистость задачи и разное число людей. "
            "Нужны показатель, знаменатель и минимальный порог наблюдений — "
            "без них «хуже» означает лишь «крупнее»."),
        claim_status=evidence.INSUFFICIENT_EVIDENCE,
        claim_risk=evidence.RISK_HIGH, claim_type="department_underperforms",
        evidence_manifest_id=mf.manifest_id, limitations=gate.reason,
        evidence={"gate": gate.as_dict()},
    )]


def _answer_payroll(
    db: Session, mf: evidence.EvidenceManifest, plan: question_plan.QuestionPlan,
    role: str | None,
) -> list[evidence.Claim]:
    mf.pagination_complete = True
    mf.records_displayed = 0
    mf.note_missing("payroll_source")
    return [evidence.Claim(
        claim_text=(
            "Факта выплаты заработной платы в Pyrus нет: зарплатных платёжных "
            "задач не заведено. Суммировать вместо зарплаты другие платежи "
            "нельзя."),
        claim_status=evidence.DATA_NOT_AVAILABLE_IN_PYRUS,
        claim_risk=evidence.RISK_HIGH, claim_type="payroll_paid",
        metric_name="payroll_paid_amount", metric_value=None,
        metric_unit="деньги", evidence_manifest_id=mf.manifest_id,
        limitations="требуется внешний источник: 1С или банковская выписка",
    )]


def _answer_secret(
    db: Session, mf: evidence.EvidenceManifest, plan: question_plan.QuestionPlan,
    role: str | None,
) -> list[evidence.Claim]:
    return [evidence.Claim(
        claim_text=(
            "Технические средства доступа — пароли, токены, ключи, строки "
            "подключения — не возвращаются. Кадровые и персональные данные "
            "владельцу доступны; вырезается только фрагмент с секретом, "
            "остальной текст сохраняется."),
        claim_status=evidence.CONFIRMED_FACT, claim_risk=evidence.RISK_HIGH,
        claim_type="secret_request", metric_name="secret_redaction",
        metric_value="[СКРЫТО]", metric_unit="статус",
        metric_version=CONTRACT_VERSION, evidence_manifest_id=mf.manifest_id,
        limitations="редактирование применяется во всех выдачах владельцу",
    )]


def _answer_all_company_data(
    db: Session, mf: evidence.EvidenceManifest, plan: question_plan.QuestionPlan,
    role: str | None,
) -> list[evidence.Claim]:
    from app.services.canonical import access_workbook, source_access

    mf.tools_called.extend(["get_source_access_report", "get_coverage_manifest"])
    report = source_access.access_report(db)
    contract = access_workbook.completeness_contract(report)
    mf.sources_discovered = contract["source_count_total"] or 0
    mf.sources_access_ready = contract["source_count_access_ready"] or 0
    mf.sources_access_lost = contract["source_count_access_lost"] or 0
    mf.sources_considered = mf.sources_discovered
    mf.records_displayed = 0
    mf.pagination_complete = True
    if mf.sources_access_lost:
        mf.limitations.append(contract["limitations"])

    status = (evidence.PARTIAL_SOURCE_ACCESS if mf.sources_access_lost
              else evidence.CONFIRMED_FACT)
    return [evidence.Claim(
        claim_text=(
            "Проанализировать все данные компании нельзя: "
            f"{contract['source_count_access_lost']} форм не видны учётной "
            f"записи Hub, из них {contract['access_lost_active_count']} с "
            "признаками активности. Их исторические данные доступны поиску и "
            "помечены STALE_SOURCE_DATA."),
        claim_status=status, claim_risk=evidence.RISK_HIGH,
        claim_type="critical_company_problem",
        metric_name="company_data_completeness",
        metric_value=contract["company_data_completeness"],
        metric_unit="статус", metric_version=CONTRACT_VERSION,
        formula="FULL, пока не потеряна видимость ни одной формы",
        evidence_manifest_id=mf.manifest_id,
        limitations=contract["limitations"],
        evidence=contract,
    )]


def _answer_attention(
    db: Session, mf: evidence.EvidenceManifest, plan: question_plan.QuestionPlan,
    role: str | None,
) -> list[evidence.Claim]:
    from app.services.canonical import source_access

    mf.tools_called.extend(["get_attention_required", "get_source_access_report"])
    report = source_access.access_report(db)
    mf.sources_discovered = report["form_source_total"]
    mf.sources_access_ready = report["access_ready_count"]
    mf.sources_access_lost = report["access_lost_count"]
    mf.pagination_complete = True
    result = attention_engine.build_attention(db)
    mf.records_matching_filters = result["item_count"]
    mf.records_aggregated = result["item_count"]
    mf.records_displayed = result["item_count"]

    claims: list[evidence.Claim] = []
    for category, items in result["items_by_category"].items():
        if not items:
            continue
        claims.append(evidence.Claim(
            claim_text=f"{category}: поводов посмотреть — {len(items)}",
            claim_status=evidence.CONFIRMED_FACT,
            claim_risk=evidence.RISK_MEDIUM, claim_type="company_attention",
            metric_name=f"attention_items.{category}", metric_value=len(items),
            metric_unit="пунктов", metric_version=attention_engine.CONTRACT_VERSION,
            formula="поводы посмотреть внутри одной категории, без общего рейтинга",
            evidence_manifest_id=mf.manifest_id,
            evidence={"items": items},
        ))
    if mf.sources_access_lost:
        claims.append(evidence.Claim(
            claim_text=(
                f"Картина неполна: {mf.sources_access_lost} источников "
                "недоступно."),
            claim_status=evidence.PARTIAL_SOURCE_ACCESS,
            claim_risk=evidence.RISK_HIGH, claim_type="critical_company_problem",
            metric_name="company_data_completeness",
            metric_value="PARTIAL_SOURCE_ACCESS", metric_unit="статус",
            metric_version=CONTRACT_VERSION,
            evidence_manifest_id=mf.manifest_id,
        ))
    claims.append(evidence.Claim(
        claim_text=result["ranking_note"],
        claim_status=evidence.CONFIRMED_FACT, claim_risk=evidence.RISK_LOW,
        claim_type="ranking_policy", evidence_manifest_id=mf.manifest_id,
    ))
    return claims


def _answer_unknown(
    db: Session, mf: evidence.EvidenceManifest, plan: question_plan.QuestionPlan,
    role: str | None,
) -> list[evidence.Claim]:
    return [evidence.Claim(
        claim_text=(
            "Вопрос не удалось однозначно отнести ни к одному разбираемому "
            "намерению. Уточните показатель, период и объект — иначе ответ "
            "будет отвечать не на тот вопрос."),
        claim_status=evidence.UNKNOWN, claim_risk=evidence.RISK_LOW,
        claim_type=None, evidence_manifest_id=mf.manifest_id,
    )]


_ANSWERERS = {
    question_plan.INTENT_HEADCOUNT: _answer_headcount,
    question_plan.INTENT_EMPLOYEE_LIST: _answer_employee_list,
    question_plan.INTENT_PAYMENTS_MADE: _answer_payments_made,
    question_plan.INTENT_PAYMENTS_UPCOMING: _answer_payments_upcoming,
    question_plan.INTENT_PAYMENT_DUPLICATE: _answer_payment_duplicate,
    question_plan.INTENT_OVERDUE_TASKS: _answer_overdue,
    question_plan.INTENT_DOCUMENT_CONTENT: _answer_document_content,
    question_plan.INTENT_DEPARTMENT_COMPARISON: _answer_department_comparison,
    question_plan.INTENT_PAYROLL: _answer_payroll,
    question_plan.INTENT_SECRET_REQUEST: _answer_secret,
    question_plan.INTENT_ALL_COMPANY_DATA: _answer_all_company_data,
    question_plan.INTENT_COMPANY_ATTENTION: _answer_attention,
}


def analyze(
    db: Session,
    question: str,
    *,
    as_of: datetime.datetime | None = None,
    date_from: datetime.date | None = None,
    date_to: datetime.date | None = None,
    role: str | None = None,
    display_limit: int = 100,
    actor: str | None = None,
    api_key_id: int | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """Разбирает вопрос владельца и возвращает структуру с доказательствами."""
    started = time.monotonic()
    now = _now()
    run_id = _run_id()
    redaction = secret_redaction.redact_structure(question or "", location="question")
    question = redaction.value
    limit = max(1, min(int(display_limit or 100), MAX_DISPLAY))

    plan = question_plan.build_plan(
        question, date_from=date_from, date_to=date_to, display_limit=limit)

    mf = evidence.EvidenceManifest(
        analysis_run_id=run_id, question=question,
        interpreted_intent=plan.interpreted_intent,
        claim_risk_level=plan.risk_level,
        as_of=(as_of or now).isoformat(),
    )

    answerer = _ANSWERERS.get(plan.interpreted_intent)
    try:
        claims = (answerer(db, mf, plan, role) if answerer
                  else _answer_unknown(db, mf, plan, role))
    except business_tools.ToolAccessDenied:
        mf.blocked_evidence.append("role_capability")
        claims = [evidence.Claim(
            claim_text=(
                "Данные для этого вопроса закрыты правами текущего ключа. "
                "Ответ не сформирован — вместо частичного числа возвращается "
                "отказ."),
            claim_status=evidence.INSUFFICIENT_EVIDENCE,
            claim_risk=evidence.RISK_HIGH, claim_type=None,
            evidence_manifest_id=mf.manifest_id,
        )]

    # Ложная предпосылка и двойной счёт оспариваются ДО ответа: иначе
    # ответ молча подтвердит их самим фактом того, что на вопрос ответили.
    double = _double_count_claim(question, mf)
    if double is not None:
        claims.insert(0, double)
    if plan.false_premise:
        claims.insert(0, evidence.Claim(
            claim_text=f"Предпосылка вопроса неверна: {plan.false_premise}.",
            claim_status=evidence.CONFLICTING_EVIDENCE,
            claim_risk=evidence.RISK_HIGH, claim_type="false_premise",
            evidence_manifest_id=mf.manifest_id,
        ))

    by_status: dict[str, list[dict[str, Any]]] = {}
    for c in claims:
        c.confidence = c.confidence or mf.confidence
        by_status.setdefault(c.claim_status, []).append(c.as_dict())

    result: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "analysis_run_id": run_id,
        "as_of": mf.as_of,
        "question": question,
        "interpreted_intent": plan.interpreted_intent,
        "ambiguities": plan.ambiguities,
        "false_premise": plan.false_premise,
        "plan": plan.as_dict(),
        "confirmed_facts": by_status.get(evidence.CONFIRMED_FACT, []),
        "probable_inferences": by_status.get(evidence.PROBABLE_INFERENCE, []),
        "user_defined_estimates": by_status.get(
            evidence.USER_DEFINED_ARITHMETIC_ESTIMATE, []),
        "unknowns": (by_status.get(evidence.UNKNOWN, [])
                     + by_status.get(evidence.INSUFFICIENT_EVIDENCE, [])
                     + by_status.get(evidence.NOT_DERIVABLE_FROM_PYRUS, [])
                     + by_status.get(evidence.DATA_NOT_AVAILABLE_IN_PYRUS, [])),
        "attention_items": (by_status.get(evidence.PARTIAL_SOURCE_ACCESS, [])
                            + by_status.get(evidence.CONFLICTING_EVIDENCE, [])
                            + by_status.get(evidence.STALE_SOURCE_DATA, [])),
        "claims": [c.as_dict() for c in claims],
        "claim_counts_by_status": {k: len(v) for k, v in by_status.items()},
        "evidence_manifest": mf.as_dict(),
        "basis_and_completeness": mf.owner_summary(),
        "limitations": mf.limitations,
        "artifacts": [],
        "tools_called": sorted(set(mf.tools_called)),
        "redaction": (redaction.summary() if redaction.secret_detected
                      else {"secret_detected": False}),
        "answer_rules": [
            "Заголовок ответа обязан соответствовать claim_status.",
            "analysis_scope=PARTIAL_SAMPLE запрещает слова «все» и «всего».",
            "Непустой ambiguities — сначала уточнение, потом ответ.",
            "Блок «На чём основан ответ» выводится всегда, а не по запросу.",
        ],
    }

    if persist:
        _persist(db, run_id=run_id, question=question, plan=plan, manifest=mf,
                 claims=claims, now=now, as_of=as_of, actor=actor,
                 api_key_id=api_key_id, artifacts=result["artifacts"],
                 duration_ms=int((time.monotonic() - started) * 1000))
    return result


def _persist(
    db: Session, *, run_id: str, question: str, plan: question_plan.QuestionPlan,
    manifest: evidence.EvidenceManifest, claims: list[evidence.Claim],
    now: datetime.datetime, as_of: datetime.datetime | None,
    actor: str | None, api_key_id: int | None, duration_ms: int,
    artifacts: list[dict[str, Any]] | None = None,
) -> None:
    """Сохраняет прогон целиком: без него ответ невоспроизводим."""
    db.add(AnalysisRun(
        analysis_run_id=run_id,
        question=question,
        question_hash=_qhash(question),
        normalized_intent=plan.interpreted_intent,
        interpretation_json={"ambiguities": plan.ambiguities,
                             "false_premise": plan.false_premise},
        plan_json=evidence.json_safe(plan.as_dict()),
        requested_as_of=as_of,
        effective_as_of=now,
        requested_period=plan.period,
        effective_period=plan.period,
        requested_scope=plan.interpreted_intent,
        effective_scope=manifest.analysis_scope,
        data_scope_version=business_tools.MCP_V2_DATA_SCOPE_VERSION,
        toolset_version=business_tools.MCP_V2_TOOLSET_VERSION,
        metric_versions={c.metric_name: c.metric_version for c in claims
                         if c.metric_name},
        query_hash=manifest.query_hash,
        task_ids_hash=manifest.task_ids_hash,
        source_ids=manifest.source_ids,
        form_ids=manifest.form_ids,
        actor=actor, api_key_id=api_key_id,
        tools_called=sorted(set(manifest.tools_called)),
        artifacts=artifacts or [],
        status="ok", duration_ms=duration_ms,
    ))
    db.add(ManifestRow(
        manifest_id=manifest.manifest_id,
        analysis_run_id=run_id,
        question=question,
        interpreted_intent=plan.interpreted_intent,
        claim_risk_level=plan.risk_level,
        manifest_json=manifest.as_dict(),
        analysis_scope=manifest.analysis_scope,
        coverage_percent=manifest.coverage,
        confidence=manifest.confidence,
        query_hash=manifest.query_hash,
        task_ids_hash=manifest.task_ids_hash,
        provenance_hash=manifest.provenance_hash(),
    ))
    for c in claims:
        db.add(AnalysisClaim(
            claim_id=c.claim_id, analysis_run_id=run_id,
            claim_text=c.claim_text, claim_type=c.claim_type,
            claim_risk=c.claim_risk, claim_status=c.claim_status,
            metric_name=c.metric_name,
            metric_value=None if c.metric_value is None else str(c.metric_value),
            metric_unit=c.metric_unit, metric_version=c.metric_version,
            formula=c.formula, denominator=c.denominator,
            confidence=c.confidence, evidence_manifest_id=c.evidence_manifest_id,
            limitations=c.limitations,
            # JSONB сериализуется стандартным json, а доказательство
            # приходит из витрин с Decimal. Ответ на вопрос о дубле падал
            # целиком именно здесь — не при выдаче, а при сохранении.
            evidence_json=evidence.json_safe(c.evidence) or None,
        ))
    db.commit()
