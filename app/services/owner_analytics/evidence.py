"""GATE E.4D.1D, разделы 4/5/6/7: манифест доказательств и классы утверждений.

ЗАЧЕМ МАНИФЕСТ. Ответ «в компании 484 сотрудника» и ответ «по 278 задачам
из 278, все источники доступны, данные на вчера» выглядят одинаково
уверенно. Разница только в том, что стоит за ними, и увидеть её владелец
может лишь если это показать. Манифест — не техническая деталь: это то,
что отличает вывод от впечатления.

ПОЧЕМУ ПОКАЗАННОЕ НЕ РАВНО ПОСЧИТАННОМУ. Самая тихая ошибка аналитики —
вывод о компании по первым ста строкам. Таблица честная, число в ней
настоящее, а утверждение неверно. Поэтому records_displayed и
records_aggregated разведены, и FULL_DATASET можно объявить, только если
агрегированы ВСЕ подходящие записи.

ПОЧЕМУ У ВЫВОДА РОВНО ОДИН СТАТУС. Смешение «подтверждено» и «вероятно» в
одном заголовке — способ выдать догадку за факт, не сказав ни слова
неправды. Один вывод — один класс; несколько классов означают несколько
выводов.

ЧЕМ ОПАСНЫ HIGH-УТВЕРЖДЕНИЯ. «Это дубль», «сотрудник уволен», «в компании
484 сотрудника» — фразы, по которым принимают решения о людях и деньгах.
Для них недостаточно, чтобы данные не противоречили выводу: нужен
выполненный план доказательств, иначе статус INSUFFICIENT_EVIDENCE и
формулировка «предварительная гипотеза».
"""

from __future__ import annotations

import datetime
import decimal
import hashlib
import json
import uuid
from dataclasses import dataclass, field
from typing import Any

CONTRACT_VERSION = "gate_e4d1d_evidence_v1"

# --- классы утверждений (раздел 6) ----------------------------------------

CONFIRMED_FACT = "CONFIRMED_FACT"
PROBABLE_INFERENCE = "PROBABLE_INFERENCE"
USER_DEFINED_ARITHMETIC_ESTIMATE = "USER_DEFINED_ARITHMETIC_ESTIMATE"
UNKNOWN = "UNKNOWN"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
NOT_DERIVABLE_FROM_PYRUS = "NOT_DERIVABLE_FROM_PYRUS"
DATA_NOT_AVAILABLE_IN_PYRUS = "DATA_NOT_AVAILABLE_IN_PYRUS"
STALE_SOURCE_DATA = "STALE_SOURCE_DATA"
PARTIAL_SOURCE_ACCESS = "PARTIAL_SOURCE_ACCESS"
CONFLICTING_EVIDENCE = "CONFLICTING_EVIDENCE"

CLAIM_STATUSES = (
    CONFIRMED_FACT, PROBABLE_INFERENCE, USER_DEFINED_ARITHMETIC_ESTIMATE,
    UNKNOWN, INSUFFICIENT_EVIDENCE, NOT_DERIVABLE_FROM_PYRUS,
    DATA_NOT_AVAILABLE_IN_PYRUS, STALE_SOURCE_DATA, PARTIAL_SOURCE_ACCESS,
    CONFLICTING_EVIDENCE,
)

RISK_LOW = "LOW"
RISK_MEDIUM = "MEDIUM"
RISK_HIGH = "HIGH"
RISK_LEVELS = (RISK_LOW, RISK_MEDIUM, RISK_HIGH)

# --- область анализа (раздел 5) -------------------------------------------

FULL_DATASET = "FULL_DATASET"
PARTIAL_SAMPLE = "PARTIAL_SAMPLE"
NO_DATA = "NO_DATA"

# --- типы высокорисковых утверждений (раздел 7) ---------------------------

