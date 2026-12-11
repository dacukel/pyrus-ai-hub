"""Этап G5B, раздел 13: управленческие витрины — построены как SQL-агрегаты
поверх task_facts/financial_facts/data_quality_facts (Этап G5A), НЕ
материализованные представления (раздел 24: выбор зависит от объёма — на
34к задач обычный агрегат укладывается в целевые тайминги без отдельного
refresh-расписания, см. раздел 27/проверку производительности в финальном
отчёте). Каждая витрина возвращает provenance_status — честно отражает
покрытие canonical-фактами, а не выдаёт число без источника (раздел 26)."""

import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.canonical import canonical_payment_view as cpv
from app.services.canonical import payment_status

# Раздел G5A field_mappings audit (2026-08-24) + business_domains (Этап G1) —
# РЕАЛЬНЫЕ имена доменов, не выдуманы. Домены без прямого попадания в один
# из 11 именованных mart'ов доступны через generic get_domain_overview()
# (используется /data-marts/{name} — раздел "domain marts работают").
NAMED_MART_DOMAINS: dict[str, list[str]] = {
    "management_instructions_overview": ["Руководство и поручения"],
    "it_support_overview": ["IT и сервис"],
    "technical_and_emergency_overview": ["Аварийные задачи", "Пожарная безопасность"],
    "current_expenses_overview": ["Закупки и текущие затраты"],
    "assets_overview": ["Основные средства"],
    "finance_and_payments_overview": ["Финансы и платежи", "Согласование счетов"],
}


# --- GATE E.1/E.2: версии финансовых метрик --------------------------------
#
# Определены здесь, наверху, а не рядом с одной из функций: их читают
# несколько витрин, и при чистке мёртвого кода блок в конце файла легко
# унести вместе с ним (что и произошло однажды — NameError на деплое).

LEGACY_METRIC_VERSION = "legacy_v1_field_sum"
CANONICAL_METRIC_VERSION = "canonical_payment_v2"
HEADLINE_UNRELIABLE = "UNRELIABLE_LEGACY_FIELD_AGGREGATION"


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _money_str(value: object) -> str | None:
    """GATE E.4C, раздел 8: денежное значение строкой с копейками.

    Тонкая обёртка, а не прямой импорт в каждом месте: денежных выводов в
    этом файле полтора десятка, и раньше каждый звал float() сам — именно
    поэтому артефакт вида 94040022.5699997 появлялся то в одной витрине,
    то в другой.
    """
    from app.services.canonical.money import money_str

    return money_str(value)



# GATE E.4C, раздел 2: перенос ролевого scope переехал в canonical_payment_
# view — единый query service владеет и фильтрами, и областью видимости.
# Имя сохранено: на него ссылаются витрины ниже и тесты инвариантов.
_apply_scope_to_query = cpv.apply_role_scope


def get_domain_overview(
    db: Session,
    domain_names: list[str] | None,
    *,
    period_start: datetime.datetime | None = None,
    period_end: datetime.datetime | None = None,
    role: str | None = None,
    external_identity_id: int | None = None,
) -> dict:
    """Раздел 13: один mart. domain_names=None — по ВСЕМ доменам (для
    executive/operations). task_count/open_count/overdue_count/backlog —
    текущий снимок (не зависит от периода); created_in_period/
    closed_in_period — считаются в заданном периоде (раздел 15). Раздел 2
    Этапа G6.4: role/external_identity_id — SQL-layer source filtering
    (см. _apply_source_scope), применяется ДО агрегации (COUNT/AVG),
    поэтому запрещённые источники не влияют даже на суммарные счётчики."""
    now = _now()
    period_start = period_start or (now - datetime.timedelta(days=30))
    period_end = period_end or now

    conditions = ["1=1"]
    params: dict[str, object] = {"period_start": period_start, "period_end": period_end}
    if domain_names:
        conditions.append("bd.name = ANY(:domain_names)")
        params["domain_names"] = domain_names
    _apply_source_scope(db, role, conditions, params, external_identity_id=external_identity_id)
    where = " AND ".join(conditions)

    sql = text(
        f"""
        SELECT
          count(*) AS task_count,
          count(*) FILTER (WHERE tf.is_open) AS open_count,
          count(*) FILTER (WHERE NOT tf.is_open) AS closed_count,
          count(*) FILTER (WHERE tf.is_overdue) AS overdue_count,
          count(*) FILTER (
            WHERE tf.create_date >= :period_start AND tf.create_date < :period_end
          ) AS created_in_period,
          count(*) FILTER (
            WHERE tf.close_date >= :period_start AND tf.close_date < :period_end
          ) AS closed_in_period,
          count(DISTINCT tf.source_id) AS source_count,
          avg(tf.data_quality_score)::float AS avg_quality_score,
          avg(tf.completeness)::float AS avg_completeness,
          count(*) FILTER (WHERE tf.freshness_status = 'very_stale') AS very_stale_count,
          count(*) FILTER (WHERE tf.freshness_status = 'fresh') AS fresh_count,
          count(*) FILTER (WHERE tf.business_domain_id IS NULL) AS unmapped_domain_count,
          count(*) FILTER (WHERE tf.legal_entity_id IS NOT NULL) AS with_legal_entity_count,
          count(*) FILTER (WHERE tf.department_id IS NOT NULL) AS with_department_count
        FROM task_facts tf
        LEFT JOIN business_domains bd ON bd.id = tf.business_domain_id
        WHERE {where}
        """
    )
    row: dict = dict(db.execute(sql, params).mappings().first() or {})

    total_facts = row.get("task_count") or 0
    provenance_row = db.execute(
        text(
            f"""
            SELECT count(DISTINCT tf.task_id) AS facts_with_provenance
            FROM task_facts tf
            LEFT JOIN business_domains bd ON bd.id = tf.business_domain_id
            JOIN provenance_links pl ON pl.task_id = tf.task_id
            WHERE {where}
            """
        ),
        params,
    ).mappings().first()
    provenance_dict: dict = dict(provenance_row or {})
    facts_with_provenance = provenance_dict.get("facts_with_provenance") or 0

    return {
        "calculated_at": now,
        "period_start": period_start,
        "period_end": period_end,
        "domains": domain_names,
        "source_count": row.get("source_count") or 0,
        "task_count": total_facts,
        "open_count": row.get("open_count") or 0,
        "closed_count": row.get("closed_count") or 0,
        "overdue_count": row.get("overdue_count") or 0,
        "created_in_period": row.get("created_in_period") or 0,
        "closed_in_period": row.get("closed_in_period") or 0,
        "backlog": row.get("open_count") or 0,
        "freshness": {
            "fresh": row.get("fresh_count") or 0,
            "very_stale": row.get("very_stale_count") or 0,
        },
        "avg_quality_score": row.get("avg_quality_score"),
        "avg_completeness": row.get("avg_completeness"),
        "with_legal_entity_count": row.get("with_legal_entity_count") or 0,
        "with_department_count": row.get("with_department_count") or 0,
        "unmapped_domain_count": row.get("unmapped_domain_count") or 0,
        "coverage": (facts_with_provenance / total_facts) if total_facts else None,
        "provenance_status": "full" if total_facts and facts_with_provenance == total_facts else (
            "partial" if facts_with_provenance else "none"
        ),
    }


