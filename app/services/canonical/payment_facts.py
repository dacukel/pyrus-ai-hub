"""GATE E.1: сборка task-level payment_facts из per-field financial_facts.

Идемпотентно: повторный прогон по той же задаче даёт тот же результат и не
создаёт второй payment_fact (уникальность (task_id, payment_sequence)).
Сырые financial_facts не изменяются и не удаляются — они остаются
источником компонентов и lineage.
"""

from __future__ import annotations

import datetime
import decimal
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, text
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.db.models.canonical import PaymentFact, PaymentFactComponent
from app.services.canonical import money_roles, payment_status

logger = get_logger(__name__)

DEFAULT_PAYMENT_SEQUENCE = 1


@dataclass
class BackfillStats:
    tasks_seen: int = 0
    payment_facts_written: int = 0
    components_written: int = 0
    resolved: int = 0
    ambiguous: int = 0
    no_payment_amount: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "tasks_seen": self.tasks_seen,
            "payment_facts_written": self.payment_facts_written,
            "components_written": self.components_written,
            "resolved": self.resolved,
            "ambiguous": self.ambiguous,
            "no_payment_amount": self.no_payment_amount,
        }


# Одним запросом забираем всё, что нужно для сборки платежа задачи.
# Имена денежных полей берём из field_mappings — это тот же источник, по
# которому строилась инвентаризация ролей.
_TASK_ROWS_SQL = """
SELECT
    ff.id                AS fact_id,
    ff.task_id           AS task_pk,
    pt.pyrus_task_id     AS pyrus_task_id,
    pt.form_id           AS form_id,
    ff.source_id,
    ff.source_reference,
    fm.pyrus_field_name  AS field_name,
    ff.amount_raw,
    ff.amount_numeric,
    ff.currency,
    ff.vat_raw,
    ff.vat_numeric,
    ff.paid_amount,
    ff.outstanding_amount,
    ff.payment_date,
    ff.planned_payment_date,
    ff.payment_due_date,
    ff.payment_order_number,
    ff.counterparty_id,
    ff.payer_legal_entity_id,
    ff.budget_item,
    ff.cost_center,
    ff.site_object,
    ff.payment_purpose,
    ff.contract_reference,
    ff.validation_status,
    ff.reconciliation_status,
    cp.canonical_name    AS counterparty_name,
    cp.inn               AS counterparty_inn,
    cp.kpp               AS counterparty_kpp,
    payer.canonical_name AS payer_legal_entity_name,
    tf.pyrus_current_step AS current_step,
    tf.business_status,
    pt.is_archived,
    pt.encrypted_raw_payload,
    payer.raw_name AS payer_legal_entity_raw
FROM financial_facts ff
JOIN pyrus_tasks pt ON pt.id = ff.task_id
LEFT JOIN pyrus_sources ps ON ps.id = ff.source_id
LEFT JOIN field_mappings fm
       ON fm.source_id = ps.id
      AND fm.pyrus_field_id::text = ff.source_reference
LEFT JOIN task_facts tf ON tf.task_id = ff.task_id
LEFT JOIN counterparties cp ON cp.id = ff.counterparty_id
LEFT JOIN legal_entities payer ON payer.id = ff.payer_legal_entity_id
WHERE ff.task_id = ANY(:task_pks)
ORDER BY ff.task_id, ff.id
"""


def _first(rows: list[Any], attr: str) -> Any:
    for r in rows:
        value = r._mapping.get(attr)
        if value is not None:
            return value
    return None


def _decimal(value: Any) -> decimal.Decimal | None:
    if value is None:
        return None
    if isinstance(value, decimal.Decimal):
        return value
    return decimal.Decimal(str(value))


# Ставки НДС, действующие в РФ. Выводим ставку ТОЛЬКО если расчёт попадает
# в одну из них — иначе это не ставка, а совпадение цифр.
_KNOWN_VAT_RATES = (decimal.Decimal(0), decimal.Decimal(5), decimal.Decimal(7),
                    decimal.Decimal(10), decimal.Decimal(20))