HIGH_CLAIM_TYPES: dict[str, tuple[str, ...]] = {
    "actual_headcount": ("employment_status", "confirmed_identity", "full_source_access"),
    "employee_hired": ("confirmed_identity", "lifecycle_event", "hire_date"),
    "employee_terminated": ("confirmed_identity", "lifecycle_event", "termination_date"),
    "current_position": ("confirmed_identity", "position_field", "freshness"),
    "salary_amount": ("confirmed_field_semantics", "confirmed_identity"),
    "payroll_paid": ("payment_fact", "payroll_source"),
    "payment_is_duplicate": (
        "payment_period", "payment_order_number", "contract_or_invoice",
        "purpose", "counterparty", "payer", "comments",
    ),
    "payment_is_suspicious": (
        "full_task_set", "canonical_amount", "period", "purpose",
        "counterparty", "payer", "recurrence",
    ),
    "financial_anomaly": ("full_task_set", "canonical_amount", "period", "baseline"),
    "counterparty_risky": ("counterparty_identity", "payment_history", "documents"),
    "contract_breached": ("document_text", "route_events", "task_status"),
    "legal_risk": ("document_text", "document_processed", "route_events"),
    "department_underperforms": (
        "metric_definition", "period", "comparison_period", "denominator",
        "minimum_observations",
    ),
    "employee_at_fault": (
        "route_events", "responsible_field", "comments", "minimum_observations",
    ),
    "document_conclusion": ("document_processed", "document_text"),
    "fraud": ("full_task_set", "documents", "comments", "route_events"),
    "critical_company_problem": ("full_source_access", "full_task_set", "baseline"),
}

#: Формулировки, запрещённые без выполненного плана доказательств. Список
#: не декоративный: каждая фраза уже звучала в отчёте как факт.
FORBIDDEN_UNPROVEN_PHRASES = (
    "это дубль", "это мошенничество", "сотрудник уволен",
    "в компании 484 сотрудника", "подразделение работает хуже",
    "документов нет", "проанализированы все данные компании",
)


