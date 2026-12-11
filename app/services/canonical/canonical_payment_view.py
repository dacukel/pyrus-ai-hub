"""GATE E.2, разделы 2/3/8: единая финансовая модель для ВСЕХ инструментов.

ЗАЧЕМ ОДИН СЛОЙ. Двойной учёт GATE E.1 возник не потому, что кто-то плохо
написал SQL, а потому что каждая витрина решала «что такое платёж» у себя.
Пока определений несколько, они снова разойдутся. Здесь одно определение
фильтров и одна выборка; витрины отличаются только сортировкой и подачей.

ОСИ ДАТ (раздел 8). Даты типизированы и НЕ смешиваются: у платежа четыре
разные даты, и «за июль» по каждой из них — разные множества. Каждый ответ
обязан вернуть `date_axis_used`, иначе повторится дефект XLSM-выгрузки,
которая называлась «на дату», а фильтровала по дате СОЗДАНИЯ задачи
(docs/XLSM_PAYMENT_EXPORT_AUDIT.md, §5).

ТИПИЗАЦИЯ. Границы приводятся к timestamptz на стороне SQL
(`CAST(:param AS timestamptz)`), а не сравниваются как varchar — иначе
Postgres молча сравнивает строки лексикографически и «2026-7-3» не находит
ничего.

ГРАНИЦЫ ДИАПАЗОНА (GATE E.4C). `date_to`, заданная ДАТОЙ, включает эти
сутки целиком: сравнение идёт с началом следующего дня строгим «<».
Заданная МОМЕНТОМ — сравнивается включительно этим моментом. Разница не
косметическая: payment_date хранится ровно в 00:00:00, поэтому
полуинтервал [date, date) по однодневному запросу давал ПУСТОЙ результат,
а `<= date` по осям с реальным временем (task_created) отбрасывал весь
последний день диапазона.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.canonical import money_roles, payment_status

# Ось даты -> колонка payment_facts. Ключи — то, что видит владелец.
DATE_AXES: dict[str, str] = {
    "payment_date": "pf.payment_date",
    "planned_payment_date": "pf.planned_payment_date",
    "payment_due_date": "pf.due_date",
    "payment_order_date": "pf.payment_order_date",
    "task_created": "pt.create_date",
}

# Пары параметров фильтра -> ось (раздел 8).
DATE_FILTER_PARAMS: dict[str, str] = {
    "payment_date_from": "payment_date",
    "payment_date_to": "payment_date",
    "planned_payment_date_from": "planned_payment_date",
    "planned_payment_date_to": "planned_payment_date",
    "due_date_from": "payment_due_date",
    "due_date_to": "payment_due_date",
    "payment_order_date_from": "payment_order_date",
    "payment_order_date_to": "payment_order_date",
    "created_from": "task_created",
    "created_to": "task_created",
}

CANONICAL_PROFILE = "canonical"
XLSM_COMPAT_PROFILE = "xlsm_compat"

METRIC_VERSION = "canonical_payment_v2"
DEFINITION_VERSION = "gate_e2_2026_08_26"


class DateFilterError(ValueError):
    """Некорректный фильтр дат — ошибка вызывающего, о ней нужно сказать."""


@dataclass
class PaymentQuery:
    """Единый набор фильтров для всех финансовых инструментов."""

    date_axis: str = "payment_date"
    date_from: str | datetime.date | datetime.datetime | None = None
    date_to: str | datetime.date | datetime.datetime | None = None
    source_ids: list[int] | None = None
    form_ids: list[int] | None = None
    counterparty_id: int | None = None
    counterparty_inn: str | None = None
    currencies: list[str] | None = None
    statuses: list[str] | None = None
    resolution_statuses: list[str] | None = None
    task_ids: list[int] | None = None
    profile: str = CANONICAL_PROFILE
    include_non_payment: bool = False
    limit: int | None = None
    extra_date_filters: dict[str, Any] = field(default_factory=dict)
    # Явный отказ: роль без доступа ни к одному источнику. Отдельный флаг,
    # а не пустой source_ids, потому что пустой список легко перепутать с
    # «фильтра нет» — и именно так запрет превращается в полный доступ.
    deny_all: bool = False
    # Что именно попросил вызывающий — отдельно от того, что применено.
    # Совпадать они обязаны всегда, но зафиксировать нужно оба: молчание
    # об оси и было причиной расхождения календаря с реестром.
    requested_date_axis: str | None = None

    def normalized_axis(self) -> str:
        if self.date_axis not in DATE_AXES:
            raise DateFilterError(
                f"date_axis должен быть одним из {sorted(DATE_AXES)}, получено {self.date_axis!r}"
            )
        return self.date_axis


@dataclass(frozen=True)
class Boundary:
    """Граница диапазона вместе с тем, была ли она задана ДАТОЙ или МОМЕНТОМ.

    Различие принципиально для верхней границы. «2026-08-21» как момент —
    это полночь, начало суток; как дата — это все сутки целиком. Пока
    различия не было, обе трактовки сходились к одному timestamp, и
    однодневный диапазон превращался в пустое множество (GATE E.4C).
    """

    value: datetime.datetime | datetime.date
    date_only: bool


def _coerce_boundary(value: Any, name: str) -> Boundary | None:
    """Границы приводим к дате/времени явно, а не отдаём строку в SQL."""
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return Boundary(value, date_only=False)
    if isinstance(value, datetime.date):
        return Boundary(value, date_only=True)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        # Порядок проверок обратный интуиции намеренно: datetime.fromisoformat
        # успешно разбирает и «2026-08-21», возвращая полночь, — то есть по
        # результату разбора отличить дату от момента уже НЕЛЬЗЯ. Поэтому
        # сначала пробуем строгую дату.
        try:
            return Boundary(datetime.date.fromisoformat(raw), date_only=True)
        except ValueError:
            pass
        try:
            return Boundary(datetime.datetime.fromisoformat(raw), date_only=False)
        except ValueError as exc:
            raise DateFilterError(
                f"{name}: ожидается ISO-дата (YYYY-MM-DD) или дата-время, получено {value!r}"
            ) from exc
    raise DateFilterError(f"{name}: неподдерживаемый тип {type(value).__name__}")


def _lower_bound_sql(column: str, param: str) -> str:
    return f"{column} >= CAST(:{param} AS timestamptz)"


def _lower_bound(boundary: Boundary) -> datetime.datetime:
    """Нижняя граница всегда МОМЕНТ: дата -> начало этих суток.

    Обе границы обязаны быть одного типа. Пока нижняя оставалась date, а
    верхняя становилась datetime, их нельзя было даже сравнить между
    собой — и любая проверка «начало раньше конца» падала на типах.
    """
    value = boundary.value
    if isinstance(value, datetime.datetime):
        return value
    return datetime.datetime.combine(value, datetime.time.min)


def _upper_bound(boundary: Boundary) -> tuple[str, Any]:
    """Верхняя граница: (оператор, значение).

    Дата без времени включает СУТКИ ЦЕЛИКОМ — сравнение идёт с началом
    следующего дня строгим «<». Так корректно и для колонок, где время
    всегда полночь (payment_date), и для колонок с реальным временем
    (task_created), где «<= дата» отбрасывало бы весь последний день.
    """
    if boundary.date_only:
        day = boundary.value
        if isinstance(day, datetime.datetime):
            day = day.date()
        return "<", datetime.datetime.combine(
            day + datetime.timedelta(days=1), datetime.time.min
        )
    return "<=", boundary.value


def apply_role_scope(
    db: Session, query: PaymentQuery, role: str | None, external_identity_id: int | None
) -> None:
    """Переносит ролевой source-scope в PaymentQuery.

    GATE E.4C, раздел 2: живёт здесь, а не в marts, потому что ЕДИНЫЙ
    query service обязан владеть и областью видимости тоже. Пока перенос
    scope был приватной функцией одной витрины, каждый новый инструмент
    переписывал его заново — и export_dataset действительно переписал.

    ВАЖНО про отказ. source_scope_sql возвращает "1=0" (запретить всё) БЕЗ
    параметров — ровно так же, как ALL_ALLOWED возвращает "1=1" без
    параметров. Поэтому определять доступ по наличию параметра нельзя: обе
    противоположности выглядят одинаково, и запрет молча превратился бы в
    «ограничений нет». Спрашиваем сам scope.

    Пересечение, а не замена: если вызывающий уже сузил source_ids, роль
    может только сузить дальше — иначе широкая роль расширяла бы явно
    заданный фильтр.
    """
    if role is None:
        return
    from app.services.auth.query_scope import ALL_ALLOWED, get_allowed_source_ids

    scope = get_allowed_source_ids(db, role, external_identity_id=external_identity_id)
    if scope == ALL_ALLOWED:
        return
    if not scope or not isinstance(scope, set):
        # Доступа нет вообще — выборка обязана стать пустой, а не полной.
        query.source_ids = []
        query.deny_all = True
        return
    allowed = {int(x) for x in scope}
    if query.source_ids:
        query.source_ids = [s for s in query.source_ids if int(s) in allowed]
    else:
        query.source_ids = sorted(allowed)
    if not query.source_ids:
        query.deny_all = True


def build_where(query: PaymentQuery) -> tuple[list[str], dict[str, Any], str]:
    """Собирает условия и параметры. Возвращает (conditions, params, axis)."""
    axis = query.normalized_axis()
    if query.requested_date_axis is None:
        query.requested_date_axis = axis
    column = DATE_AXES[axis]

    conditions = ["pf.validation_status = 'valid'"]
    params: dict[str, Any] = {}
    if query.deny_all:
        conditions.append("1=0")

    date_from = _coerce_boundary(query.date_from, "date_from")
    date_to = _coerce_boundary(query.date_to, "date_to")
    if date_from is not None:
        conditions.append(_lower_bound_sql(column, "date_from"))
        params["date_from"] = _lower_bound(date_from)
    if date_to is not None:
        op, upper = _upper_bound(date_to)
        conditions.append(f"{column} {op} CAST(:date_to AS timestamptz)")
        params["date_to"] = upper

    # Дополнительные типизированные пары по ДРУГИМ осям — раздел 8 разрешает
    # фильтровать по нескольким осям сразу, но каждая названа явно.
    for param_name, raw in (query.extra_date_filters or {}).items():
        if raw is None:
            continue
        if param_name not in DATE_FILTER_PARAMS:
            raise DateFilterError(
                f"неизвестный фильтр дат {param_name!r}; допустимы {sorted(DATE_FILTER_PARAMS)}"
            )
        other_axis = DATE_FILTER_PARAMS[param_name]
        other_column = DATE_AXES[other_axis]
        key = f"dt_{param_name}"
        boundary = _coerce_boundary(raw, param_name)
        if boundary is None:
            continue
        if param_name.endswith("_from"):
            conditions.append(_lower_bound_sql(other_column, key))
            params[key] = _lower_bound(boundary)
        else:
            op, upper = _upper_bound(boundary)
            conditions.append(f"{other_column} {op} CAST(:{key} AS timestamptz)")
            params[key] = upper

    if query.source_ids:
        conditions.append("pf.source_id = ANY(:source_ids)")
        params["source_ids"] = list(query.source_ids)
    if query.form_ids:
        conditions.append("pf.form_id = ANY(:form_ids)")
        params["form_ids"] = list(query.form_ids)
    if query.counterparty_id is not None:
        conditions.append("pf.counterparty_id = :counterparty_id")
        params["counterparty_id"] = query.counterparty_id
    if query.counterparty_inn:
        conditions.append("pf.counterparty_inn = :counterparty_inn")
        params["counterparty_inn"] = query.counterparty_inn.strip()
    if query.currencies:
        conditions.append("pf.currency = ANY(:currencies)")
        params["currencies"] = list(query.currencies)
    if query.statuses:
        conditions.append("pf.payment_status = ANY(:statuses)")
        params["statuses"] = list(query.statuses)
    if query.resolution_statuses:
        conditions.append("pf.amount_resolution_status = ANY(:resolution_statuses)")
        params["resolution_statuses"] = list(query.resolution_statuses)
    if query.task_ids:
        conditions.append("pt.pyrus_task_id = ANY(:task_ids)")
        params["task_ids"] = [int(t) for t in query.task_ids]
    if not query.include_non_payment:
        # Непплатёжные формы (оклады, стоимости договоров) не участвуют в
        # финансовых итогах, но остаются доступными по явному флагу.
        conditions.append("pf.reason_code IS DISTINCT FROM 'NOT_A_PAYMENT_FORM'")

    return conditions, params, axis


_ROW_SQL = """
SELECT
    pt.pyrus_task_id            AS task_id,
    pf.id                       AS payment_fact_id,
    pf.form_id,
    pf.source_id,
    ps.name                     AS source_name,
    pf.payment_date,
    pf.planned_payment_date,
    pf.due_date,
    pf.payment_order_date,
    pf.payment_order_number,
    pt.create_date              AS task_created,
    pf.amount_total             AS amount,
    pf.currency,
    pf.vat_amount,
    pf.vat_rate,
    pf.paid_amount,
    pf.outstanding_amount,
    pf.advance_amount,
    pf.refund_amount,
    pf.payment_purpose,
    pf.site_object,
    pf.expense_category,
    pf.cost_center,
    pf.contract_number,
    pf.counterparty_id,
    pf.counterparty_name        AS counterparty,
    pf.counterparty_inn,
    pf.counterparty_kpp,
    cp_ent.match_status           AS counterparty_match_method,
    le_payer.match_status         AS payer_match_method,
    le_payer.raw_name             AS payer_legal_entity_display_name,
    pf.payer_legal_entity_name  AS payer_legal_entity,
    pf.current_step               AS current_step_number,
    pf.current_step,
    pf.current_approver           AS current_workflow_approver,
    pf.current_approver,
    pf.provenance->>'current_step_name'          AS current_step_name,
    pf.provenance->>'current_step_name_source'   AS current_step_name_source,
    pf.provenance->>'current_approver_reason'    AS approver_source,
    -- GATE E.4C, раздел 7: признаки, по которым код причины выводится, а
    -- не угадывается. Само содержимое payload здесь не читается — только
    -- факт его наличия.
    (pt.encrypted_raw_payload IS NOT NULL)       AS has_raw_payload,
    (tf.task_id IS NOT NULL)                     AS has_task_facts,
    ('https://pyrus.com/t#id' || pt.pyrus_task_id) AS pyrus_url,
    (pf.provenance->>'current_approver_confidence')::float AS approver_confidence,
    pf.provenance->>'counterparty_reason'        AS counterparty_reason,
    pf.provenance->>'payer_legal_entity_raw'     AS payer_legal_entity_raw,
    pf.payer_legal_entity_id,
    tf.responsible_raw            AS current_responsible,
    pf.payment_status,
    pf.amount_resolution_status,
    pf.amount_resolution_rule,
    pf.reason_code,
    pf.mapping_version,
    pf.validation_status,
    pf.reconciliation_status,
    pf.confidence,
    pf.provenance,
    pt.is_archived,
    tf.requester_raw            AS initiator,
    (
        SELECT jsonb_agg(jsonb_build_object(
            'source_reference', c.source_reference,
            'field_name', c.field_name,
            'amount', c.normalized_value,
            'currency', c.currency,
            'semantic_role', c.semantic_role,
            'included_in_total', c.included_in_total,
            'exclusion_reason', c.exclusion_reason
        ) ORDER BY c.normalized_value DESC NULLS LAST, c.id)
        FROM payment_fact_components c WHERE c.payment_fact_id = pf.id
    ) AS amount_components,
    (SELECT count(*) FROM payment_fact_components c2
      WHERE c2.payment_fact_id = pf.id) AS money_field_count,
    (SELECT count(*) FROM documents d WHERE d.task_id = pf.task_id) AS document_count
