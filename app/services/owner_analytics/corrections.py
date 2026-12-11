"""GATE E.4D.1D, раздел 12: хранилище исправлений разобранных ошибок.

ЗАЧЕМ ХРАНИТЬ ОШИБКУ. Неверный вывод уже был сделан и уже повлиял на
решение. Заменить его правильным и забыть — значит потерять причину, по
которой он стал возможен, и получить ту же ошибку в другой формулировке.
Correction хранит оба утверждения, корневую причину и ссылку на тест,
который эту причину закрывает.

ПОЧЕМУ БЕЗ ТЕСТА ИСПРАВЛЕНИЕ НЕ СЧИТАЕТСЯ. Запись «мы поняли, что были
неправы» — обещание. Регрессионный тест — защита. Поэтому
regression_test_id входит в контракт, а фикстуры ниже привязаны к
конкретным тестам.

ЧЕГО ЗДЕСЬ НЕТ. Записи через коннектор. Хранилище пополняется из CLI,
админ-интерфейса или подтверждённого регрессионного сценария; коннектор
остаётся read-only, и внешняя модель не может задним числом переписать
историю собственных ошибок.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.owner_analytics import AnalysisCorrection
from app.services.owner_analytics import evidence

CONTRACT_VERSION = "gate_e4d1d_corrections_v1"

STATUS_APPLIED = "applied"
STATUS_PROPOSED = "proposed"
STATUS_REVERTED = "reverted"


def _hash(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def record_correction(
    db: Session,
    *,
    created_by: str,
    original_claim: str,
    corrected_claim: str,
    root_cause: str,
    original_claim_class: str | None = None,
    corrected_claim_class: str | None = None,
    question: str | None = None,
    analysis_run_id: str | None = None,
    new_evidence: dict[str, Any] | None = None,
    affected_task_ids: list[int] | None = None,
    rule_version_before: str | None = None,
    rule_version_after: str | None = None,
    regression_test_id: str | None = None,
    provenance: str | None = None,
    correction_id: str | None = None,
) -> AnalysisCorrection:
    """Записывает разобранную ошибку. Идемпотентно по correction_id."""
    cid = correction_id or f"cor_{uuid.uuid4().hex[:20]}"
    existing = db.execute(
        select(AnalysisCorrection).where(AnalysisCorrection.correction_id == cid)
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    row = AnalysisCorrection(
        correction_id=cid,
        created_by=created_by,
        analysis_run_id=analysis_run_id,
        question=question,
        original_claim=original_claim,
        original_claim_class=original_claim_class,
        original_evidence_hash=_hash({"claim": original_claim,
                                      "class": original_claim_class}),
        corrected_claim=corrected_claim,
        corrected_claim_class=corrected_claim_class,
        new_evidence=new_evidence,
        affected_task_ids=affected_task_ids,
        root_cause=root_cause,
        rule_version_before=rule_version_before,
        rule_version_after=rule_version_after,
        regression_test_id=regression_test_id,
        status=STATUS_APPLIED,
        provenance=provenance,
    )
    db.add(row)
    db.flush()
    return row


#: Три инцидента, каждый из которых реально произошёл в этом проекте.
#: Хранятся как фикстуры, потому что именно на них проверяется, что
#: хранилище исправлений отражает действительность, а не заполнено
#: примерами.
MANDATORY_FIXTURES: tuple[dict[str, Any], ...] = (
    {
        "correction_id": "cor_fixture_payment_duplicate",
        "created_by": "gate_e4d1d",
        "question": "Эти два платежа — дубль?",
        "original_claim": (
            "Задачи 7000000001 и 7000000001 — дублирующие платежи: совпадают "
            "сумма и дата."
        ),
        "original_claim_class": evidence.CONFIRMED_FACT,
        "corrected_claim": (
            "Это два самостоятельных платежа одного регулярного обязательства: "
            "разные расчётные периоды и разные номера платёжных поручений."
        ),
        "corrected_claim_class": evidence.CONFIRMED_FACT,
        "root_cause": (
            "Вывод сделан по трём совпавшим полям. Период платежа и номер "
            "платёжного поручения не были загружены вовсе, а инструмента, "
            "показывающего полный контекст задачи, тогда не существовало."
        ),
        "affected_task_ids": [7000000001, 7000000001],
        "new_evidence": {
            "decision_class": "RECURRING_PAYMENT",
            "checked": ["payment_period", "payment_order_number", "purpose",
                        "counterparty", "payer"],
        },
        "rule_version_before": "amount_and_date_only",
        "rule_version_after": "gate_e4d_payment_duplicates_v1",
        "regression_test_id": (
            "tests/integration/test_gate_e4d1d_owner_analytics.py"
            "::test_payment_duplicate_requires_period_and_order"
        ),
        "provenance": "GATE E.4D, живой инцидент ложного вывода о дубле",
    },
    {
        "correction_id": "cor_fixture_headcount_484",
        "created_by": "gate_e4d1d",
        "question": "Сколько в компании действующих сотрудников?",
        "original_claim": "В компании 484 действующих сотрудника.",
        "original_claim_class": evidence.CONFIRMED_FACT,
        "corrected_claim": (
            "Фактическая численность из Pyrus не выводится. 484 — "
            "арифметическая прикидка «495 карточек минус 11 увольнений»; "
            "увольнений на самом деле 39, карточек на 19 больше, чем людей, "
            "а поля состояния занятости в Pyrus нет."
        ),
        "corrected_claim_class": evidence.USER_DEFINED_ARITHMETIC_ESTIMATE,
        "root_cause": (
            "Число задач использовано вместо количества личностей и вместо "
            "состояния занятости. Ни одно из трёх предположений разности не "
            "проверялось: что карточка равна человеку, что учтены все "
            "увольнения, что уволенный имел карточку."
        ),
        "affected_task_ids": [],
        "new_evidence": {
            "employee_card_task_count": 495,
            "confirmed_unique_employee_count": 476,
            "termination_task_count": 39,
            "confirmed_active_headcount": None,
            "headcount_status": evidence.NOT_DERIVABLE_FROM_PYRUS,
        },
        "rule_version_before": "cards_minus_terminations",
        "rule_version_after": "gate_e4d1c3a1_hr_metrics_v1",
        "regression_test_id": (
            "tests/integration/test_gate_e4d1c3a1_hr_metric_semantics.py"
            "::test_484_stays_a_user_estimate"
        ),
        "provenance": "GATE E.4D.1C.3, разбор контракта численности",
    },
    {
        "correction_id": "cor_fixture_compare_periods_money",
        "created_by": "gate_e4d1d",
        "question": "Сколько компания реально заплатила за период?",
        "original_claim": (
            "Сумма из compare_periods — это фактически уплаченные деньги за "
            "период."
        ),
        "original_claim_class": evidence.CONFIRMED_FACT,
        "corrected_claim": (
            "Фактические выплаты считаются по canonical_payment_v2 с осью "
            "payment_date. Сумма compare_periods складывает произвольные "
            "money-поля, среди которых НДС, стоимость договора, размер долга и "
            "ставка сотрудника."
        ),
        "corrected_claim_class": evidence.CONFIRMED_FACT,
        "root_cause": (
            "Показатели разных бизнес-сущностей сложены в один: у них разная "
            "единица и разная зернистость, и сумма не измеряет ничего."
        ),
        "affected_task_ids": [],
        "new_evidence": {
            "correct_metric": "canonical_payment_v2",
            "correct_date_axis": "payment_date",
            "forbidden_metrics": ["legacy_field_fact_sum", "contract_value",
                                  "debt_amount", "salary_rate", "vat_amount"],
        },
        "rule_version_before": "legacy_field_fact_sum",
        "rule_version_after": "canonical_payment_v2",
        "regression_test_id": (
            "tests/integration/test_gate_e4d1d_owner_analytics.py"
            "::test_financial_attention_uses_canonical_only"
        ),
        "provenance": "GATE E.1, переход на payment_facts",
    },
)


def seed_mandatory_fixtures(db: Session) -> dict[str, Any]:
    """Заводит три обязательных исправления, если их ещё нет."""
    created = []
    for fixture in MANDATORY_FIXTURES:
        before = db.execute(
            select(AnalysisCorrection.id).where(
                AnalysisCorrection.correction_id == fixture["correction_id"])
        ).scalar_one_or_none()
        record_correction(db, **fixture)
        if before is None:
            created.append(fixture["correction_id"])
    db.flush()
    return {
        "contract_version": CONTRACT_VERSION,
        "fixtures_total": len(MANDATORY_FIXTURES),
        "fixtures_created": created,
        "as_of": datetime.datetime.now(datetime.UTC).isoformat(),
    }


def list_corrections(db: Session, *, limit: int = 50) -> list[dict[str, Any]]:
    rows = db.execute(
        select(AnalysisCorrection)
        .order_by(AnalysisCorrection.id.desc()).limit(limit)
    ).scalars().all()
    return [
        {
            "correction_id": r.correction_id,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "created_by": r.created_by,
            "question": r.question,
            "original_claim": r.original_claim,
            "original_claim_class": r.original_claim_class,
            "corrected_claim": r.corrected_claim,
            "corrected_claim_class": r.corrected_claim_class,
            "root_cause": r.root_cause,
            "affected_task_ids": r.affected_task_ids,
            "rule_version_before": r.rule_version_before,
            "rule_version_after": r.rule_version_after,
            "regression_test_id": r.regression_test_id,
            "status": r.status,
            "provenance": r.provenance,
        }
        for r in rows
    ]


def coverage(db: Session) -> dict[str, Any]:
    """Сколько исправлений защищено регрессионным тестом."""
    rows = db.execute(select(AnalysisCorrection)).scalars().all()
    with_test = [r for r in rows if r.regression_test_id]
    return {
        "corrections_total": len(rows),
        "with_regression_test": len(with_test),
        "without_regression_test": len(rows) - len(with_test),
        "coverage_percent": round(100.0 * len(with_test) / len(rows), 2) if rows else 0.0,
        "mandatory_fixture_ids": [f["correction_id"] for f in MANDATORY_FIXTURES],
        "mandatory_present": sorted(
            {r.correction_id for r in rows}
            & {f["correction_id"] for f in MANDATORY_FIXTURES}
        ),
    }