def get_named_mart(
    db: Session,
    mart_name: str,
    *,
    period_start: datetime.datetime | None = None,
    period_end: datetime.datetime | None = None,
) -> dict:
    if mart_name not in NAMED_MART_DOMAINS:
        raise ValueError(f"неизвестная витрина: {mart_name}")
    return get_domain_overview(db, NAMED_MART_DOMAINS[mart_name], period_start=period_start, period_end=period_end)


def get_operations_overview(
    db: Session,
    *,
    period_start: datetime.datetime | None = None,
    period_end: datetime.datetime | None = None,
    role: str | None = None,
    external_identity_id: int | None = None,
) -> dict:
    """Раздел 13: сводка по ВСЕМ подключённым процессам (не только 6
    именованных витрин) — cross-domain операционный срез."""
    return get_domain_overview(
        db, None, period_start=period_start, period_end=period_end,
        role=role, external_identity_id=external_identity_id,
    )


def get_counterparties_overview(db: Session) -> dict:
    """Раздел 13: не привязана к business_domain — контрагенты сквозные."""
    row = db.execute(
        text(
            """
            SELECT
              count(*) AS total,
              count(*) FILTER (WHERE match_status = 'exact') AS exact_count,
              count(*) FILTER (WHERE match_status = 'probable') AS probable_count,
              count(*) FILTER (WHERE match_status = 'ambiguous') AS ambiguous_count,
              count(*) FILTER (WHERE match_status = 'conflict') AS conflict_count,
              count(*) FILTER (WHERE match_status = 'unmatched') AS unmatched_count
            FROM counterparties
            """
        )
    ).mappings().first()
    return {"calculated_at": _now(), **dict(row or {})}


def get_documents_overview(db: Session) -> dict:
    row = db.execute(
        text(
            """
            SELECT
              count(*) AS total_documents,
              count(*) FILTER (WHERE download_status = 'READY') AS ready_count,
              count(*) FILTER (WHERE extraction_status = 'DONE') AS extracted_count
            FROM documents
            """
        )
    ).mappings().first()
    return {"calculated_at": _now(), **dict(row or {})}


def get_data_quality_overview(
    db: Session, *, role: str | None = None, external_identity_id: int | None = None
) -> dict:
    """Раздел 2 Этапа G6.4: data_quality_facts не имеет собственного
    source_id — фильтруется через JOIN на task_facts.task_id, ДО
    агрегации (иначе счётчики high/medium/low включали бы запрещённые
    источники)."""
    conditions = ["1=1"]
    params: dict[str, object] = {}
    _apply_source_scope(db, role, conditions, params, external_identity_id=external_identity_id)
    where = " AND ".join(conditions)
    row = db.execute(
        text(
            f"""
            SELECT
              count(*) AS total,
              avg(dqf.score)::float AS avg_score,
              count(*) FILTER (WHERE dqf.quality_level = 'high') AS high_count,
              count(*) FILTER (WHERE dqf.quality_level = 'medium') AS medium_count,
              count(*) FILTER (WHERE dqf.quality_level = 'low') AS low_count,
              count(*) FILTER (WHERE dqf.freshness_warning) AS freshness_warning_count,
              count(*) FILTER (WHERE jsonb_array_length(dqf.conflicts) > 0) AS conflict_count
            FROM data_quality_facts dqf
            JOIN task_facts tf ON tf.task_id = dqf.task_id
            WHERE {where}
            """
        ),
        params,
    ).mappings().first()
    return {"calculated_at": _now(), **dict(row or {})}


def _apply_source_scope(
    db: Session,
    role: str | None,
    conditions: list[str],
    params: dict,
    *,
    external_identity_id: int | None = None,
    column: str = "tf.source_id",
) -> None:
    """Раздел 12 Этапа G6.2: role-aware enforcement в SQL WHERE, ДО
    загрузки строк. role=None (все существующие вызовы без реального
    OAuth-контекста, включая X-Role-based API v2) — поведение НЕ меняется,
    полностью обратная совместимость. role задан (реальный OAuth-резолвинг
    из MCP v2, app/integrations/mcp_v2/context.py) — enforcement включён.
    external_identity_id — если identity пришла из принятого приглашения,
    invite.allowed_sources ПЕРЕОПРЕДЕЛЯЕТ role-level грант (см.
    app/services/auth/query_scope.py). column — имя source_id-колонки в
    конкретном запросе (task_facts алиасится как tf, financial_facts — без
    алиаса)."""
    if role is None:
        return
    from app.services.auth.query_scope import get_allowed_source_ids, source_scope_sql

    scope = get_allowed_source_ids(db, role, external_identity_id=external_identity_id)
    sql, scope_params = source_scope_sql(scope, column=column)
    conditions.append(sql)
    params.update(scope_params)


def get_open_tasks(
    db: Session,
    *,
    domain: str | None = None,
    limit: int = 50,
    role: str | None = None,
    external_identity_id: int | None = None,
) -> dict:
    """Раздел 18/20: factual Pyrus status (task_facts.is_open), НЕ AI-статус.
    Общая реализация — переиспользуется API v2 (/open-tasks) и MCP v2
    (get_open_tasks tool), не дублируется. role — см. _apply_source_scope."""
    conditions = ["tf.is_open"]
    params: dict = {"limit": limit}
    if domain:
        conditions.append("bd.name = :domain")
        params["domain"] = domain
    _apply_source_scope(db, role, conditions, params, external_identity_id=external_identity_id)
    rows = db.execute(
        text(
            f"""
            SELECT tf.task_id, bd.name AS business_domain, tf.business_status, tf.due_date, tf.responsible_raw
            FROM task_facts tf LEFT JOIN business_domains bd ON bd.id = tf.business_domain_id
            WHERE {" AND ".join(conditions)}
            ORDER BY tf.due_date ASC NULLS LAST LIMIT :limit
            """
        ),
        params,
    ).mappings().all()
    return {"count": len(rows), "items": [dict(r) for r in rows]}