FROM payment_facts pf
JOIN pyrus_tasks pt ON pt.id = pf.task_id
LEFT JOIN pyrus_sources ps ON ps.id = pf.source_id
LEFT JOIN task_facts tf ON tf.task_id = pf.task_id
LEFT JOIN counterparties cp_ent ON cp_ent.id = pf.counterparty_id
LEFT JOIN legal_entities le_payer ON le_payer.id = pf.payer_legal_entity_id
"""


def fetch_rows(
    db: Session, query: PaymentQuery, *, order_by: str | None = None
) -> tuple[list[dict[str, Any]], str]:
    """Строки канонической витрины. Одна задача — не более одной строки."""
    conditions, params, axis = build_where(query)
    column = DATE_AXES[axis]
    order = order_by or f"{column} DESC NULLS LAST, pt.pyrus_task_id DESC"
    limit_sql = ""
    if query.limit is not None:
        limit_sql = "LIMIT :limit"
        params["limit"] = query.limit

    sql = f"{_ROW_SQL} WHERE {' AND '.join(conditions)} ORDER BY {order} {limit_sql}"
    rows = db.execute(text(sql), params).mappings().all()
    return [dict(r) for r in rows], axis


def aggregate(db: Session, query: PaymentQuery) -> dict[str, Any]:
    """Агрегаты по той же выборке, что и fetch_rows.

    Считается ОДНИМ запросом по тем же условиям — именно поэтому суммы
    витрин совпадают между собой не по договорённости, а по построению
    (инвариант раздела 3).
    """
    conditions, params, axis = build_where(query)
    where = " AND ".join(conditions)

    totals = db.execute(
        text(
            f"""
            SELECT coalesce(pf.currency, 'UNKNOWN_CURRENCY') AS currency,
                   pf.payment_status,
                   count(*) AS rows,
                   sum(pf.amount_total) FILTER (
                       WHERE pf.amount_resolution_status = '{money_roles.RESOLVED}'
                   ) AS total
            FROM payment_facts pf
            JOIN pyrus_tasks pt ON pt.id = pf.task_id
            WHERE {where}
            GROUP BY 1, 2
            """
        ),
        params,
    ).mappings().all()

    counts = db.execute(
        text(
            f"""
            SELECT count(*) AS rows,
                   count(DISTINCT pt.pyrus_task_id) AS tasks,
                   count(DISTINCT pf.source_id) AS sources,
                   count(*) FILTER (WHERE pf.amount_resolution_status = 'AMBIGUOUS') AS ambiguous,
                   count(*) FILTER (WHERE pf.amount_total IS NOT NULL) AS with_amount,
                   count(*) FILTER (WHERE pf.currency IS NOT NULL) AS with_currency,
                   count(*) FILTER (WHERE pf.payment_date IS NOT NULL) AS with_payment_date,
                   count(*) FILTER (WHERE pf.due_date IS NOT NULL) AS with_due_date,
                   count(*) FILTER (WHERE pf.payment_status IS NOT NULL
                                      AND pf.payment_status <> 'unknown') AS with_status,
                   count(*) FILTER (WHERE pf.counterparty_id IS NOT NULL) AS with_counterparty,
                   count(*) FILTER (WHERE pf.payer_legal_entity_id IS NOT NULL) AS with_legal_entity,
                   count(*) FILTER (WHERE pf.provenance IS NOT NULL) AS with_provenance
            FROM payment_facts pf
            JOIN pyrus_tasks pt ON pt.id = pf.task_id
            WHERE {where}
            """
        ),
        params,
    ).mappings().one()

    # GATE E.4C, раздел 8: складываем в Decimal и отдаём строками.
    # Прежний float накапливал ошибку по каждой валюте и превращал
    # 94040022.57 в 94040022.5699997 — в отчёте это выглядит как битые
    # данные, хотя в базе лежит точное numeric-значение.
    from decimal import Decimal as _Decimal

    from app.services.canonical import money as _money

    _by_currency: dict[str, _Decimal] = {}
    _by_status_currency: dict[str, dict[str, _Decimal]] = {}
    status_counts: dict[str, int] = {}
    for r in totals:
        cur, st = r["currency"], r["payment_status"] or "unknown"
        amount = _money.to_decimal(r["total"]) or _Decimal(0)
        _by_currency[cur] = _by_currency.get(cur, _Decimal(0)) + amount
        _by_status_currency.setdefault(st, {})
        _by_status_currency[st][cur] = _by_status_currency[st].get(cur, _Decimal(0)) + amount
        status_counts[st] = status_counts.get(st, 0) + r["rows"]

    by_currency: dict[str, str] = {
        cur: _money.money_str(val) or "0.00" for cur, val in sorted(_by_currency.items())
    }
    by_status_currency: dict[str, dict[str, str]] = {
        st: {cur: _money.money_str(val) or "0.00" for cur, val in sorted(vals.items())}
        for st, vals in _by_status_currency.items()
    }

    scope_counts = db.execute(
        text(
            """
            SELECT
              (SELECT count(*) FROM payment_facts) AS total,
              (SELECT count(*) FROM payment_facts
                WHERE reason_code = 'NOT_A_PAYMENT_FORM') AS not_a_payment_form,
              (SELECT count(*) FROM payment_facts pf
                 JOIN pyrus_sources s ON s.id = pf.source_id
                WHERE s.owner_access_enabled) AS owner_scope,
              (SELECT count(*) FROM payment_facts pf
                 JOIN pyrus_sources s ON s.id = pf.source_id
                WHERE s.default_metrics_included) AS default_metrics_scope,
              (SELECT count(*) FROM payment_facts
                WHERE amount_resolution_status = 'RESOLVED') AS resolved,
              (SELECT count(*) FROM payment_facts
                WHERE amount_resolution_status = 'NO_PAYMENT_AMOUNT') AS no_amount
            """
        )
    ).mappings().one()

    total_rows = counts["rows"] or 1
    return {
        "date_axis_used": axis,
        # GATE E.4, раздел 1: контракт оси возвращается целиком, чтобы
        # владелец видел, ЧТО он попросил и ЧТО было применено — а не
        # догадывался, почему календарь показал другое число строк.
        "date_axis_contract": {
            "requested_date_axis": query.requested_date_axis or axis,
            "date_axis_used": axis,
            "date_from": str(query.date_from) if query.date_from else None,
            "date_to": str(query.date_to) if query.date_to else None,
            "timezone": "UTC",
            "inclusive_boundaries": True,
            # GATE E.4C: как именно трактуется верхняя граница. Владелец
            # должен видеть правило, а не выяснять его по расхождению.
            "boundary_rule": (
                "date_to, заданная датой, включает эти сутки целиком "
                "(сравнение с началом следующего дня); заданная моментом — "
                "включительно этим моментом"
            ),
            "available_axes": sorted(DATE_AXES),
        },
        "row_count": counts["rows"],
        "task_count": counts["tasks"],
        "source_count": counts["sources"],
        "ambiguous_count": counts["ambiguous"],
        # GATE E.4, раздел 10: одно поле payment_fact_count было
        # двусмысленным — 41 167 в таблице против 32 948 в сводке. Разница
        # не пропажа, а непплатёжные формы (оклады, вилки зарплат,
        # стоимости договоров), которые в финансовые итоги не входят.
        # Называем каждый знаменатель своим именем.
        "payment_fact_counts": {
            "total": scope_counts["total"],
            "not_a_payment_form": scope_counts["not_a_payment_form"],
            "payment_capable": scope_counts["total"] - scope_counts["not_a_payment_form"],
            "owner_scope": scope_counts["owner_scope"],
            "default_metrics_scope": scope_counts["default_metrics_scope"],
            "in_query": counts["rows"],
            "amount_resolved": scope_counts["resolved"],
            "no_payment_amount": scope_counts["no_amount"],
            # Раздел 4: одно имя не должно означать несколько разных вещей.
            # Каждый переход обязан сходиться арифметически.
            "excluded_non_payment_form": scope_counts["not_a_payment_form"],
            "excluded_by_owner_scope": max(
                scope_counts["total"] - scope_counts["owner_scope"], 0
            ),
            "excluded_by_default_metrics_scope": max(
                scope_counts["total"] - scope_counts["default_metrics_scope"], 0
            ),
            "excluded_by_query_filters": max(
                scope_counts["total"] - scope_counts["not_a_payment_form"] - counts["rows"], 0
            ),
            "source_count_in_query": counts["sources"],
            "explanation": (
                "total — все строки payment_facts. payment_capable = total минус "
                "формы, которые платежей не порождают вовсе (изменение оклада, "
                "вилки зарплат, стоимость договора). in_query — сколько попало в "
                "ЭТУ выборку после фильтров и ролевого scope. Эти числа НЕ обязаны "
                "совпадать, и расхождение между ними не означает потерю данных."
            ),
        },
        "totals_by_currency": by_currency,
        "totals_by_status_and_currency": by_status_currency,
        "counts_by_status": status_counts,
        "coverage": {
            "amount": round(100.0 * counts["with_amount"] / total_rows, 2),
            "currency": round(100.0 * counts["with_currency"] / total_rows, 2),
            "payment_date": round(100.0 * counts["with_payment_date"] / total_rows, 2),
            "due_date": round(100.0 * counts["with_due_date"] / total_rows, 2),
            "payment_status": round(100.0 * counts["with_status"] / total_rows, 2),
            "counterparty": round(100.0 * counts["with_counterparty"] / total_rows, 2),
            "legal_entity": round(100.0 * counts["with_legal_entity"] / total_rows, 2),
            "provenance": round(100.0 * counts["with_provenance"] / total_rows, 2),
        },
    }


def trust_envelope(
    db: Session, query: PaymentQuery, aggregates: dict[str, Any]
) -> dict[str, Any]:
    """GATE E.2, раздел 16: доказательство полноты рядом с самим ответом.

    Надёжность создаётся не сокрытием ограничений, а тем, что они названы:
    заблокированные источники, покрытие, свежесть и версия определения
    едут вместе с цифрой, а не в отдельной документации.
    """
    freshness = db.execute(
        text(
            """
            SELECT max(pf.computed_at) AS facts_computed_at,
                   max(pt.last_seen_at) AS tasks_last_seen_at
            FROM payment_facts pf JOIN pyrus_tasks pt ON pt.id = pf.task_id
            """
        )
    ).mappings().one()

    blocked = db.execute(
        text(
            """
            SELECT pyrus_source_id, name, governance_status
            FROM pyrus_sources
            WHERE NOT raw_sync_enabled OR governance_status LIKE 'EXCLUDED%'
            ORDER BY name LIMIT 25
            """
        )
    ).mappings().all()

    limitations = [
        "Область — ТОЛЬКО Pyrus: сверка с банком, 1С и Финтабло недоступна.",
        "«Оплачено» означает «подтверждено внутри Pyrus», а не «списано со счёта».",
        "Одна задача = один платёж; суммы по разным валютам не складываются.",
    ]
    if aggregates.get("ambiguous_count"):
        limitations.append(
            f"{aggregates['ambiguous_count']} платежей с неразрешённой суммой не "
            "входят ни в один итог — см. amount_components."
        )
    if query.profile == XLSM_COMPAT_PROFILE:
        limitations.append(
            "Профиль xlsm_compat воспроизводит устаревшую выгрузку для сверки и "
            "НЕ является финансовой правдой."
        )

    return {
        "scope": "PYRUS_ONLY",
        "profile": query.profile,
        "as_of": datetime.datetime.now(datetime.UTC),
        "metric_definition_version": DEFINITION_VERSION,
        "metric_version": METRIC_VERSION,
        "mapping_version": money_roles.MAPPING_VERSION,
        "date_axis_used": aggregates.get("date_axis_used"),
        "source_count": aggregates.get("source_count"),
        "task_count": aggregates.get("task_count"),
        "coverage": aggregates.get("coverage"),
        "freshness": {
            "facts_computed_at": freshness["facts_computed_at"],
            "tasks_last_seen_at": freshness["tasks_last_seen_at"],
        },
        "blocked_sources": [dict(b) for b in blocked],
        "external_reconciliation_available": False,
        "limitations": limitations,
        "payment_status_definitions": payment_status.STATUS_EXPLANATION,
    }
