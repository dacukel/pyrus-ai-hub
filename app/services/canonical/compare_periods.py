"""Этап G5B, раздел 15: сравнение периодов. Поддерживает частичные месяцы
(раздел 15: "число дней, абсолютное значение, среднее за день, явное
предупреждение") — НЕ падает и НЕ говорит "инструмент недоступен" на
запрос "что изменилось за последние 30 дней" (реальный пользовательский
сценарий из раздела 15)."""

import calendar
import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.auth.query_scope import (
    ALL_ALLOWED,
    ScopeResult,
    get_allowed_source_ids,
    source_scope_sql,
)


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _resolve_scope(db: Session, role: str | None, external_identity_id: int | None) -> ScopeResult:
    """Раздел 2 Этапа G6.4: role=None — обратная совместимость (внутренние
    вызовы без реального OAuth-контекста)."""
    if role is None:
        return ALL_ALLOWED
    return get_allowed_source_ids(db, role, external_identity_id=external_identity_id)


def _period_stats(
    db: Session, period_start: datetime.datetime, period_end: datetime.datetime, scope: ScopeResult
) -> dict:
    task_scope_sql, task_scope_params = source_scope_sql(scope, column="source_id")
    row = db.execute(
        text(
            f"""
            SELECT
              count(*) FILTER (WHERE create_date >= :start AND create_date < :end) AS created,
              count(*) FILTER (WHERE close_date >= :start AND close_date < :end) AS closed,
              count(*) FILTER (
                WHERE is_overdue AND create_date < :end
              ) AS overdue_snapshot,
              avg(EXTRACT(EPOCH FROM (close_date - create_date)) / 86400.0) FILTER (
                WHERE close_date >= :start AND close_date < :end AND create_date IS NOT NULL
              ) AS avg_close_days
            FROM task_facts
            WHERE {task_scope_sql}
            """
        ),
        {"start": period_start, "end": period_end, **task_scope_params},
    ).mappings().first()

    # GATE E.1, раздел 11: сравнение периодов считает ПЛАТЕЖИ, а не
    # денежные поля. По сырым financial_facts задача с суммой и НДС
    # попадала в total дважды, и «рост расходов» между периодами мог быть
    # артефактом формы, а не деньгами.
    #
    # Ось периода — дата платежа, с откатом на computed_at, когда её нет:
    # это то же поведение, что было (document_date -> computed_at), только
    # на платёжной дате, которая для платежей и есть содержательная.
    ff_scope_sql, ff_scope_params = source_scope_sql(scope, column="pf.source_id")
    financial = db.execute(
        text(
            f"""
            SELECT pf.currency,
                   sum(pf.amount_total) FILTER (
                       WHERE pf.amount_resolution_status = 'RESOLVED'
                   ) AS total,
                   count(*) FILTER (
                       WHERE pf.amount_resolution_status = 'AMBIGUOUS'
                   ) AS ambiguous_count
            FROM payment_facts pf
            WHERE (pf.payment_date >= :start AND pf.payment_date < :end
               OR (pf.payment_date IS NULL AND pf.computed_at >= :start AND pf.computed_at < :end))
              AND {ff_scope_sql}
            GROUP BY pf.currency
            """
        ),
        {"start": period_start, "end": period_end, **ff_scope_params},
    ).mappings().all()

    days = max((period_end - period_start).days, 1)
    row_dict: dict = dict(row or {})
    created = row_dict.get("created") or 0
    closed = row_dict.get("closed") or 0

    return {
        "period_start": period_start,
        "period_end": period_end,
        "days": days,
        "created": created,
        "closed": closed,
        "overdue_snapshot": row_dict.get("overdue_snapshot") or 0,
        "avg_close_days": row_dict.get("avg_close_days"),
        "created_per_day": created / days,
        "closed_per_day": closed / days,
        "amounts_by_currency": [dict(r) for r in financial],
    }


def _month_bounds(year: int, month: int) -> tuple[datetime.datetime, datetime.datetime]:
    start = datetime.datetime(year, month, 1, tzinfo=datetime.UTC)
    last_day = calendar.monthrange(year, month)[1]
    end = datetime.datetime(year, month, last_day, 23, 59, 59, tzinfo=datetime.UTC) + datetime.timedelta(seconds=1)
    return start, end