_VAT_RATE_TOLERANCE = decimal.Decimal("0.15")


def derive_vat_rate(
    amount_total: decimal.Decimal | None, vat_amount: decimal.Decimal | None
) -> str | None:
    """Ставка НДС из суммы и суммы НДС.

    В financial_facts колонки ставки НЕТ — есть только vat_raw/vat_numeric, и
    оба содержат СУММУ налога (проверено: vat_raw='36363.64'). Класть сумму
    в поле ставки было бы враньём в схеме, поэтому ставка вычисляется.

    Считаем, что сумма — с НДС внутри (для 7000000001: 400000 включает
    36363.64, что равно ровно 10%). Возвращаем строку вида «10%» только при
    попадании в реальную ставку; иначе None — лучше пусто, чем выдуманное
    число.
    """
    if amount_total is None or vat_amount is None or vat_amount == 0:
        return None
    net = amount_total - vat_amount
    if net <= 0:
        return None
    rate = (vat_amount / net) * decimal.Decimal(100)
    for known in _KNOWN_VAT_RATES:
        if known and abs(rate - known) <= _VAT_RATE_TOLERANCE:
            return f"{int(known)}%"
    return None



# --- GATE E.4, раздел 12: текущий согласующий ------------------------------
#
# До сих пор current_approver проставлялся как None — заглушка, которую я
# оставил при первой сборке payment_facts и не заполнил. В реестре за
# 21.08.2026 он был пуст у ВСЕХ 18 строк, и причина была не «задача
# закрыта», а «никогда не извлекалось»: все эти задачи открыты или
# просрочены.
#
# Согласования лежат в зашифрованном сыром payload задачи (ключ
# "approvals": список уровней, каждый уровень — список участников с
# person/approval_choice). Текущий уровень задаёт current_step.

APPROVER_TASK_TERMINAL = "TASK_TERMINAL"
APPROVER_NO_RAW_PAYLOAD = "NO_RAW_PAYLOAD"
APPROVER_NO_APPROVALS = "NO_APPROVALS_IN_PAYLOAD"
APPROVER_STEP_OUT_OF_RANGE = "STEP_OUT_OF_RANGE"
APPROVER_STEP_EMPTY = "STEP_HAS_NO_PARTICIPANTS"
APPROVER_OK = "WORKFLOW_APPROVALS"


def _person_name(person: dict | None) -> str | None:
    if not isinstance(person, dict):
        return None
    parts = [p for p in (person.get("first_name"), person.get("last_name")) if p]
    if parts:
        return " ".join(parts).strip() or None
    email = person.get("email")
    return email.strip() if isinstance(email, str) and email.strip() else None


def resolve_current_approver(
    payload: dict | None, current_step: int | None, *, is_terminal: bool
) -> tuple[str | None, str | None, str, float]:
    """Возвращает (approver, step_name, reason_code, confidence).

    Пустое значение всегда сопровождается ПРИЧИНОЙ: «согласующего нет,
    потому что задача завершена» и «согласующего нет, потому что мы его не
    извлекали» — разные утверждения, и владелец обязан их различать.
    """
    if is_terminal:
        return None, None, APPROVER_TASK_TERMINAL, 1.0
    if not isinstance(payload, dict):
        return None, None, APPROVER_NO_RAW_PAYLOAD, 0.0
    approvals = payload.get("approvals")
    if not isinstance(approvals, list) or not approvals:
        return None, None, APPROVER_NO_APPROVALS, 0.0
    if not current_step or current_step < 1 or current_step > len(approvals):
        return None, None, APPROVER_STEP_OUT_OF_RANGE, 0.0
    level = approvals[current_step - 1]
    if not isinstance(level, list) or not level:
        return None, None, APPROVER_STEP_EMPTY, 1.0
    names = []
    for entry in level:
        name = _person_name((entry or {}).get("person"))
        if name:
            names.append(name)
    if not names:
        return None, None, APPROVER_STEP_EMPTY, 1.0
    # Название шага. В payload Pyrus его нет — есть только номер, поэтому
    # «Шаг N» было бы не названием, а перефразированным номером. Если
    # настоящее имя этапа недоступно, честнее вернуть null с причиной, чем
    # выдать порядковый номер за название.
    step_name = None
    level_meta = payload.get("approval_steps") or payload.get("steps")
    if isinstance(level_meta, list) and 0 < current_step <= len(level_meta):
        meta = level_meta[current_step - 1]
        if isinstance(meta, dict):
            candidate = meta.get("name") or meta.get("title")
            if isinstance(candidate, str) and candidate.strip():
                step_name = candidate.strip()

    # Несколько согласующих на шаге — перечисляем всех, а не выбираем
    # одного: выбор был бы догадкой о том, кто «главный».
    return ", ".join(names), step_name, APPROVER_OK, 0.95


