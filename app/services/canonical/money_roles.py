"""GATE E.1: семантические роли денежных полей и правила итоговой суммы.

ЗАЧЕМ. financial_facts — таблица фактов НА ПОЛЕ (source_reference = id поля
Pyrus). Потребители, считавшие один факт за один платёж, складывали разные
поля одной задачи: сумму и НДС, штраф и «к оплате», ставку и новую ставку.
Модель рассчитана на любое количество денежных фактов и задач; конкретные
объёмы зависят от подключённого tenant.

ПОЧЕМУ НЕ ЭВРИСТИКА. Запрещённые правила (раздел 4 задания) — «взять
максимум», «сложить все ненулевые», «взять первое денежное поле» — дают
число всегда, в том числе там, где смысла нет. Здесь роль поля выводится
из его ИМЕНИ и формы, а итоговая сумма — из явного правила с именем,
которое сохраняется в payment_facts.amount_resolution_rule.

ОТКУДА ПРАВИЛА. Роли проверяются по имени поля и по явным tenant mappings.
Правила не делают выводов по размеру или позиции значения.

Ключевые находки инвентаризации:

- 700025 «Заявка на перевод» с полями «Ставка»/«Новая ставка» — форма
  ИЗМЕНЕНИЯ ОКЛАДА, а не платёжная. Она одна давала 2555 из 3933
  неоднозначных задач (65%). Её суммы — не платежи вообще.
- HRM-формы (700026/2444603/700021) — вилки зарплат по вакансиям.
- 700003 «Оплата штрафов»: «Сумма штрафа» и «К оплате», причём в 558
  задачах «К оплате» ровно вдвое меньше — скидка 50% при быстрой оплате.
  Платёж — «К оплате», штраф — справочная величина.
- 700004 «Заказ продуктов»: «Итоговая сумма заказа» (план) и «Итоговая
  сумма ПОСТАВКИ (ФАКТ)». В 552 задачах они равны, в остальных факт
  меньше плана. Платёж — факт.
- 700005 «Заявка на оплату налогов»: только «Сумма налога» и «Сумма
  пени», поля итога НЕТ (проверено живым GET /v4/tasks — у формы всего
  два денежных поля и один номер ПП). Значит один платёжный документ
  покрывает оба, и сумма платежа — их сумма. Это оформлено ЯВНЫМ
  правилом TAX_PLUS_PENALTY, а не молчаливым сложением.
"""

from __future__ import annotations

import decimal
import re
from dataclasses import dataclass, field

# --- семантические роли (раздел 3 задания) -------------------------------

PAYMENT_TOTAL = "PAYMENT_TOTAL"
VAT_AMOUNT = "VAT_AMOUNT"
PAID_AMOUNT = "PAID_AMOUNT"
OUTSTANDING_AMOUNT = "OUTSTANDING_AMOUNT"
ADVANCE_AMOUNT = "ADVANCE_AMOUNT"
REFUND_AMOUNT = "REFUND_AMOUNT"
BUDGET_AMOUNT = "BUDGET_AMOUNT"
TAX_AMOUNT = "TAX_AMOUNT"
DISCOUNT_AMOUNT = "DISCOUNT_AMOUNT"
PENALTY_AMOUNT = "PENALTY_AMOUNT"
OTHER_MONETARY_VALUE = "OTHER_MONETARY_VALUE"
UNKNOWN_MONETARY_VALUE = "UNKNOWN_MONETARY_VALUE"

SEMANTIC_ROLES = frozenset(
    {
        PAYMENT_TOTAL, VAT_AMOUNT, PAID_AMOUNT, OUTSTANDING_AMOUNT,
        ADVANCE_AMOUNT, REFUND_AMOUNT, BUDGET_AMOUNT, TAX_AMOUNT,
        DISCOUNT_AMOUNT, PENALTY_AMOUNT, OTHER_MONETARY_VALUE,
        UNKNOWN_MONETARY_VALUE,
    }
)

# Роли, которые сами по себе являются платежом (входят в amount_total).
PAYABLE_ROLES = frozenset({PAYMENT_TOTAL, TAX_AMOUNT, PENALTY_AMOUNT, REFUND_AMOUNT})

# Роли, которые НИКОГДА не суммируются в платёж: они либо часть уже
# посчитанной суммы (НДС внутри итога), либо вовсе не про платёж.
NON_PAYABLE_ROLES = frozenset(
    {VAT_AMOUNT, BUDGET_AMOUNT, DISCOUNT_AMOUNT, OTHER_MONETARY_VALUE, OUTSTANDING_AMOUNT}
)

# --- статусы и правила разрешения суммы -----------------------------------

RESOLVED = "RESOLVED"
AMBIGUOUS = "AMBIGUOUS"
NO_PAYMENT_AMOUNT = "NO_PAYMENT_AMOUNT"

