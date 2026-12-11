"""Classify similar payment tasks from their full evidence bundle.

Equal amounts, dates or counterparties are signals for review, not proof of a
duplicate. The decision must consider period, contract, payment order,
purpose and other fields available in the source task.
"""

from __future__ import annotations

import datetime
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from app.services.canonical.task_evidence import (
    DOCUMENT_NOT_INGESTED,
    TaskEvidenceBundle,
    build_bundles,
)

# --- классы решения (раздел 6) --------------------------------------------

CONFIRMED_DUPLICATE = "CONFIRMED_DUPLICATE"
LIKELY_DUPLICATE = "LIKELY_DUPLICATE"
POSSIBLE_SIMILARITY = "POSSIBLE_SIMILARITY"
RECURRING_PAYMENT = "RECURRING_PAYMENT"
DIFFERENT_PERIOD = "DIFFERENT_PERIOD"
DIFFERENT_CONTRACT = "DIFFERENT_CONTRACT"
DIFFERENT_PAYMENT_ORDER = "DIFFERENT_PAYMENT_ORDER"
RELATED_SPLIT_PAYMENT = "RELATED_SPLIT_PAYMENT"
NOT_DUPLICATE = "NOT_DUPLICATE"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"

#: Решения, означающие «это НЕ дубль». Вынесены списком, потому что
#: вызывающему важно именно это различие, а не конкретная причина.
NOT_DUPLICATE_DECISIONS = frozenset({
    NOT_DUPLICATE, DIFFERENT_PERIOD, DIFFERENT_CONTRACT,
    DIFFERENT_PAYMENT_ORDER, RECURRING_PAYMENT,
})

# --- поля, по которым сравниваем -------------------------------------------
#
# Имена полей формы указаны так, как их видит человек в Pyrus. Список
# намеренно шире, чем «сумма/дата/плательщик»: раздел 6 требует минимум
# этого набора, и именно его нехватка породила ложный дубль.

_PERIOD_FIELDS = ("период", "период оплаты", "отчетный период", "отчётный период")
_CONTRACT_FIELDS = ("договор", "номер договора", "№ договора", "контракт")
_PURPOSE_FIELDS = ("требование", "назначение платежа", "назначение", "комментарий к оплате")
_ORDER_FIELDS = ("номер платежного поручения", "номер платёжного поручения", "№ пп")
_TAX_FIELDS = ("вид налога", "тип налога")
_RECIPIENT_FIELDS = ("получатель", "наименование (получатель)", "контрагент")
_INN_FIELDS = ("инн (получатель)", "инн", "инн контрагента")
_OBJECT_FIELDS = ("объект", "site_object", "выбор объекта")

#: A contract reference may occur inside a longer purpose string, so it is
#: extracted separately instead of comparing whole sentences.
_CONTRACT_RE = re.compile(
    r"(?:догово\w*|контракт\w*)\s*№?\s*([A-Za-zА-Яа-я0-9][-A-Za-zА-Яа-я0-9/._]{3,})",
    re.IGNORECASE,
)


@dataclass
class PaymentComparison:
    left_task_id: int
    right_task_id: int
    decision: str
    confidence: str
    reason: str
    matching_fields: dict[str, Any] = field(default_factory=dict)
    distinguishing_fields: dict[str, Any] = field(default_factory=dict)
    comments_compared: int = 0
    documents_compared: int = 0
    unprocessed_documents: int = 0
    evidence_links: list[str] = field(default_factory=list)
    missing_evidence: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "left_task_id": self.left_task_id,
            "right_task_id": self.right_task_id,
            "decision": self.decision,
            "is_duplicate": self.decision in (CONFIRMED_DUPLICATE, LIKELY_DUPLICATE),
            "confidence": self.confidence,
            "reason": self.reason,
            "matching_fields": self.matching_fields,
            "distinguishing_fields": self.distinguishing_fields,
            "comments_compared": self.comments_compared,
            "documents_compared": self.documents_compared,
            "unprocessed_documents": self.unprocessed_documents,
            "evidence_links": self.evidence_links,
            "missing_evidence": self.missing_evidence,
        }


def _norm(value: Any) -> str | None:
    if value is None:
        return None
    text_value = " ".join(str(value).split()).strip().lower()
    return text_value or None


def _extract_contract(bundle: TaskEvidenceBundle) -> str | None:
    """Номер договора: сначала отдельное поле, затем из текста требования."""
    direct = bundle.field_by_name(*_CONTRACT_FIELDS)
    if direct:
        return _norm(direct)
    canonical = (bundle.canonical.get("payment") or {}).get("contract_number")
    if canonical:
        return _norm(canonical)
    for name in _PURPOSE_FIELDS:
        value = bundle.field_by_name(name)
        if not value:
            continue
        match = _CONTRACT_RE.search(str(value))
        if match:
            return _norm(match.group(1).rstrip(".,;"))
    return None