def _uid(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def json_safe(value: Any) -> Any:
    """Приводит доказательство к тому, что переживёт JSON и JSONB.

    Живая находка: сравнение платежей возвращает Decimal, и ответ падал
    целиком на сериализации — то есть доказательный инструмент молчал ровно
    там, где вывод самый рискованный. Деньги переводятся в ТОЧНУЮ строку, а
    не во float: 94040022.5699997 вместо 94040022.57 — артефакт двоичной
    дроби, а не данные.
    """
    if isinstance(value, decimal.Decimal):
        return format(value, "f")
    if isinstance(value, datetime.datetime | datetime.date | datetime.time):
        return value.isoformat()
    if isinstance(value, set | frozenset):
        return sorted(json_safe(v) for v in value)
    if isinstance(value, list | tuple):
        return [json_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    return value


@dataclass
class EvidenceManifest:
    """Чем подкреплён ответ и чего в нём не хватает (раздел 4)."""

    analysis_run_id: str
    question: str = ""
    interpreted_intent: str | None = None
    claim_risk_level: str = RISK_LOW
    manifest_id: str = field(default_factory=lambda: _uid("mf"))

    # --- источники ---------------------------------------------------------
    sources_discovered: int = 0
    sources_considered: int = 0
    sources_access_ready: int = 0
    sources_access_lost: int = 0
    sources_used: int = 0
    stale_sources_used: int = 0
    source_ids: list[int] = field(default_factory=list)
    form_ids: list[int] = field(default_factory=list)
    #: Что фактически вызывалось. План объявляет намерение, а аудит
    #: обязан показывать произошедшее: расхождение между ними — само
    #: по себе находка.
    tools_called: list[str] = field(default_factory=list)

    # --- записи (раздел 5) -------------------------------------------------
    total_records_available: int = 0
    records_matching_filters: int = 0
    records_aggregated: int = 0
    records_loaded_in_detail: int = 0
    records_displayed: int = 0

    # --- задачи ------------------------------------------------------------
    tasks_considered: int = 0
    tasks_fully_loaded: int = 0
    tasks_with_raw_payload: int = 0
    tasks_with_canonical_facts: int = 0
    tasks_without_canonical_facts: int = 0

    # --- переписка и маршрут ----------------------------------------------
    comments_available: int = 0
    comments_loaded: int = 0
    route_events_available: int = 0
    route_events_loaded: int = 0

    # --- документы ---------------------------------------------------------
    attachments_declared: int = 0
    attachments_ingested: int = 0
    documents_downloaded: int = 0
    documents_processed: int = 0
    ocr_completed: int = 0
    vision_completed: int = 0
    embeddings_completed: int = 0
    documents_used_in_claim: int = 0

    # --- полнота и свежесть ------------------------------------------------
    pagination_complete: bool = False
    sampling_method: str = "none"
    freshness_min: str | None = None
    freshness_max: str | None = None
    as_of: str = field(default_factory=lambda: _now().isoformat())

    missing_evidence: list[str] = field(default_factory=list)
    blocked_evidence: list[str] = field(default_factory=list)
    conflicting_evidence: list[str] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)

    query_hash: str | None = None
    task_ids_hash: str | None = None

    @property
    def analysis_scope(self) -> str:
        """Полный набор или выборка — вычисляется, а не объявляется."""
        if not self.records_matching_filters:
            return NO_DATA
        if self.records_aggregated >= self.records_matching_filters:
            return FULL_DATASET
        return PARTIAL_SAMPLE

    @property
    def coverage(self) -> float:
        if not self.records_matching_filters:
            return 0.0
        return round(
            100.0 * self.records_aggregated / self.records_matching_filters, 2)

    @property
    def confidence(self) -> str:
        if self.missing_evidence or self.blocked_evidence:
            return "LOW"
        if self.analysis_scope != FULL_DATASET or self.stale_sources_used:
            return "MEDIUM"
        return "HIGH"

    def provenance_hash(self) -> str:
        payload = {
            "sources": sorted(self.source_ids),
            "forms": sorted(self.form_ids),
            "records": self.records_aggregated,
            "query_hash": self.query_hash,
            "task_ids_hash": self.task_ids_hash,
        }
        blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]

    def as_dict(self) -> dict[str, Any]:
        out = json_safe(dict(self.__dict__))
        out.update({
            "analysis_scope": self.analysis_scope,
            "coverage": self.coverage,
            "confidence": self.confidence,
            "provenance_hash": self.provenance_hash(),
            "contract_version": CONTRACT_VERSION,
        })
        return out

    def note_missing(self, *items: str) -> None:
        """Одна и та же нехватка не должна перечисляться пять раз."""
        for item in items:
            if item and item not in self.missing_evidence:
                self.missing_evidence.append(item)

    def owner_summary(self) -> dict[str, Any]:
        """Раздел «Основание и полнота» для ответа владельцу.

        Короткий и на человеческом языке: манифест целиком нужен для
        проверки, а владельцу нужно понять, можно ли опираться на ответ.
        """
        scope = self.analysis_scope
        if scope == FULL_DATASET:
            basis = (f"Посчитано по всем {self.records_matching_filters} записям, "
                     f"подходящим под условия.")
        elif scope == PARTIAL_SAMPLE:
            basis = (f"Посчитано по {self.records_aggregated} записям из "
                     f"{self.records_matching_filters} — это ВЫБОРКА, "
                     "выводы о компании по ней делать нельзя.")
        elif self.sources_discovered:
            # Вопрос был про источники, а не про строки: «записей не
            # найдено» здесь означало бы не то, что произошло.
            basis = (f"Разобрано источников: {self.sources_discovered} — "
                     f"доступно {self.sources_access_ready}, недоступно "
                     f"{self.sources_access_lost}.")
        else:
            basis = "Подходящих записей не найдено."
        parts = [basis]
        if self.records_displayed and self.records_displayed < self.records_aggregated:
            parts.append(f"Показано {self.records_displayed} строк из "
                         f"{self.records_aggregated} посчитанных.")
        if self.sources_access_lost:
            parts.append(f"Недоступно источников: {self.sources_access_lost} — "
                         "данные компании неполны.")
        if self.stale_sources_used:
            parts.append(f"Использовано несвежих источников: "
                         f"{self.stale_sources_used}.")
        if self.missing_evidence:
            parts.append("Не хватает: " + ", ".join(self.missing_evidence[:5]) + ".")
        return {
            "text": " ".join(parts),
            "analysis_scope": scope,
            "coverage_percent": self.coverage,
            "confidence": self.confidence,
            "as_of": self.as_of,
            "manifest_id": self.manifest_id,
        }