def get_overdue_tasks(
    db: Session,
    *,
    domain: str | None = None,
    limit: int = 50,
    role: str | None = None,
    external_identity_id: int | None = None,
) -> dict:
    conditions = ["tf.is_overdue"]
    params: dict = {"limit": limit}
    if domain:
        conditions.append("bd.name = :domain")
        params["domain"] = domain
    _apply_source_scope(db, role, conditions, params, external_identity_id=external_identity_id)
    rows = db.execute(
        text(
            f"""
            SELECT tf.task_id, bd.name AS business_domain, tf.due_date, tf.responsible_raw
            FROM task_facts tf LEFT JOIN business_domains bd ON bd.id = tf.business_domain_id
            WHERE {" AND ".join(conditions)}
            ORDER BY tf.due_date ASC NULLS LAST LIMIT :limit
            """
        ),
        params,
    ).mappings().all()
    return {"count": len(rows), "items": [dict(r) for r in rows]}


def get_outstanding_payments(
    db: Session, *, role: str | None = None, external_identity_id: int | None = None,
    limit: int = 100,
) -> dict:
    """GATE D.3, раздел 18 + GATE E.1, раздел 15: задолженность на уровне
    ПЛАТЕЖА, а не денежного поля.

    Раньше считалось по financial_facts, и это давало две ошибки сразу:
    задача с суммой и НДС порождала ДВЕ строки задолженности, а сам НДС
    учитывался как отдельный долг. Теперь источник — payment_facts, где
    одна задача = одна строка, а НДС лежит в отдельной колонке и в
    amount_total не прибавляется второй раз.

    Ключевое требование: НЕ считать active=open=unpaid. Кандидат — платёж
    с известной суммой, БЕЗ подтверждающего признака оплаты и не по
    отменённой задаче. Статус задачи не используется как доказательство
    оплаты ни в одну сторону (правила 10-12), а наступление срока
    разделяет просроченное и будущее, а не отбрасывает второе.

    Задачи с неопределённой суммой (AMBIGUOUS) в задолженность НЕ
    попадают: сумма долга, которую нельзя назвать, — не долг, а вопрос к
    маппингу. Их количество возвращается отдельным полем, чтобы они не
    исчезли молча.
    """
    conditions = [
        "pf.validation_status = 'valid'",
        "pf.amount_total IS NOT NULL",
        "pf.amount_resolution_status = 'RESOLVED'",
        f"pf.payment_status NOT IN ('{payment_status.CONFIRMED}', "
        f"'{payment_status.CONFIRMED_WITH_WARNINGS}', '{payment_status.EXCLUDED}')",
    ]
    params: dict[str, object] = {"limit": limit}
    _apply_source_scope(
        db, role, conditions, params, external_identity_id=external_identity_id,
        column="pf.source_id",
    )

    rows = db.execute(
        text(
            f"""
            SELECT
                pt.pyrus_task_id AS task_id,
                pf.id            AS payment_fact_id,
                pf.source_id,
                ps.name          AS source_name,
                pf.counterparty_name       AS counterparty,
                pf.counterparty_inn,
                pf.payer_legal_entity_name AS payer_legal_entity,
                pf.amount_total  AS amount,
                pf.vat_amount,
                pf.currency,
                pf.due_date,
                pf.expense_category AS budget_item,
                pf.payment_status,
                pf.current_step,
                CASE
                    WHEN pf.due_date IS NULL THEN 'unknown_status'
                    WHEN pf.due_date < now() THEN 'overdue'
                    ELSE 'upcoming'
                END AS outstanding_kind,
                CASE
                    WHEN pf.currency IS NULL THEN 'probable_outstanding'
                    ELSE 'confirmed_outstanding'
                END AS outstanding_confidence
            FROM payment_facts pf
            JOIN pyrus_tasks pt ON pt.id = pf.task_id
            LEFT JOIN pyrus_sources ps ON ps.id = pf.source_id
            WHERE {" AND ".join(conditions)}
            ORDER BY pf.due_date ASC NULLS LAST, pt.pyrus_task_id
            LIMIT :limit
            """
        ),
        params,
    ).mappings().all()

    ambiguous_excluded = db.execute(
        text(
            """
            SELECT count(*) FROM payment_facts pf
            WHERE pf.validation_status = 'valid'
              AND pf.amount_resolution_status = 'AMBIGUOUS'
            """
        )
    ).scalar_one()

    from app.core.config import get_settings

    settings = get_settings()
    items = []
    for r in rows:
        item = dict(r)
        for key in ("amount", "vat_amount"):
            # Раздел 8: деньги строкой с копейками, без двоичного хвоста.
            item[key] = _money_str(item[key]) if item.get(key) is not None else None
        item["due_date"] = item["due_date"].isoformat() if item["due_date"] else None
        item["pyrus_url"] = settings.pyrus_task_url(item["task_id"])
        items.append(item)

    # GATE E.4C, раздел 8: строки уже несут деньги десятичными строками,
    # поэтому накопление идёт через общий помощник, а не сложением float.
    from app.services.canonical.money import totals_by_currency as _totals_by_currency

    by_confidence: dict[str, int] = {}
    by_kind: dict[str, int] = {}
    for item in items:
        by_confidence[item["outstanding_confidence"]] = (
            by_confidence.get(item["outstanding_confidence"], 0) + 1
        )
        by_kind[item["outstanding_kind"]] = by_kind.get(item["outstanding_kind"], 0) + 1
    totals_by_currency = _totals_by_currency(items)

    return {
        "calculated_at": _now(),
        "scope": "PYRUS_ONLY",
        "metric_version": CANONICAL_METRIC_VERSION,
        "items": items,
        "count": len(items),
        "by_confidence": by_confidence,
        "by_kind": by_kind,
        "totals_by_currency": totals_by_currency,
        "ambiguous_amount_excluded_count": ambiguous_excluded,
        "external_reconciliation_available": False,
        "note": (
            "Одна задача — одна строка задолженности (payment_facts), НДС в "
            "amount_total не прибавляется отдельным долгом. Кандидат — платёж с "
            "суммой, у которого НЕТ признака проведения (ни номера ПП, ни даты "
            "платежа) и задача не отменена. Открытость задачи сама по себе НЕ "
            "означает неоплату (правило 10), закрытие — не означает оплату "
            "(правило 11), согласование — тоже (правило 12). outstanding_kind "
            "различает просроченное и будущее; unknown_status — срока в источнике "
            "нет. probable_outstanding — валюта неизвестна, сумму нельзя "
            "складывать с остальными. Задачи с неразрешённой суммой в долг не "
            "включены (ambiguous_amount_excluded_count). Сверка с банком/1С "
            "недоступна: это Pyrus-only картина."
        ),
    }