def _amount(bundle: TaskEvidenceBundle) -> Decimal | None:
    payment = bundle.canonical.get("payment") or {}
    raw = payment.get("amount_total")
    if raw is None:
        return None
    return Decimal(str(raw))


def _payment_date(bundle: TaskEvidenceBundle) -> datetime.date | None:
    payment = bundle.canonical.get("payment") or {}
    value = payment.get("payment_date")
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    return None


def _facts(bundle: TaskEvidenceBundle) -> dict[str, Any]:
    """Сравнимый срез задачи: и витрина, и сырые поля формы."""
    payment = bundle.canonical.get("payment") or {}
    return {
        "form_id": bundle.identity.get("form_id"),
        "amount": _amount(bundle),
        "currency": payment.get("currency"),
        "payment_date": _payment_date(bundle),
        "due_date": payment.get("due_date"),
        "planned_payment_date": payment.get("planned_payment_date"),
        "payment_order_number": _norm(
            payment.get("payment_order_number") or bundle.field_by_name(*_ORDER_FIELDS)
        ),
        "payer": _norm(payment.get("payer_legal_entity_name")),
        "counterparty": _norm(
            payment.get("counterparty_name") or bundle.field_by_name(*_RECIPIENT_FIELDS)
        ),
        "counterparty_inn": _norm(
            payment.get("counterparty_inn") or bundle.field_by_name(*_INN_FIELDS)
        ),
        "period": _norm(bundle.field_by_name(*_PERIOD_FIELDS)),
        "contract": _extract_contract(bundle),
        "purpose": _norm(bundle.field_by_name(*_PURPOSE_FIELDS)),
        "tax_type": _norm(bundle.field_by_name(*_TAX_FIELDS)),
        "site_object": _norm(payment.get("site_object") or bundle.field_by_name(*_OBJECT_FIELDS)),
    }


def compare_payments(
    left: TaskEvidenceBundle, right: TaskEvidenceBundle
) -> PaymentComparison:
    """Решение по паре платежей на основании полного контекста."""
    a, b = _facts(left), _facts(right)

    matching: dict[str, Any] = {}
    distinguishing: dict[str, Any] = {}
    for key in a:
        av, bv = a[key], b[key]
        if av is None and bv is None:
            continue
        if av == bv:
            matching[key] = av
        else:
            distinguishing[key] = {"left": av, "right": bv}

    unprocessed = sum(
        1
        for bundle in (left, right)
        for att in bundle.attachments
        if att.get("reason") == DOCUMENT_NOT_INGESTED
        or (att.get("document_id") and att.get("extraction_status") not in
            ("DONE", "UNSUPPORTED_FORMAT", "CORRUPTED", "EMPTY"))
    )
    missing = sorted(set(left.missing_evidence) | set(right.missing_evidence))
    links = [
        str(left.identity.get("pyrus_url") or ""),
        str(right.identity.get("pyrus_url") or ""),
    ]
    base: dict[str, Any] = {
        "matching_fields": matching,
        "distinguishing_fields": distinguishing,
        "comments_compared": len(left.comments) + len(right.comments),
        "documents_compared": len(left.attachments) + len(right.attachments),
        "unprocessed_documents": unprocessed,
        "evidence_links": [link for link in links if link],
        "missing_evidence": missing,
    }

    def result(decision: str, confidence: str, reason: str) -> PaymentComparison:
        return PaymentComparison(
            left_task_id=left.task_id, right_task_id=right.task_id,
            decision=decision, confidence=confidence, reason=reason, **base,
        )

    # Разные суммы или валюты — сравнивать нечего.
    if a["amount"] != b["amount"] or a["currency"] != b["currency"]:
        return result(
            NOT_DUPLICATE, "high",
            "суммы или валюты различаются — дублем быть не может",
        )

    # --- доказанные расхождения по ОСНОВАНИЮ платежа ----------------------
    #
    # Порядок важен: период — самый частый и самый показательный признак
    # повторяющегося платежа, и именно он различал задачи из инцидента.
    if a["period"] and b["period"] and a["period"] != b["period"]:
        same_contract = bool(a["contract"] and a["contract"] == b["contract"])
        if same_contract:
            return result(
                RECURRING_PAYMENT, "high",
                f"один договор {a['contract']}, разные периоды "
                f"({a['period']} и {b['period']}) — повторяющийся платёж, не дубль",
            )
        return result(
            DIFFERENT_PERIOD, "high",
            f"разные периоды: {a['period']} и {b['period']}",
        )

    if a["contract"] and b["contract"] and a["contract"] != b["contract"]:
        return result(
            DIFFERENT_CONTRACT, "high",
            f"разные договоры: {a['contract']} и {b['contract']}",
        )

    if (
        a["payment_order_number"]
        and b["payment_order_number"]
        and a["payment_order_number"] != b["payment_order_number"]
    ):
        # Разные платёжные поручения — это два РАЗНЫХ факта оплаты. Дублем
        # они были бы только при совпадающем основании, а его здесь нет.
        return result(
            DIFFERENT_PAYMENT_ORDER, "high",
            f"разные номера платёжных поручений: "
            f"{a['payment_order_number']} и {b['payment_order_number']}",
        )

    if a["counterparty_inn"] and b["counterparty_inn"] and (
        a["counterparty_inn"] != b["counterparty_inn"]
    ):
        return result(NOT_DUPLICATE, "high", "разные получатели по ИНН")

    # --- расхождений не нашли: достаточно ли доказательств? ---------------
    if unprocessed:
        return result(
            INSUFFICIENT_EVIDENCE, "low",
            f"не обработано вложений: {unprocessed} — они могут содержать "
            "основание платежа (счёт, требование), решение преждевременно",
        )

    decisive = ("period", "contract", "payment_order_number", "purpose")
    known = [k for k in decisive if a.get(k) is not None and b.get(k) is not None]
    if not known:
        return result(
            INSUFFICIENT_EVIDENCE, "low",
            "совпали сумма, дата и плательщик, но период, договор, номер ПП и "
            "назначение неизвестны — по трём совпавшим полям дубль не устанавливается",
        )

    if a["period"] and a["period"] == b["period"] and a["contract"] == b["contract"]:
        if a["payment_order_number"] and a["payment_order_number"] == b["payment_order_number"]:
            return result(
                CONFIRMED_DUPLICATE, "high",
                "совпали период, договор и номер платёжного поручения — "
                "одно и то же основание оплачено дважды",
            )
        return result(
            LIKELY_DUPLICATE, "medium",
            "совпали период и договор при равной сумме и дате; номера "
            "платёжных поручений не позволяют разделить платежи",
        )

    return result(
        POSSIBLE_SIMILARITY, "low",
        "совпадений недостаточно для вывода: основание платежа совпадает не полностью",
    )