def compare_periods(
    db: Session,
    *,
    period_a_start: datetime.datetime,
    period_a_end: datetime.datetime,
    period_b_start: datetime.datetime,
    period_b_end: datetime.datetime,
    role: str | None = None,
    external_identity_id: int | None = None,
) -> dict:
    """Раздел 15: сравнить два произвольных периода (a — текущий/новый,
    b — предыдущий/база для сравнения). Раздел 2 Этапа G6.4: role/
    external_identity_id — единый allowed_source_ids-scope применяется к
    ОБОИМ периодам, включая суммы по валютам."""
    scope = _resolve_scope(db, role, external_identity_id)
    a = _period_stats(db, period_a_start, period_a_end, scope)
    b = _period_stats(db, period_b_start, period_b_end, scope)

    warnings = []
    if a["days"] != b["days"]:
        warnings.append(
            f"периоды разной длины (A={a['days']}д, B={b['days']}д) — сравнивайте created_per_day/closed_per_day, "
            "не абсолютные значения"
        )
    now = _now()
    if period_a_end > now:
        warnings.append("период A не завершён (частичный) — created/closed могут вырасти при пересчёте позже")
    if period_b_end > now:
        warnings.append("период B не завершён (частичный)")

    def _delta(key: str) -> int | None:
        av, bv = a.get(key), b.get(key)
        if av is None or bv is None:
            return None
        return av - bv

    return {
        "calculated_at": now,
        "period_a": a,
        "period_b": b,
        "delta": {
            "created": _delta("created"),
            "closed": _delta("closed"),
            "overdue_snapshot": _delta("overdue_snapshot"),
        },
        "warnings": warnings,
    }


def compare_last_n_days(
    db: Session, *, n: int, role: str | None = None, external_identity_id: int | None = None
) -> dict:
    now = _now()
    period_a_start = now - datetime.timedelta(days=n)
    period_b_start = period_a_start - datetime.timedelta(days=n)
    return compare_periods(
        db,
        period_a_start=period_a_start, period_a_end=now,
        period_b_start=period_b_start, period_b_end=period_a_start,
        role=role, external_identity_id=external_identity_id,
    )


def compare_current_vs_previous_month(
    db: Session, *, role: str | None = None, external_identity_id: int | None = None
) -> dict:
    now = _now()
    cur_start, _cur_end_full = _month_bounds(now.year, now.month)
    prev_month = 12 if now.month == 1 else now.month - 1
    prev_year = now.year - 1 if now.month == 1 else now.year
    prev_start, prev_end = _month_bounds(prev_year, prev_month)
    return compare_periods(
        db,
        period_a_start=cur_start, period_a_end=now,  # текущий месяц ЧАСТИЧНЫЙ до "сейчас"
        period_b_start=prev_start, period_b_end=prev_end,  # предыдущий месяц ПОЛНЫЙ
        role=role, external_identity_id=external_identity_id,
    )


def compare_same_part_of_two_months(
    db: Session, *, year_a: int, month_a: int, year_b: int, month_b: int,
    role: str | None = None, external_identity_id: int | None = None,
) -> dict:
    """Раздел 15: "одинаковую часть двух месяцев" — если один из месяцев ещё
    не закончился (текущий), сравнивает оба месяца ТОЛЬКО до дня в году_a
    месяца (число дней с начала месяца), чтобы не сравнивать полный
    прошлый месяц с частичным текущим."""
    now = _now()
    a_start, a_end_full = _month_bounds(year_a, month_a)
    b_start, b_end_full = _month_bounds(year_b, month_b)
    if year_a == now.year and month_a == now.month:
        a_end = now
        days_elapsed = (a_end - a_start).days
        b_end = min(b_start + datetime.timedelta(days=days_elapsed), b_end_full)
    else:
        a_end = a_end_full
        b_end = b_end_full
    return compare_periods(
        db, period_a_start=a_start, period_a_end=a_end, period_b_start=b_start, period_b_end=b_end,
        role=role, external_identity_id=external_identity_id,
    )