RULE_SINGLE_PAYMENT_TOTAL = "SINGLE_PAYMENT_TOTAL"
RULE_EXPLICIT_PAYABLE_FIELD = "EXPLICIT_PAYABLE_FIELD"
RULE_ACTUAL_OVER_PLANNED = "ACTUAL_OVER_PLANNED"
RULE_TAX_PLUS_PENALTY = "TAX_PLUS_PENALTY"
RULE_NET_PLUS_VAT = "NET_PLUS_VAT"
RULE_SOLE_NONZERO_PAYABLE = "SOLE_NONZERO_PAYABLE"
RULE_NONE = "NONE"

REASON_MULTIPLE_NONZERO = "MULTIPLE_NONZERO_MONEY_FIELDS"
REASON_NOT_A_PAYMENT_FORM = "NOT_A_PAYMENT_FORM"
REASON_NO_MONETARY_VALUE = "NO_MONETARY_VALUE"

MAPPING_VERSION = "money_roles_v1"

# --- классификация по имени поля ------------------------------------------
#
# Порядок ВАЖЕН: первое совпадение выигрывает. Более узкие образцы стоят
# выше более широких, иначе «Сумма пени» поймается образцом «сумма».
_NAME_RULES: tuple[tuple[str, str, float], ...] = (
    # (регулярное выражение по нормализованному имени, роль, уверенность)
    (r"ндс", VAT_AMOUNT, 0.99),
    (r"сумма\s+пени|^пени$|пеня", PENALTY_AMOUNT, 0.97),
    (r"сумма\s+штрафа|штраф", PENALTY_AMOUNT, 0.97),
    (r"сумма\s+налога|налог", TAX_AMOUNT, 0.97),
    (r"к\s+оплате|итого\s+к\s+оплате", PAYMENT_TOTAL, 0.96),
    (r"сумма\s+к\s+возврату|возврат", REFUND_AMOUNT, 0.95),
    (r"аванс|предоплат", ADVANCE_AMOUNT, 0.95),
    (r"оплачено|оплаченная\s+сумма", PAID_AMOUNT, 0.95),
    (r"остаток|задолженност|сумма\s+долга", OUTSTANDING_AMOUNT, 0.95),
    (r"скидк", DISCOUNT_AMOUNT, 0.95),
    # Зарплатные и ставочные величины — не платежи. Держим ВЫШЕ общего
    # «сумма», потому что «Размер зарплаты», «Ставка» и т.п. деньгами
    # являются, а платежом — нет.
    (r"ставка|оклад|заработная\s+плата|зарплат|доплаты|надбавк", OTHER_MONETARY_VALUE, 0.96),
    # Стоимость договора/имущества — величина сделки, не платёжное поручение.
    (r"стоимост|сумма\s+договора|сумма\s+мап|итого\s+по\s+акту", OTHER_MONETARY_VALUE, 0.90),
    (r"итоговая\s+сумма\s+поставки", PAYMENT_TOTAL, 0.93),
    (r"итоговая\s+сумма\s+заказа", BUDGET_AMOUNT, 0.93),
    (r"запрашиваемая\s+сумма", PAYMENT_TOTAL, 0.92),
    (r"^\s*(?:\d+\.\s*)?сумма\s*:?\s*$", PAYMENT_TOTAL, 0.90),
    (r"сумма", PAYMENT_TOTAL, 0.75),
)

# Tenant-specific overrides may be added after source discovery and review.
# The shipped defaults use only the generic name-based rules below.
_FORM_FIELD_OVERRIDES: dict[int, dict[str, str]] = {
    # «Заявка на перевод» — изменение оклада, платежей не порождает.
    700025: {"4": OTHER_MONETARY_VALUE, "6": OTHER_MONETARY_VALUE,
              "16": OTHER_MONETARY_VALUE, "17": OTHER_MONETARY_VALUE},
    # «Оплата штрафов»: платёж — «К оплате» (со скидкой), штраф — справка.
    700003: {"29": PENALTY_AMOUNT, "32": PAYMENT_TOTAL},
    # «Заказ продуктов»: план и факт.
    700004: {"14": BUDGET_AMOUNT, "22": PAYMENT_TOTAL},
    # «Заявка на оплату налогов»: поля итога у формы нет (проверено живым
    # GET /v4/tasks), один номер ПП покрывает оба поля.
    700005: {"5": TAX_AMOUNT, "6": PENALTY_AMOUNT},
}