def compare_task_pair(
    db: Session, left_task_id: int, right_task_id: int
) -> PaymentComparison | dict[str, Any]:
    """Сравнение пары задач по их полному контексту."""
    bundles = build_bundles(db, [left_task_id, right_task_id])
    missing = [t for t in (left_task_id, right_task_id) if t not in bundles]
    if missing:
        return {
            "error": "TASKS_NOT_FOUND",
            "missing_task_ids": missing,
            "detail": "задача отсутствует в Hub — сравнивать нечего",
        }
    return compare_payments(bundles[left_task_id], bundles[right_task_id])


def find_similar_payments(
    db: Session, task_id: int, *, limit: int = 20
) -> dict[str, Any]:
    """Кандидаты на дубль для одной задачи, каждый — с решением.

    Кандидатов подбираем по совпадению суммы и даты (дешёвый признак), а
    РЕШЕНИЕ принимаем по полному контексту каждого. Именно так и должно
    быть: сумма с датой открывают вопрос, а не закрывают его.
    """
    from sqlalchemy import text as _text

    base = build_bundles(db, [task_id]).get(task_id)
    if base is None:
        return {"error": "TASK_NOT_FOUND", "task_id": task_id}

    payment = base.canonical.get("payment") or {}
    if payment.get("amount_total") is None:
        return {
            "task_id": task_id,
            "candidates": [],
            "note": "у задачи нет разрешённой суммы платежа — сравнивать не с чем",
        }

    rows = db.execute(
        _text(
            """
            SELECT t.pyrus_task_id
            FROM payment_facts pf
            JOIN pyrus_tasks t ON t.id = pf.task_id
            WHERE pf.amount_total = :amount
              AND pf.currency IS NOT DISTINCT FROM :currency
              AND t.pyrus_task_id <> :tid
              AND pf.validation_status = 'valid'
            ORDER BY pf.payment_date DESC NULLS LAST
            LIMIT :limit
            """
        ),
        {
            "amount": payment["amount_total"],
            "currency": payment.get("currency"),
            "tid": task_id,
            "limit": limit,
        },
    ).all()

    candidate_ids = [int(r[0]) for r in rows]
    candidates = build_bundles(db, candidate_ids)
    comparisons = [
        compare_payments(base, candidates[cid]).as_dict()
        for cid in candidate_ids
        if cid in candidates
    ]
    confirmed = [c for c in comparisons if c["decision"] == CONFIRMED_DUPLICATE]
    return {
        "task_id": task_id,
        "amount": str(payment["amount_total"]),
        "currency": payment.get("currency"),
        "candidates_examined": len(comparisons),
        "confirmed_duplicates": len(confirmed),
        "comparisons": comparisons,
        "note": (
            "Кандидаты найдены по совпадению суммы и валюты; решение по каждому "
            "принято по полному контексту задачи (период, договор, номер ПП, "
            "требование). Совпадение суммы и даты само по себе дублем не является."
        ),
    }