def get_payment_calendar(
    db: Session, *, role: str | None = None, external_identity_id: int | None = None,
    date_from: str | None = None, date_to: str | None = None,
    date_field: str = "payment_due_date", limit: int = 100,
    source_ids: list[int] | None = None,
    **date_filters: object,
) -> dict:
    """GATE E.2: платёжный календарь поверх canonical_payment_view.

    Календарь смотрит ВПЕРЁД по сроку (`payment_due_date`); регистр — назад
    по факту (`payment_date`). Разные вопросы, разные оси по умолчанию, но
    ОДНА выборка: при одинаковых фильтрах итоги обязаны совпасть с
    регистром и сводкой (инвариант раздела 3).

    ИСТОРИЯ. Здесь стояло описание, что confirmed недостижим, потому что
    payment_date заполнен у 0 из 29 882 фактов. Это давно не так: Hub
    воспроизвёл 917 из 917 номеров ПП и 918 из 918 дат платежа на сверке
    с XLSM. Правила 10-12 соблюдаются тем, что статус ЗАДАЧИ никогда не
    создаёт confirmed сам по себе.
    """
    query = cpv.PaymentQuery(
        date_axis=date_field,
        date_from=date_from,
        date_to=date_to,
        source_ids=source_ids,
        limit=limit,
        extra_date_filters={k: v for k, v in date_filters.items() if v is not None},
    )
    _apply_scope_to_query(db, query, role, external_identity_id)

    column = cpv.DATE_AXES[query.normalized_axis()]
    rows, axis = cpv.fetch_rows(
        db, query, order_by=f"{column} ASC NULLS LAST, pt.pyrus_task_id"
    )
    aggregates = cpv.aggregate(db, query)

    from app.core.config import get_settings

    settings = get_settings()
    items = []
    for item in rows:
        item["amount"] = _money_str(item["amount"]) if item["amount"] is not None else None
        item["vat_amount"] = _money_str(item["vat_amount"]) if item["vat_amount"] is not None else None
        for key in ("due_date", "payment_date", "planned_payment_date",
                    "payment_order_date", "task_created"):
            item[key] = item[key].isoformat() if item.get(key) else None
        item["amount_ambiguous"] = item["amount_resolution_status"] == "AMBIGUOUS"
        item["status_explanation"] = payment_status.STATUS_EXPLANATION.get(item["payment_status"])
        item["pyrus_url"] = settings.pyrus_task_url(item["task_id"])
        item["hub_url"] = f"{settings.app_base_url.rstrip('/')}/tasks/{item['task_id']}"
        items.append(item)

    return {
        "calculated_at": _now(),
        "scope": "PYRUS_ONLY",
        "metric_version": cpv.METRIC_VERSION,
        "date_field": axis,
        "date_axis_used": axis,
        "date_axis_contract": aggregates.get("date_axis_contract"),
        "items": items,
        "count": len(items),
        "by_payment_status": aggregates["counts_by_status"],
        "totals_by_currency": aggregates["totals_by_currency"],
        "ambiguous_count": aggregates["ambiguous_count"],
        "external_reconciliation_available": False,
        "trust": cpv.trust_envelope(db, query, aggregates),
        "coverage_note": (
            "Область — ТОЛЬКО Pyrus. Одна задача появляется не более одного раза "
            f"(payment_facts). Ось даты — «{axis}». confirmed опирается на номер "
            "платёжного поручения или дату платежа (бизнес-правило 14): номер ПП "
            "появляется лишь после того, как казначей реально сформировал платёж. "
            "Статус ЗАДАЧИ не используется как доказательство оплаты ни в одну "
            "сторону (правила 10-12). Пустой календарь НЕ следует из того, что "
            "внешняя сверка недоступна — external_reconciliation_available=false "
            "означает лишь отсутствие сверки с банком/1С."
        ),
    }


# GATE E.1: какое поле даты считать осью выборки. Явный выбор, а не
# умолчание в SQL — прямой урок из аудита XLSM-выгрузки
# (docs/XLSM_PAYMENT_EXPORT_AUDIT.md, §5): та книга называлась «на дату»,
# фильтровала реестр по ДАТЕ СОЗДАНИЯ задачи, а по дате платежа применяла
# лишь автофильтр Excel в самом конце. Пользователь видел один набор,
# выгружен был другой. Здесь ось всегда называется в ответе.
PAYMENT_DATE_FIELDS: dict[str, str] = {
    "payment_date": "ff.payment_date",
    "payment_due_date": "ff.payment_due_date",
    "planned_payment_date": "ff.planned_payment_date",
    "payment_order_date": "ff.payment_date",
    "task_created": "pt.create_date",
}

# Те же оси в терминах payment_facts — регистр и календарь читают именно
# её. Раздел 14 задания требует различать payment_date, planned_payment_date,
# due_date и payment_order_date: в payment_facts это четыре отдельные
# колонки, а не одна, названная по-разному в четырёх местах.
PAYMENT_REGISTER_DATE_COLUMNS: dict[str, str] = {
    "payment_date": "pf.payment_date",
    "payment_due_date": "pf.due_date",
    "planned_payment_date": "pf.planned_payment_date",
    "payment_order_date": "pf.payment_order_date",
    "task_created": "pt.create_date",
}

# Понятия, которые казначейство ожидало увидеть в платёжном регистре (они
# есть заголовками в XLSM-книге), но которых в Pyrus нет ни в одном
# обнаруженном источнике. Возвращаем их ЯВНО как отсутствующие, а не
# пустыми колонками: пустая колонка неотличима от «данные не пришли».
# В книге колонки «Банк» и «Подписант» не заполнялись никогда — 0 из 1096.
UNAVAILABLE_REGISTER_CONCEPTS: dict[str, str] = {
    "bank": (
        "Банк не канонизирован: ни один обнаруженный источник Pyrus не даёт "
        "поле банка. В прежней XLSM-выгрузке колонка «Банк» существовала "
        "заголовком, но не заполнялась ни разу (0 из 1096 строк)."
    ),
    "signatory": (
        "Подписант не канонизирован: то же самое — колонка «Подписант» в "
        "XLSM-выгрузке заполнена 0 раз из 1096."
    ),
}