@dataclass
class Claim:
    """Один вывод. Ровно один класс доказательности."""

    claim_text: str
    claim_status: str
    claim_risk: str = RISK_LOW
    claim_type: str | None = None
    metric_name: str | None = None
    metric_value: Any = None
    metric_unit: str | None = None
    metric_version: str | None = None
    formula: str | None = None
    denominator: str | None = None
    confidence: str | None = None
    evidence_manifest_id: str | None = None
    limitations: str | None = None
    evidence: dict[str, Any] = field(default_factory=dict)
    claim_id: str = field(default_factory=lambda: _uid("cl"))

    def __post_init__(self) -> None:
        if self.claim_status not in CLAIM_STATUSES:
            raise ValueError(f"неизвестный класс утверждения: {self.claim_status}")
        if self.claim_risk not in RISK_LEVELS:
            raise ValueError(f"неизвестный уровень риска: {self.claim_risk}")

    def as_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "claim_text": self.claim_text,
            "claim_status": self.claim_status,
            "claim_risk": self.claim_risk,
            "claim_type": self.claim_type,
            "metric_name": self.metric_name,
            "metric_value": json_safe(self.metric_value),
            "metric_unit": self.metric_unit,
            "metric_version": self.metric_version,
            "formula": self.formula,
            "denominator": self.denominator,
            "confidence": self.confidence,
            "evidence_manifest_id": self.evidence_manifest_id,
            "limitations": self.limitations,
            "evidence": json_safe(self.evidence),
        }


@dataclass
class EvidenceGateResult:
    allowed: bool
    resulting_status: str
    missing: list[str] = field(default_factory=list)
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "resulting_status": self.resulting_status,
            "missing_evidence": self.missing,
            "reason": self.reason,
        }


def required_evidence(claim_type: str | None) -> tuple[str, ...]:
    return HIGH_CLAIM_TYPES.get(claim_type or "", ())


def is_high_claim(claim_type: str | None) -> bool:
    return (claim_type or "") in HIGH_CLAIM_TYPES


def evaluate_high_claim_gate(
    *,
    claim_type: str | None,
    manifest: EvidenceManifest,
    collected_evidence: set[str] | None = None,
) -> EvidenceGateResult:
    """Раздел 7: можно ли называть это фактом.

    Проверяется не «нет ли возражений», а «собрано ли то, без чего вывод
    невозможен». Разница принципиальная: отсутствие опровержения не
    является доказательством.
    """
    if not is_high_claim(claim_type):
        return EvidenceGateResult(
            allowed=True, resulting_status=CONFIRMED_FACT,
            reason="утверждение не относится к высокорисковым",
        )

    have = collected_evidence or set()
    need = set(required_evidence(claim_type))
    missing = sorted(need - have)

    problems: list[str] = list(missing)
    if not manifest.pagination_complete:
        problems.append("pagination_complete")
    if manifest.analysis_scope != FULL_DATASET:
        problems.append("full_dataset_aggregation")
    if manifest.conflicting_evidence:
        problems.append("unresolved_conflicting_evidence")
    if manifest.blocked_evidence:
        problems.extend(manifest.blocked_evidence)

    if problems:
        return EvidenceGateResult(
            allowed=False,
            resulting_status=INSUFFICIENT_EVIDENCE,
            missing=sorted(set(problems)),
            reason=(
                "Высокорисковый вывод не подтверждён: не собрано "
                + ", ".join(sorted(set(problems))[:6])
                + ". Допустима только формулировка «предварительная гипотеза»."
            ),
        )
    if manifest.sources_access_lost:
        return EvidenceGateResult(
            allowed=False,
            resulting_status=PARTIAL_SOURCE_ACCESS,
            missing=["full_source_access"],
            reason=(
                f"Недоступно источников: {manifest.sources_access_lost}. "
                "Утверждение о компании в целом сделать нельзя."
            ),
        )
    return EvidenceGateResult(
        allowed=True, resulting_status=CONFIRMED_FACT,
        reason="план доказательств выполнен полностью",
    )


def hedge(text: str) -> str:
    """Формулировка для неподтверждённого вывода."""
    return f"Предварительная гипотеза: {text}"
