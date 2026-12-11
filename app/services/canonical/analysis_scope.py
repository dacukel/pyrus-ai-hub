"""GATE E.4D, разделы 3/12/13/14: контракт полноты и доказательности ответа.

ЧТО БЫЛО СЛОМАНО. Ответ по первым 100 строкам из 278 подавался как анализ
всего набора. Формально инструмент не врал — он вернул то, что вернул, —
но потребитель не мог отличить полный разбор от среза, потому что в
ответе не было ни одного числа, по которому это видно.

Здесь три вещи, которых не хватало:

  * счётчики выборки (сколько всего, сколько посчитано, сколько показано);
  * `analysis_scope`, отличающий FULL_SET от PARTIAL_SAMPLE;
  * учёт доказательств: доступные комментарии и документы отдельно от
    ИСПОЛЬЗОВАННЫХ, потому что наличие документа не означает, что его
    прочитали.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# --- полнота выборки (раздел 12) ------------------------------------------

FULL_SET = "FULL_SET"
PARTIAL_SAMPLE = "PARTIAL_SAMPLE"
EMPTY_SET = "EMPTY_SET"

# --- уровни риска утверждения (раздел 4) ----------------------------------

RISK_LOW = "LOW"
RISK_MEDIUM = "MEDIUM"
RISK_HIGH = "HIGH"

CLAIM_ESTABLISHED = "ESTABLISHED"
CLAIM_PRELIMINARY = "PRELIMINARY_HYPOTHESIS"
CLAIM_INSUFFICIENT = "INSUFFICIENT_EVIDENCE"

#: Утверждения, которые нельзя делать без полного контекста задач.
#: Список закрытый: если вывод попадает сюда, он проходит через гейт
#: доказательств, а не через уверенность формулировки.
HIGH_RISK_CLAIMS = frozenset({
    "duplicate_payment", "erroneous_payment", "financial_anomaly", "abuse",
    "candidate_hired", "employee_terminated", "actual_headcount", "payroll_amount",
    "department_underperforms", "legal_risk", "document_conclusion",
})


@dataclass
class AnalysisScope:
    """Счётчики выборки. Считаются, а не декларируются."""

    total_records: int = 0
    records_aggregated: int = 0
    records_returned: int = 0
    records_displayed: int = 0
    pagination_complete: bool = True

    @property
    def analysis_scope(self) -> str:
        if self.total_records == 0:
            return EMPTY_SET
        if self.records_aggregated >= self.total_records and self.pagination_complete:
            return FULL_SET
        return PARTIAL_SAMPLE

    @property
    def is_full_set(self) -> bool:
        return self.analysis_scope == FULL_SET

    def as_dict(self) -> dict[str, Any]:
        result = {
            "total_records": self.total_records,
            "records_aggregated": self.records_aggregated,
            "records_returned": self.records_returned,
            "records_displayed": self.records_displayed,
            "pagination_complete": self.pagination_complete,
            "analysis_scope": self.analysis_scope,
        }
        if self.analysis_scope == PARTIAL_SAMPLE:
            result["warning"] = (
                f"Посчитано {self.records_aggregated} из {self.total_records} — "
                "это ВЫБОРКА, а не полный набор. Выводы о распределении, "
                "тенденциях и аномалиях по ней делать нельзя."
            )
        return result


@dataclass
class EvidenceUsage:
    """Доступно против ИСПОЛЬЗОВАНО — раздел 13."""

    comments_available: int = 0
    comments_used: int = 0
    documents_available: int = 0
    documents_processed: int = 0
    documents_used: int = 0
    unprocessed_documents: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "comments_available": self.comments_available,
            "comments_used": self.comments_used,
            "documents_available": self.documents_available,
            "documents_processed": self.documents_processed,
            "documents_used": self.documents_used,
            "unprocessed_documents": self.unprocessed_documents,
        }

    def blocks_high_claim(self) -> bool:
        """Мешают ли необработанные документы окончательному выводу.

        Раздел 13: если документов доступно больше, чем обработано, и они
        МОГУТ изменить решение — окончательный вывод запрещён.
        """
        return self.unprocessed_documents > 0 or (
            self.documents_available > self.documents_processed
        )


@dataclass
class QueryEvidenceManifest:
    """Манифест доказательств одного owner-facing запроса (раздел 3)."""

    question: str = ""
    interpreted_intent: str = ""
    required_evidence_types: list[str] = field(default_factory=list)
    sources_considered: list[int] = field(default_factory=list)
    tasks_considered: list[int] = field(default_factory=list)
    tasks_fully_loaded: list[int] = field(default_factory=list)
    missing_evidence: list[str] = field(default_factory=list)
    blocked_evidence: list[str] = field(default_factory=list)
    scope: AnalysisScope = field(default_factory=AnalysisScope)
    usage: EvidenceUsage = field(default_factory=EvidenceUsage)
    as_of: Any = None
    freshness: str | None = None

    @property
    def coverage(self) -> dict[str, Any]:
        considered = len(self.tasks_considered) or 1
        return {
            "tasks_considered": len(self.tasks_considered),
            "tasks_fully_loaded": len(self.tasks_fully_loaded),
            "full_context_pct": round(
                100.0 * len(self.tasks_fully_loaded) / considered, 2
            ),
            "analysis_scope": self.scope.analysis_scope,
        }

    def classify_claim(self, risk: str) -> tuple[str, str]:
        """(статус утверждения, причина) для заданного уровня риска.

        Гейт раздела 4: HIGH требует полного контекста КАЖДОЙ релевантной
        задачи. Не хватило — вывод остаётся гипотезой, и называть его
        «дублем» или «аномалией» нельзя.
        """
        if risk != RISK_HIGH:
            if not self.scope.is_full_set and risk == RISK_MEDIUM:
                return CLAIM_PRELIMINARY, (
                    "тенденция посчитана по выборке, а не по полному набору"
                )
            return CLAIM_ESTABLISHED, ""

        if not self.tasks_considered:
            return CLAIM_INSUFFICIENT, "нет ни одной задачи в основании вывода"
        if len(self.tasks_fully_loaded) < len(self.tasks_considered):
            missing = len(self.tasks_considered) - len(self.tasks_fully_loaded)
            return CLAIM_INSUFFICIENT, (
                f"полный контекст загружен не для всех задач: не хватает {missing}"
            )
        if not self.scope.is_full_set:
            return CLAIM_INSUFFICIENT, (
                f"вывод строится на {self.scope.records_aggregated} из "
                f"{self.scope.total_records} записей"
            )
        if self.usage.blocks_high_claim():
            return CLAIM_INSUFFICIENT, (
                f"не обработано документов: {self.usage.unprocessed_documents} — "
                "они могут содержать основание, меняющее вывод"
            )
        if self.missing_evidence:
            return CLAIM_INSUFFICIENT, (
                f"не хватает доказательств: {', '.join(self.missing_evidence)}"
            )
        return CLAIM_ESTABLISHED, ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "question": self.question,
            "interpreted_intent": self.interpreted_intent,
            "required_evidence_types": self.required_evidence_types,
            "sources_considered": self.sources_considered,
            "tasks_considered": len(self.tasks_considered),
            "tasks_fully_loaded": len(self.tasks_fully_loaded),
            "evidence_usage": self.usage.as_dict(),
            "missing_evidence": self.missing_evidence,
            "blocked_evidence": self.blocked_evidence,
            "coverage": self.coverage,
            "scope": self.scope.as_dict(),
            "as_of": self.as_of,
            "freshness": self.freshness,
        }