def get_payment_register(
    db: Session,
    *,
    role: str | None = None,
    external_identity_id: int | None = None,
    date_field: str = "payment_date",
    date_from: str | None = None,
    date_to: str | None = None,
    confirmed_only: bool = False,
    source_ids: list[int] | None = None,
    counterparty_id: int | None = None,
    counterparty_inn: str | None = None,
    task_ids: list[int] | None = None,
    profile: str = cpv.CANONICAL_PROFILE,
    include_non_payment: bool = False,
    limit: int = 500,
    **date_filters: object,
) -> dict:
    """GATE E.2: платёжный регистр поверх canonical_payment_view.

    Регистр больше не строит свой SQL: и строки, и итоги приходят из
    общего слоя (app/services/canonical/canonical_payment_view.py). Это и
    есть механизм инварианта раздела 3 — сумма регистра совпадает с
    итогом сводки и календаря не по договорённости, а потому что считается
    той же выборкой.

    Ось даты выбирается явно и возвращается как `date_axis_used`. Прямой
    урок аудита XLSM-выгрузки: та книга называлась «на дату», а
    фильтровала по дате СОЗДАНИЯ задачи.
    """
    query = cpv.PaymentQuery(
        date_axis=date_field,
        date_from=date_from,
        date_to=date_to,
        source_ids=source_ids,
        counterparty_id=counterparty_id,
        counterparty_inn=counterparty_inn,
        task_ids=task_ids,
        statuses=(
            [payment_status.CONFIRMED, payment_status.CONFIRMED_WITH_WARNINGS]
            if confirmed_only else None
        ),
        profile=profile,
        include_non_payment=include_non_payment,
        limit=limit,
        extra_date_filters={k: v for k, v in date_filters.items() if v is not None},
    )
    _apply_scope_to_query(db, query, role, external_identity_id)

    rows, axis = cpv.fetch_rows(db, query)
    aggregates = cpv.aggregate(db, query)

    from app.core.config import get_settings

    settings = get_settings()
    _date_keys = (
        "payment_date", "planned_payment_date", "due_date",
        "payment_order_date", "task_created",
    )
    # GATE E.4C: обогащение — то же самое, что применяет выгрузка. Общий
    # код, а не «такая же логика рядом»: разрешение плательщика и коды
    # причин обязаны совпадать в реестре и в файле дословно.
    from app.services.canonical import money as _money
    from app.services.canonical import payment_export as _payment_export

    items = []
    for item in _payment_export.enrich_rows(db, rows):
        # Деньги — точными десятичными строками (раздел 8). Прежний
        # float() выдавал 94040022.5699997 там, где в базе лежит ровно
        # 94040022.57: артефакт двоичной дроби, а не данные.
        for key in ("amount", "vat_amount", "paid_amount", "outstanding_amount",
                    "advance_amount", "refund_amount"):
            item[key] = _money.money_str(item[key]) if item.get(key) is not None else None
        item["confidence"] = float(item["confidence"]) if item.get("confidence") is not None else None
        if item.get("payer_confidence") is not None:
            item["payer_confidence"] = f"{item['payer_confidence']:f}"
        for key in _date_keys:
            item[key] = item[key].isoformat() if item.get(key) else None
        item["amount_ambiguous"] = item["amount_resolution_status"] == "AMBIGUOUS"
        item["payment_due_date"] = item["due_date"]
        item["payer_legal_entity_canonical"] = item.get("payer_legal_entity_normalized_key")
        item["status_explanation"] = payment_status.STATUS_EXPLANATION.get(item["payment_status"])
        item["pyrus_url"] = settings.pyrus_task_url(item["task_id"])
        items.append(item)

    task_ids = [int(i["task_id"]) for i in items if i.get("task_id") is not None]
    register_query_hash = _payment_export.query_fingerprint(query)
    task_ids_hash = _payment_export.task_ids_fingerprint(task_ids)

    try:
        from app.integrations.mcp_v2 import tool_audit

        tool_audit.record_tool_metrics(
            query_hash=register_query_hash, task_ids_hash=task_ids_hash,
            row_count=len(items), date_axis_used=axis,
        )
    except ImportError:
        pass

    return {
        # Отпечатки выборки — то, чем реестр и выгрузка сверяются между
        # собой. Совпали оба -> это буквально одно и то же множество
        # платежей, а не два похожих результата.
        "query_hash": register_query_hash,
        "task_ids_hash": task_ids_hash,
        "calculated_at": _now(),
        "scope": "PYRUS_ONLY",
        "metric_version": cpv.METRIC_VERSION,
        "profile": profile,
        "date_field": axis,
        "date_axis_used": axis,
        "date_axis_contract": aggregates.get("date_axis_contract"),
        "date_from": date_from,
        "date_to": date_to,
        "items": items,
        "count": len(items),
        "truncated": len(items) >= limit,
        "by_payment_status": aggregates["counts_by_status"],
        "totals_by_currency": aggregates["totals_by_currency"],
        "amount_ambiguous_count": aggregates["ambiguous_count"],
        "totals_exclude_ambiguous": True,
        "unavailable_concepts": UNAVAILABLE_REGISTER_CONCEPTS,
        "external_reconciliation_available": False,
        "trust": cpv.trust_envelope(db, query, aggregates),
        "coverage_note": (
            "Область — ТОЛЬКО Pyrus. Одна строка — один ПЛАТЁЖ (payment_facts), не "
            f"одно денежное поле. Ось даты — «{axis}»; это НЕ дата создания задачи "
            "и не срок оплаты, сравнивайте только регистры по одной оси. confirmed "
            "опирается на номер платёжного поручения или дату платежа (правило 14); "
            "статус задачи доказательством оплаты не считается (правила 10-12). "
            "totals_by_currency считается ТОЙ ЖЕ выборкой, что и строки, поэтому "
            "совпадает со сводкой и календарём при тех же фильтрах. Если сумму "
            "определить нельзя, amount=null и строка не входит в итог."
        ),
    }