def build_payment_fact_for_task(
    db: Session, task_pk: int, rows: list[Any], *, now: datetime.datetime
) -> tuple[PaymentFact, list[PaymentFactComponent]]:
    """Собирает один payment_fact и его компоненты из фактов одной задачи."""
    form_id = _first(rows, "form_id")

    raw_payload = None
    blob = _first(rows, "encrypted_raw_payload")
    if blob is not None:
        try:
            from app.core.config import get_settings
            from app.services import crypto

            raw_payload = crypto.decrypt_payload(blob, get_settings())
        except Exception:  # noqa: BLE001 — одна нечитаемая задача не должна ронять батч
            raw_payload = None

    components: list[money_roles.Component] = []
    for r in rows:
        m = r._mapping
        assignment = money_roles.classify_field(
            form_id=form_id,
            field_id=m.get("source_reference"),
            field_name=m.get("field_name"),
        )
        components.append(
            money_roles.Component(
                source_reference=m.get("source_reference"),
                field_name=m.get("field_name"),
                raw_value=m.get("amount_raw"),
                amount=_decimal(m.get("amount_numeric")),
                currency=m.get("currency"),
                role=assignment.role,
                confidence=assignment.confidence,
                method=assignment.method,
                fact_id=m.get("fact_id"),
            )
        )

    resolution = money_roles.resolve_amount(form_id=form_id, components=components)

    # Уверенность платежа — минимальная среди компонентов, вошедших в
    # сумму: платёж не надёжнее самого слабого своего слагаемого.
    included = [c for c in resolution.components if c.included_in_total]
    confidence = min((c.confidence for c in included), default=0.0)

    # GATE E.4, раздел 14: пустой контрагент объясняется, а не выдумывается.
    counterparty_name = _first(rows, "counterparty_name")
    counterparty_reason = None
    if counterparty_name is None:
        has_inn_mapping = any(r._mapping.get("counterparty_inn") for r in rows)
        counterparty_reason = (
            "INN_WITHOUT_NAME_FIELD" if has_inn_mapping else "FORM_HAS_NO_COUNTERPARTY_FIELD"
        )

    # Сырое имя плательщика теряться не должно: canonical_name снимает ОПФ
    # («ООО "Ольга"» -> «ольга»), и без raw невозможно понять, компания это
    # или человек.
    payer_raw = _first(rows, "payer_legal_entity_raw")

    vat_amount = _decimal(_first(rows, "vat_numeric"))
    vat_rate = derive_vat_rate(resolution.amount_total, vat_amount)

    # НДС не может превышать сумму платежа. Аномальные соотношения сохраняем
    # как данные Pyrus, а не исправляем молча расчётным слоем.
    reconciliation_status = _first(rows, "reconciliation_status")

    # Согласующий: из реального состояния маршрута, а не из финансового
    # маппинга полей — там его нет и быть не может.
    business_status = _first(rows, "business_status")
    is_terminal = bool(_first(rows, "is_archived")) or business_status in ("closed", "cancelled", "rejected")
    approver, approver_step_name, approver_reason, approver_conf = resolve_current_approver(
        raw_payload, _first(rows, "current_step"), is_terminal=is_terminal
    )
    if (
        vat_amount is not None
        and resolution.amount_total is not None
        and vat_amount > resolution.amount_total
    ):
        reconciliation_status = "vat_exceeds_total"

    fact = PaymentFact(
        task_id=task_pk,
        payment_sequence=DEFAULT_PAYMENT_SEQUENCE,
        source_id=_first(rows, "source_id"),
        form_id=form_id,
        amount_total=resolution.amount_total,
        currency=resolution.currency,
        vat_rate=vat_rate,
        vat_amount=vat_amount,
        paid_amount=_decimal(_first(rows, "paid_amount")),
        outstanding_amount=_decimal(_first(rows, "outstanding_amount")),
        advance_amount=next(
            (c.amount for c in components if c.role == money_roles.ADVANCE_AMOUNT), None
        ),
        refund_amount=next(
            (c.amount for c in components if c.role == money_roles.REFUND_AMOUNT), None
        ),
        payment_date=_first(rows, "payment_date"),
        planned_payment_date=_first(rows, "planned_payment_date"),
        due_date=_first(rows, "payment_due_date"),
        payment_order_number=_first(rows, "payment_order_number"),
        # Отдельной даты платёжного поручения в Pyrus-полях нет; дата ПП и
        # дата платежа в этих формах — одно и то же поле «Дата платежа».
        # Дублируем осознанно, а не выдумываем вторую дату.
        payment_order_date=_first(rows, "payment_date"),
        counterparty_id=_first(rows, "counterparty_id"),
        counterparty_name=_first(rows, "counterparty_name"),
        counterparty_inn=_first(rows, "counterparty_inn"),
        counterparty_kpp=_first(rows, "counterparty_kpp"),
        payer_legal_entity_id=_first(rows, "payer_legal_entity_id"),
        payer_legal_entity_name=_first(rows, "payer_legal_entity_name"),
        expense_category=_first(rows, "budget_item"),
        cost_center=_first(rows, "cost_center"),
        site_object=_first(rows, "site_object"),
        payment_purpose=_first(rows, "payment_purpose"),
        contract_number=_first(rows, "contract_reference"),
        payment_status=_classify_payment_status(rows),
        current_step=_first(rows, "current_step"),
        current_approver=approver,
        amount_resolution_status=resolution.status,
        amount_resolution_rule=resolution.rule,
        reason_code=resolution.reason_code,
        mapping_version=money_roles.MAPPING_VERSION,
        validation_status=_first(rows, "validation_status") or "valid",
        reconciliation_status=reconciliation_status,
        confidence=decimal.Decimal(str(round(confidence, 3))),
        provenance={
            "built_from": "financial_facts",
            "financial_fact_ids": [c.fact_id for c in components if c.fact_id],
            "mapping_version": money_roles.MAPPING_VERSION,
            # Ставка НДС не хранится в financial_facts (там только сумма
            # налога), поэтому она ВЫЧИСЛЕНА, а не прочитана. Помечаем, чтобы
            # её нельзя было принять за значение из Pyrus.
            "vat_rate_derived": vat_rate is not None,
            # Причины пустых значений: пусто с объяснением информативнее,
            # чем просто пусто.
            "current_approver_reason": approver_reason,
            "current_approver_confidence": approver_conf,
            "current_step_name": approver_step_name,
            "current_step_name_source": (
                "WORKFLOW_TEMPLATE" if approver_step_name else "STEP_NAME_NOT_AVAILABLE"
            ),
            "counterparty_reason": counterparty_reason,
            "payer_legal_entity_raw": payer_raw,
        },
        computed_at=now,
    )

    db.add(fact)
    db.flush()

    component_rows = [
        PaymentFactComponent(
            payment_fact_id=fact.id,
            task_id=task_pk,
            financial_fact_id=c.fact_id,
            source_reference=c.source_reference,
            pyrus_field_id=c.source_reference,
            field_name=c.field_name,
            raw_value=c.raw_value,
            normalized_value=c.amount,
            currency=c.currency,
            semantic_role=c.role,
            included_in_total=c.included_in_total,
            exclusion_reason=c.exclusion_reason,
            mapping_method=c.method,
            confidence=decimal.Decimal(str(round(c.confidence, 3))),
            provenance={"financial_fact_id": c.fact_id},
        )
        for c in resolution.components
    ]
    db.add_all(component_rows)
    return fact, component_rows