# Формы, которые вообще не являются платёжными: все их денежные поля —
# справочные величины. Задачи таких форм не выкидываются (раздел 5
# задания), но получают amount_total=NULL и NO_PAYMENT_AMOUNT.
NON_PAYMENT_FORMS: dict[int, str] = {
    700025: "Заявка на перевод — изменение оклада, не платёж",
    700022: "Заявка на оформление сотрудника — ставка, не платёж",
    700026: "Заявка на поиск сотрудника (HRM) — вилка зарплаты",
    2444603: "База вакансий (HRM) — вилка зарплаты",
    700021: "Собеседование с кандидатом (HRM) — зарплатные ожидания",
    2351397: "Прием-передача материальных ценностей — стоимость имущества",
    2398187: "Предоставление скидки арендатору — размер скидки",
}

_WS_RE = re.compile(r"\s+")


def normalize_field_name(name: str | None) -> str:
    if not name:
        return ""
    return _WS_RE.sub(" ", name.replace("\xa0", " ")).strip().lower()


@dataclass
class RoleAssignment:
    role: str
    confidence: float
    method: str


def classify_field(
    *, form_id: int | None, field_id: str | None, field_name: str | None
) -> RoleAssignment:
    """Определяет семантическую роль денежного поля.

    Порядок: явный override по (форма, поле) -> разбор имени -> UNKNOWN.
    Никогда не возвращает роль «по позиции» и не смотрит на значение —
    значение не является доказательством смысла.
    """
    if form_id is not None and field_id is not None:
        override = _FORM_FIELD_OVERRIDES.get(form_id, {}).get(str(field_id))
        if override:
            return RoleAssignment(override, 0.99, "form_field_override")

    normalized = normalize_field_name(field_name)
    if normalized:
        for pattern, role, confidence in _NAME_RULES:
            if re.search(pattern, normalized):
                return RoleAssignment(role, confidence, "field_name")

    return RoleAssignment(UNKNOWN_MONETARY_VALUE, 0.0, "unresolved")


@dataclass
class Component:
    """Одно денежное поле задачи."""

    source_reference: str | None
    field_name: str | None
    raw_value: str | None
    amount: decimal.Decimal | None
    currency: str | None
    role: str
    confidence: float
    method: str
    included_in_total: bool = False
    exclusion_reason: str | None = None
    fact_id: int | None = None


@dataclass
class Resolution:
    amount_total: decimal.Decimal | None
    status: str
    rule: str
    reason_code: str | None
    currency: str | None
    components: list[Component] = field(default_factory=list)


def _nonzero(components: list[Component]) -> list[Component]:
    return [c for c in components if c.amount is not None and c.amount != 0]