def get_financial_overview(
    db: Session, *, role: str | None = None, external_identity_id: int | None = None,
    date_axis: str = "payment_date",
    date_from: str | None = None, date_to: str | None = None,
    source_ids: list[int] | None = None,
    **date_filters: object,
) -> dict:
    """GATE E.2, разделы 1/11: ЕДИНСТВЕННЫЙ production-заголовок —
    канонический платёжный итог.

    CUTOVER. До GATE E.2 эта функция суммировала строки financial_facts —
    таблицы фактов НА ПОЛЕ — и выдавала результат как финансовый итог. У
    формы с суммой и НДС задача считалась дважды; чистый двойной счёт на
    живых данных 93 040 022,57 при итоге ~9,1 млрд. Теперь заголовок
    считается по payment_facts (одна задача = один платёж), тем же слоем,
    что регистр и календарь, поэтому суммы витрин совпадают по построению.

    Legacy-агрегация НЕ удалена, но перестала быть заголовком: она лежит в
    `legacy_diagnostic` с явными признаками deprecated/UNRELIABLE и годится
    только для сверки со старыми выгрузками. Удалять её было бы хуже —
    исчезла бы возможность объяснить, откуда взялось прежнее число.
    """
    query = cpv.PaymentQuery(
        date_axis=date_axis,
        date_from=date_from,
        date_to=date_to,
        source_ids=source_ids,
        extra_date_filters={k: v for k, v in date_filters.items() if v is not None},
    )
    _apply_scope_to_query(db, query, role, external_identity_id)
    aggregates = cpv.aggregate(db, query)

    conditions, params, _ = cpv.build_where(query)
    where = " AND ".join(conditions)
    status_rows = db.execute(
        text(
            f"""
            SELECT pf.payment_status,
                   count(*) AS n,
                   count(*) FILTER (WHERE pf.payment_date IS NOT NULL) AS paid_like,
                   count(*) FILTER (WHERE pf.planned_payment_date IS NOT NULL
                                      AND pf.payment_date IS NULL) AS scheduled,
                   count(*) FILTER (WHERE pf.payment_date IS NULL
                                      AND pf.due_date IS NOT NULL
                                      AND pf.due_date < now()) AS overdue
            FROM payment_facts pf
            JOIN pyrus_tasks pt ON pt.id = pf.task_id
            WHERE {where}
            GROUP BY 1
            """
        ),
        params,
    ).mappings().all()

    counts = {r["payment_status"] or "unknown": r["n"] for r in status_rows}
    paid_count = sum(r["paid_like"] for r in status_rows)
    scheduled_count = sum(r["scheduled"] for r in status_rows)
    overdue_count = sum(r["overdue"] for r in status_rows)
    confirming = (payment_status.CONFIRMED, payment_status.CONFIRMED_WITH_WARNINGS)
    outstanding_count = sum(n for st, n in counts.items() if st not in confirming)

    by_status = aggregates["totals_by_status_and_currency"]
    canonical_total = aggregates["totals_by_currency"]

    return {
        "calculated_at": _now(),
        "as_of": _now(),
        "scope": "PYRUS_ONLY",
        "metric_version": cpv.METRIC_VERSION,
        "definition_version": cpv.DEFINITION_VERSION,
        "date_axis_used": aggregates["date_axis_used"],
        "source_count": aggregates["source_count"],
        "task_count": aggregates["task_count"],
        # ЕДИНСТВЕННЫЙ заголовок (раздел 1).
        "canonical_payment_total": canonical_total,
        "confirmed_totals_by_currency": by_status.get(payment_status.CONFIRMED, {}),
        "confirmed_with_warnings_totals_by_currency": by_status.get(
            payment_status.CONFIRMED_WITH_WARNINGS, {}
        ),
        "probable_totals_by_currency": by_status.get(payment_status.PROBABLE, {}),
        "unknown_totals_by_currency": by_status.get(payment_status.UNKNOWN, {}),
        "excluded_totals_by_currency": by_status.get(payment_status.EXCLUDED, {}),
        "counts_by_status": counts,
        "payment_count": aggregates["row_count"],
        "paid_count": paid_count,
        "scheduled_count": scheduled_count,
        "outstanding_count": outstanding_count,
        "overdue_count": overdue_count,
        "ambiguous_count": aggregates["ambiguous_count"],
        # GATE E.4, раздел 10: знаменатели названы поимённо. Одно число
        # payment_fact_count было двусмысленным: 41 179 в таблице против
        # 32 948 в сводке — разница не пропажа, а непплатёжные формы.
        "payment_fact_counts": aggregates.get("payment_fact_counts"),
        "coverage": aggregates["coverage"],
        "overdue_definition": _overdue_definition(db),
        "legacy_diagnostic": _legacy_field_aggregation(db),
        "trust": cpv.trust_envelope(db, query, aggregates),
        # Разбивка по валюте и статусу сверки сохранена: на неё опираются
        # API v2 и внешние потребители, и убрать её значило бы сломать их
        # ради косметики. Считается по payment_facts, а не по денежным полям.
        "by_currency_and_reconciliation": _canonical_by_currency_and_reconciliation(
            db, query
        ),
        "note": (
            "canonical_payment_total — сумма ПЛАТЕЖЕЙ (одна задача = один платёж), "
            "и это единственный финансовый заголовок. Валюты не складываются между "
            "собой; currency=NULL означает, что валюта не подтверждена в источнике — "
            "не включайте такие суммы в конкретно-валютные итоги без ручной проверки. "
            "legacy_diagnostic хранит прежнюю сумму по отдельным денежным полям: она "
            "помечена deprecated и UNRELIABLE, нужна только для сверки со старыми "
            "выгрузками и НЕ является финансовым результатом."
        ),
    }




def _canonical_by_currency_and_reconciliation(db: Session, query: "cpv.PaymentQuery") -> list[dict]:
    """Разбивка по валюте и статусу сверки — теперь по ПЛАТЕЖАМ.

    Форма ответа сохранена ради обратной совместимости (API v2 и тесты
    изоляции читают именно её), но источник заменён: раньше здесь
    суммировались строки financial_facts, то есть отдельные денежные поля.
    """
    conditions, params, _ = cpv.build_where(query)
    rows = db.execute(
        text(
            f"""
            SELECT pf.currency, pf.reconciliation_status,
                   count(*) AS fact_count,
                   sum(pf.amount_total) FILTER (
                       WHERE pf.amount_resolution_status = 'RESOLVED'
                   ) AS total_amount
            FROM payment_facts pf
            JOIN pyrus_tasks pt ON pt.id = pf.task_id
            WHERE {" AND ".join(conditions)}
            GROUP BY 1, 2
            ORDER BY 1 NULLS FIRST, 2
            """
        ),
        params,
    ).mappings().all()
    return [dict(r) for r in rows]