def _classify_payment_status(rows: list[Any]) -> str:
    """Правило 14 на уровне задачи, а не поля.

    Использует те же признаки, что payment_status.PAYMENT_STATUS_SQL, но
    здесь их надо применить к агрегату задачи. Определение одно и то же —
    иначе витрины снова разойдутся.
    """
    business_status = _first(rows, "business_status")
    if business_status in ("cancelled", "rejected"):
        return payment_status.EXCLUDED

    has_pp = _first(rows, "payment_order_number") is not None
    has_date = _first(rows, "payment_date") is not None
    if has_pp or has_date:
        if _first(rows, "currency") is None:
            return payment_status.CONFIRMED_WITH_WARNINGS
        return payment_status.CONFIRMED

    has_amount = any(r._mapping.get("amount_numeric") is not None for r in rows)
    if has_amount and _first(rows, "payment_due_date") is not None:
        return payment_status.PROBABLE
    return payment_status.UNKNOWN


def rebuild_payment_facts(
    db: Session,
    *,
    task_pks: list[int] | None = None,
    batch_size: int = 500,
    limit: int | None = None,
) -> BackfillStats:
    """Идемпотентная пересборка payment_facts.

    Если task_pks не задан — обрабатываются все задачи, у которых есть
    financial_facts. Существующие payment_facts этих задач удаляются и
    создаются заново: так повторный прогон не плодит дубликаты и всегда
    отражает текущую версию маппинга.
    """
    stats = BackfillStats()
    now = datetime.datetime.now(datetime.UTC)

    if task_pks is None:
        rows = db.execute(
            text(
                "SELECT DISTINCT task_id FROM financial_facts ORDER BY task_id"
                + (" LIMIT :limit" if limit else "")
            ),
            {"limit": limit} if limit else {},
        ).all()
        task_pks = [r[0] for r in rows]

    for start in range(0, len(task_pks), batch_size):
        batch = task_pks[start : start + batch_size]

        # Идемпотентность: компоненты уходят каскадом за payment_facts.
        db.execute(delete(PaymentFact).where(PaymentFact.task_id.in_(batch)))
        db.flush()

        rows = db.execute(text(_TASK_ROWS_SQL), {"task_pks": batch}).all()
        by_task: dict[int, list[Any]] = {}
        for r in rows:
            by_task.setdefault(r._mapping["task_pk"], []).append(r)

        for task_pk, task_rows in by_task.items():
            fact, components = build_payment_fact_for_task(db, task_pk, task_rows, now=now)
            stats.tasks_seen += 1
            stats.payment_facts_written += 1
            stats.components_written += len(components)
            if fact.amount_resolution_status == money_roles.RESOLVED:
                stats.resolved += 1
            elif fact.amount_resolution_status == money_roles.AMBIGUOUS:
                stats.ambiguous += 1
            else:
                stats.no_payment_amount += 1

        db.commit()
        logger.info(
            "payment_facts_batch_done",
            batch_start=start,
            batch_size=len(batch),
            tasks_seen=stats.tasks_seen,
        )

    return stats