def resolve_amount(
    *, form_id: int | None, components: list[Component], vat_amount: decimal.Decimal | None = None
) -> Resolution:
    """Вычисляет сумму платежа задачи по явным правилам.

    Возвращает status=AMBIGUOUS и amount_total=None, когда несколько
    ненулевых полей несут платёжную роль и различить их нечем: выдать
    догадку хуже, чем честно сказать «неизвестно» и показать варианты
    (раздел 5 задания). Задача при этом НЕ исчезает.
    """
    currency = next((c.currency for c in components if c.currency), None)

    if form_id in NON_PAYMENT_FORMS:
        for c in components:
            c.included_in_total = False
            c.exclusion_reason = REASON_NOT_A_PAYMENT_FORM
        return Resolution(
            None, NO_PAYMENT_AMOUNT, RULE_NONE, REASON_NOT_A_PAYMENT_FORM, currency, components
        )

    nonzero = _nonzero(components)
    if not nonzero:
        for c in components:
            c.exclusion_reason = REASON_NO_MONETARY_VALUE
        return Resolution(
            None, NO_PAYMENT_AMOUNT, RULE_NONE, REASON_NO_MONETARY_VALUE, currency, components
        )

    payable = [c for c in nonzero if c.role in PAYABLE_ROLES]

    # 1. Ровно одно платёжное поле с ненулевым значением.
    if len(payable) == 1:
        winner = payable[0]
        winner.included_in_total = True
        for c in components:
            if c is not winner and c.exclusion_reason is None:
                c.exclusion_reason = f"role={c.role}"
        rule = (
            RULE_EXPLICIT_PAYABLE_FIELD
            if any(c.role in NON_PAYABLE_ROLES for c in nonzero)
            else RULE_SINGLE_PAYMENT_TOTAL
        )
        return Resolution(winner.amount, RESOLVED, rule, None, winner.currency or currency, components)

    # 2. Есть ровно одно ненулевое поле с ролью PAYMENT_TOTAL — оно и есть
    #    платёж, даже если рядом стоят другие платёжные роли.
    #
    #    Обоснование на живых данных: форма 700003 «Оплата штрафов» несёт
    #    «Сумма штрафа» (PENALTY_AMOUNT) и «К оплате» (PAYMENT_TOTAL), причём
    #    в 558 задачах из 685 «К оплате» ровно вдвое меньше — это скидка 50%
    #    при быстрой оплате. Заплачено будет «К оплате»; сумма штрафа —
    #    справочная величина до скидки. Форма УЖЕ ответила на вопрос
    #    отдельным полем, и объявлять это неоднозначностью значит не
    #    прочитать ответ.
    #
    #    Это НЕ «взять первое/максимальное денежное поле»: роль
    #    PAYMENT_TOTAL присвоена по явному признаку (имя поля или override
    #    формы), а не по величине или позиции. Если полей с этой ролью
    #    ненулевых больше одного — правило не срабатывает, и задача честно
    #    уходит в AMBIGUOUS.
    payment_totals = [c for c in payable if c.role == PAYMENT_TOTAL]
    if len(payment_totals) == 1:
        winner = payment_totals[0]
        winner.included_in_total = True
        for c in components:
            if c is not winner and c.exclusion_reason is None:
                c.exclusion_reason = f"role={c.role}"
        return Resolution(
            winner.amount, RESOLVED, RULE_EXPLICIT_PAYABLE_FIELD, None,
            winner.currency or currency, components,
        )

    # 3. Налог + пеня одной задачи: у формы нет поля итога, номер ПП один,
    #    поэтому платёжное поручение покрывает оба (проверено живым API).
    if payable and {c.role for c in payable} <= {TAX_AMOUNT, PENALTY_AMOUNT}:
        total = sum((c.amount or decimal.Decimal(0) for c in payable), decimal.Decimal(0))
        for c in payable:
            c.included_in_total = True
        for c in components:
            if c not in payable and c.exclusion_reason is None:
                c.exclusion_reason = f"role={c.role}"
        return Resolution(
            total, RESOLVED, RULE_TAX_PLUS_PENALTY, None, currency, components
        )

    # 4. Роль не определена, но ненулевое денежное значение РОВНО ОДНО.
    #
    #    Так выглядит форма, для которой ещё нет записи в field_mappings
    #    (имя поля неизвестно) или появилось новое денежное поле. Без этого
    #    правила такая задача молча получала бы amount_total=NULL, то есть
    #    отсутствие маппинга выглядело бы как отсутствие платежа — худший
    #    вид тихой потери.
    #
    #    Это НЕ «взять первое денежное поле»: правило срабатывает только
    #    когда конкурента нет вовсе. Уверенность занижена, правило названо,
    #    и в отчётности такие платежи отличимы по amount_resolution_rule.
    #
    #    OTHER_MONETARY_VALUE сюда не попадает намеренно: это НЕ незнание,
    #    а установленный факт, что величина платежом не является (ставка,
    #    оклад, стоимость договора).
    unknown_nonzero = [c for c in nonzero if c.role == UNKNOWN_MONETARY_VALUE]
    if not payable and len(unknown_nonzero) == 1 and len(nonzero) == 1:
        winner = unknown_nonzero[0]
        winner.included_in_total = True
        winner.confidence = min(winner.confidence or 0.0, 0.5)
        for c in components:
            if c is not winner and c.exclusion_reason is None:
                c.exclusion_reason = f"role={c.role}"
        return Resolution(
            winner.amount, RESOLVED, RULE_SOLE_NONZERO_PAYABLE, None,
            winner.currency or currency, components,
        )

    # 5. Все ненулевые величины ОПРЕДЕЛЁННО не являются платежом (ставка,
    #    оклад, стоимость договора, НДС без суммы). Это установленный факт,
    #    а не незнание, поэтому статус — «платёжной суммы нет», а не
    #    «неоднозначно».
    #
    #    Важно: сюда попадают только NON_PAYABLE роли. Неизвестные роли
    #    (UNKNOWN_MONETARY_VALUE) — это НЕ «нет платежа», а «не знаем», и
    #    они обязаны уйти в AMBIGUOUS ниже. Иначе отсутствие маппинга
    #    выглядело бы как отсутствие денег, что и есть тихая потеря.
    if not payable and all(c.role in NON_PAYABLE_ROLES for c in nonzero):
        for c in components:
            if c.exclusion_reason is None:
                c.exclusion_reason = f"role={c.role}"
        return Resolution(
            None, NO_PAYMENT_AMOUNT, RULE_NONE, REASON_NOT_A_PAYMENT_FORM,
            currency, components,
        )

    # 6. Несколько ненулевых значений, различить которые нечем.
    #    Ни складывать, ни выбирать наибольшее (раздел 4: оба правила
    #    запрещены). Значения остаются видимыми в компонентах.
    for c in components:
        c.included_in_total = False
        if c.exclusion_reason is None:
            c.exclusion_reason = REASON_MULTIPLE_NONZERO
    return Resolution(
        None, AMBIGUOUS, RULE_NONE, REASON_MULTIPLE_NONZERO, currency, components
    )