def _overdue_definition(db: Session) -> dict:
    """GATE E.2, раздел 10: просроченная заявка — Pyrus-срез определения.

    Определение: planned_payment_date < сегодня И
    payment_date пуст И статус не оплачен/отменён/отклонён.

    Если плановая дата не покрывает весь источник, нулевой результат нельзя
    выдавать как доказательство отсутствия просрочек.

    Поэтому считаем по due_date и ЯВНО сообщаем, какое
    поле использовано и какое покрытие у альтернативы. Определение не
    подменено молча — оно названо.
    """
    row = db.execute(
        text(
            """
            SELECT
              (SELECT count(*) FROM payment_facts) AS total,
              (SELECT count(planned_payment_date) FROM payment_facts) AS with_planned,
              (SELECT count(due_date) FROM payment_facts) AS with_due,
              (SELECT count(*) FROM payment_facts
                WHERE planned_payment_date < now() AND payment_date IS NULL
                  AND payment_status NOT IN ('confirmed','confirmed_with_warnings','excluded')
                  AND amount_total IS NOT NULL) AS overdue_by_planned,
              (SELECT count(*) FROM payment_facts
                WHERE due_date < now() AND payment_date IS NULL
                  AND payment_status NOT IN ('confirmed','confirmed_with_warnings','excluded')
                  AND amount_total IS NOT NULL) AS overdue_by_due,
              (SELECT coalesce(sum(amount_total), 0) FROM payment_facts
                WHERE due_date < now() AND payment_date IS NULL
                  AND payment_status NOT IN ('confirmed','confirmed_with_warnings','excluded')
                  AND amount_total IS NOT NULL) AS overdue_amount_by_due
            """
        )
    ).mappings().one()

    total = row["total"] or 1
    planned_cov = round(100.0 * row["with_planned"] / total, 4)
    due_cov = round(100.0 * row["with_due"] / total, 2)
    return {
        "definition_source": "external reporting system transfer, Pyrus-only slice",
        "canonical_rule": (
            "planned_payment_date < today AND payment_date IS NULL AND "
            "payment_status NOT IN (paid, cancelled, rejected)"
        ),
        "date_field_used": "due_date",
        "reason_for_substitution": (
            f"planned_payment_date заполнен у {row['with_planned']} из {total} "
            f"платежей ({planned_cov}%) — по исходному определению просрочка "
            "оказалась бы нулевой из-за отсутствия поля, а не из-за отсутствия "
            "просрочки. Замена названа явно, а не сделана молча."
        ),
        "planned_payment_date_coverage_pct": planned_cov,
        "due_date_coverage_pct": due_cov,
        "overdue_count_by_canonical_rule": row["overdue_by_planned"],
        "overdue_count": row["overdue_by_due"],
        "overdue_amount": _money_str(row["overdue_amount_by_due"]),
        "limitation": (
            "Просрочка считается ВНУТРИ Pyrus: оплата подтверждается номером ПП "
            "или датой платежа, сверка с банком недоступна."
        ),
    }


def _legacy_field_aggregation(db: Session) -> dict:
    """Раздел 1: старая field-level сумма — только как diagnostic/admin.

    Оставлена намеренно: без неё нельзя объяснить, откуда взялось число,
    которое владелец видел раньше. Но помечена так, чтобы её нельзя было
    принять за итог.
    """
    row = db.execute(
        text(
            """
            WITH per_task AS (
                SELECT task_id,
                       count(*) AS facts,
                       count(*) FILTER (
                           WHERE amount_numeric IS NOT NULL AND amount_numeric <> 0
                       ) AS nonzero,
                       max(amount_numeric) FILTER (
                           WHERE amount_numeric IS NOT NULL AND amount_numeric <> 0
                       ) AS single_amount
                FROM financial_facts WHERE validation_status = 'valid'
                GROUP BY task_id
            )
            SELECT
                (SELECT coalesce(sum(amount_numeric), 0) FROM financial_facts
                  WHERE validation_status = 'valid') AS legacy_field_fact_sum,
                coalesce(sum(single_amount), 0) AS dedup_total,
                count(*) FILTER (WHERE facts > 1) AS multi_money_task_count,
                count(*) FILTER (WHERE nonzero > 1) AS raw_ambiguous_task_count
            FROM per_task
            """
        )
    ).mappings().one()

    # GATE E.4C, раздел 8: вычитание идёт в Decimal. В float разность двух
    # девятизначных сумм даёт хвост вида .5699997 — не ошибка расчёта, а
    # предел двоичной дроби, но в отчёте она неотличима от испорченных
    # данных.
    from decimal import Decimal as _Decimal

    from app.services.canonical import money as _money

    legacy_sum = _money.to_decimal(row["legacy_field_fact_sum"]) or _Decimal(0)
    dedup = _money.to_decimal(row["dedup_total"]) or _Decimal(0)
    canonical = _money.to_decimal(
        db.execute(
            text(
                "SELECT coalesce(sum(amount_total), 0) FROM payment_facts "
                "WHERE validation_status = 'valid' AND amount_resolution_status = 'RESOLVED'"
            )
        ).scalar_one()
    ) or _Decimal(0)
    # GATE E.4B, раздел 3: количество задач и денежная величина — РАЗНЫЕ
    # показатели, и раньше их можно было спутать: на запрос
    # legacy_pure_double_count возвращалось 6926, то есть ЧИСЛО ЗАДАЧ, под
    # именем, звучащим как сумма. Разводим по именам и снабжаем единицей
    # измерения, чтобы перепутать было нельзя.
    return {
        "legacy_metric_status": "UNRELIABLE",
        "legacy_metric_deprecated": True,
        "legacy_metric_version": LEGACY_METRIC_VERSION,

        "legacy_field_fact_sum": _money.money_str(legacy_sum),
        "legacy_pure_double_amount": _money.money_str(legacy_sum - dedup),
        "legacy_vs_canonical_difference": _money.money_str(legacy_sum - canonical),
        "canonical_payment_sum": _money.money_str(canonical),

        "legacy_multi_money_task_count": row["multi_money_task_count"],
        "legacy_pure_double_task_count": row["raw_ambiguous_task_count"],

        # Раздел 8: каждая метрика — со своей единицей и правилом
        # округления, а не голым числом рядом со счётчиком задач.
        "metrics": {
            "legacy_field_fact_sum": _money.money_metric(legacy_sum),
            "legacy_pure_double_amount": _money.money_metric(legacy_sum - dedup),
            "legacy_vs_canonical_difference": _money.money_metric(legacy_sum - canonical),
            "canonical_payment_sum": _money.money_metric(canonical),
            "legacy_multi_money_task_count": _money.count_metric(row["multi_money_task_count"]),
            "legacy_pure_double_task_count": _money.count_metric(row["raw_ambiguous_task_count"]),
        },
        "rounding_rule": _money.ROUNDING_RULE,

        "metric_units": {
            "legacy_field_fact_sum": "currency_amount",
            "legacy_pure_double_amount": "currency_amount",
            "legacy_vs_canonical_difference": "currency_amount",
            "canonical_payment_sum": "currency_amount",
            "legacy_multi_money_task_count": "count",
            "legacy_pure_double_task_count": "count",
        },
        "definitions": {
            "legacy_multi_money_task_count": (
                "число задач, у которых несколько денежных компонентов "
                "(в том числе нулевых)"
            ),
            "legacy_pure_double_task_count": (
                "число задач, где несколько НЕНУЛЕВЫХ компонентов создавали "
                "доказанное задвоение"
            ),
            "legacy_pure_double_amount": (
                "денежная величина завышения от задвоения — сумма, а не количество"
            ),
        },

        # Прежние имена сохранены как syntheticы: на них могли сослаться.
        "legacy_double_count_amount": _money.money_str(legacy_sum - dedup),
        "multi_money_task_count": row["multi_money_task_count"],
        "raw_ambiguous_task_count": row["raw_ambiguous_task_count"],
        "explanation": (
            "legacy_field_fact_sum складывает ОТДЕЛЬНЫЕ ДЕНЕЖНЫЕ ПОЛЯ: ставки "
            "окладов, стоимости договоров и суммы долгов стоят там рядом с "
            "платежами, а задачи с несколькими денежными полями посчитаны более "
            "одного раза. Это НЕ сумма платежей, НЕ расходы компании, НЕ оборот и "
            "НЕ финансовый итог. Использовать только для сравнения со старыми "
            "выгрузками."
        ),
    }


def get_financial_overview_v2(
    db: Session, *, role: str | None = None, external_identity_id: int | None = None,
    date_axis: str = "payment_date",
    date_from: str | None = None, date_to: str | None = None,
    source_ids: list[int] | None = None,
    **date_filters: object,
) -> dict:
    """Совместимый synthetic канонической сводки.

    До GATE E.2 «v2» существовал отдельно, потому что заголовочная функция
    ещё считала по денежным полям. После cutover считает каноническую сумму
    сама get_financial_overview, и держать вторую реализацию было бы прямым
    путём к новому расхождению витрин — именно так двойной учёт и возник.

    Имя сохранено: инструмент уже отдан наружу в MCP, и удаление сломало бы
    существующие вызовы.
    """
    return get_financial_overview(
        db, role=role, external_identity_id=external_identity_id,
        date_axis=date_axis, date_from=date_from, date_to=date_to,
        source_ids=source_ids, **date_filters,
    )


def get_metric_migration_report(db: Session) -> dict:
    """GATE E.1, раздел 10: параллельный прогон legacy и canonical метрик.

    Существует, чтобы переключение основной цифры было ДОКАЗАННЫМ, а не
    объявленным: показывает расхождение в абсолюте и процентах, и главное —
    ГДЕ оно возникает (по форме, по комбинации денежных полей, по валюте,
    по статусу платежа).

    Расхождение здесь ожидаемо большое и это НЕ ошибка: legacy складывал
    ставки окладов, стоимости договоров и суммы долгов вместе с платежами.
    Отчёт нужен, чтобы каждую крупную разницу можно было назвать по имени.
    """
    legacy_sum = db.execute(
        text(
            "SELECT coalesce(sum(amount_numeric), 0) FROM financial_facts "
            "WHERE validation_status = 'valid'"
        )
    ).scalar_one()
    canonical_sum = db.execute(
        text(
            "SELECT coalesce(sum(amount_total), 0) FROM payment_facts "
            "WHERE validation_status = 'valid' AND amount_resolution_status = 'RESOLVED'"
        )
    ).scalar_one()

    by_form = db.execute(
        text(
            """
            SELECT pf.form_id,
                   (SELECT s.name FROM pyrus_sources s
                     WHERE s.pyrus_source_id = pf.form_id::text LIMIT 1) AS form_name,
                   sum(pf.amount_total) FILTER (
                       WHERE pf.amount_resolution_status = 'RESOLVED'
                   ) AS canonical,
                   (SELECT sum(ff.amount_numeric) FROM financial_facts ff
                     JOIN pyrus_tasks t ON t.id = ff.task_id
                     WHERE t.form_id = pf.form_id AND ff.validation_status = 'valid'
                   ) AS legacy,
                   count(*) AS tasks,
                   count(*) FILTER (WHERE pf.reason_code = 'NOT_A_PAYMENT_FORM') AS not_a_payment_form
            FROM payment_facts pf
            GROUP BY pf.form_id
            ORDER BY abs(
                coalesce((SELECT sum(ff.amount_numeric) FROM financial_facts ff
                          JOIN pyrus_tasks t ON t.id = ff.task_id
                          WHERE t.form_id = pf.form_id AND ff.validation_status = 'valid'), 0)
                - coalesce(sum(pf.amount_total) FILTER (
                    WHERE pf.amount_resolution_status = 'RESOLVED'), 0)
            ) DESC
            LIMIT 25
            """
        )
    ).mappings().all()

    by_role = db.execute(
        text(
            """
            SELECT c.semantic_role,
                   count(*) AS components,
                   count(*) FILTER (WHERE c.included_in_total) AS included,
                   sum(c.normalized_value) FILTER (WHERE NOT c.included_in_total) AS excluded_amount
            FROM payment_fact_components c
            GROUP BY 1 ORDER BY 2 DESC
            """
        )
    ).mappings().all()

    by_status = db.execute(
        text(
            """
            SELECT payment_status, coalesce(currency, 'UNKNOWN_CURRENCY') AS currency,
                   count(*) AS tasks,
                   sum(amount_total) FILTER (WHERE amount_resolution_status = 'RESOLVED') AS total
            FROM payment_facts WHERE validation_status = 'valid'
            GROUP BY 1, 2 ORDER BY 3 DESC
            """
        )
    ).mappings().all()

    # Раздел 8: разность считается в Decimal; в проценты float допустим —
    # это доля, а не денежная величина.
    from decimal import Decimal as _Decimal

    from app.services.canonical import money as _money

    _legacy = _money.to_decimal(legacy_sum) or _Decimal(0)
    _canonical = _money.to_decimal(canonical_sum) or _Decimal(0)
    difference = _legacy - _canonical
    pct = float(difference / _legacy * 100) if _legacy else 0.0

    return {
        "calculated_at": _now(),
        "scope": "PYRUS_ONLY",
        "legacy_v1_field_sum": _money.money_str(_legacy),
        "canonical_v2_payment_sum": _money.money_str(_canonical),
        "absolute_difference": _money.money_str(difference),
        "percentage_difference": round(pct, 4),
        "metric_units": {
            "legacy_v1_field_sum": _money.UNIT_CURRENCY_AMOUNT,
            "canonical_v2_payment_sum": _money.UNIT_CURRENCY_AMOUNT,
            "absolute_difference": _money.UNIT_CURRENCY_AMOUNT,
            "percentage_difference": _money.UNIT_PERCENT,
        },
        "by_form": [dict(r) for r in by_form],
        "by_semantic_role": [dict(r) for r in by_role],
        "by_status_and_currency": [dict(r) for r in by_status],
        "explanation": (
            "legacy_v1_field_sum складывает ОТДЕЛЬНЫЕ ДЕНЕЖНЫЕ ПОЛЯ: в нём "
            "ставки окладов, стоимости договоров, суммы долгов и НДС стоят "
            "рядом с платежами, а задачи с несколькими денежными полями "
            "посчитаны более одного раза. canonical_v2_payment_sum — сумма "
            "разрешённых платежей, по одному на задачу. Разница ожидаемо "
            "велика; by_form показывает, какая форма её создаёт, а "
            "not_a_payment_form — сколько задач формы вообще не про платежи."
        ),
    }
