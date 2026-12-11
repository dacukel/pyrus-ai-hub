"""Этап G5B, раздел 16: объективные управленческие сигналы — ТОЛЬКО
детерминированные правила на реальных canonical-фактах, БЕЗ LLM-ранжирования
(раздел 16: "не использовать LLM-ranking как единственный источник" —
здесь LLM не используется вообще). Каждый item — reason_code + human_reason
+ ссылка на источник (раздел 16)."""

import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.auth.query_scope import (
    ALL_ALLOWED,
    ScopeResult,
    get_allowed_source_ids,
    source_scope_sql,
)
from app.services.task_status import was_reopened

_STALE_SYNC_HOURS = 24
_NO_MOVEMENT_DAYS = 30
_DUE_SOON_DAYS = 3
_LARGE_AMOUNT_PERCENTILE = 0.95


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _resolve_scope(db: Session, role: str | None, external_identity_id: int | None) -> ScopeResult:
    """Раздел 2/3 Этапа G6.4: без role (нет реального OAuth-контекста) —
    поведение не меняется (обратная совместимость с внутренними вызовами
    без auth). role задан — только явно утверждённые источники, включая
    источники stalled_synchronization/financial-сигналов (раздел 3: даже
    НАЗВАНИЯ запрещённых источников не должны утекать через attention
    signals)."""
    if role is None:
        return ALL_ALLOWED
    return get_allowed_source_ids(db, role, external_identity_id=external_identity_id)


def _overdue_items(db: Session, limit: int, scope: ScopeResult) -> list[dict]:
    scope_sql, scope_params = source_scope_sql(scope)
    rows = db.execute(
        text(
            f"""
            SELECT tf.task_id, tf.due_date, tf.responsible_raw, ps.name AS source_name
            FROM task_facts tf
            LEFT JOIN pyrus_sources ps ON ps.id = tf.source_id
            WHERE tf.is_overdue AND {scope_sql}
            ORDER BY tf.due_date ASC NULLS LAST
            LIMIT :limit
            """
        ),
        {"limit": limit, **scope_params},
    ).mappings().all()
    return [
        {
            "reason_code": "overdue",
            "human_reason": "Задача просрочена",
            "task_id": r["task_id"],
            "severity": "high",
            "due_date": r["due_date"],
            "source": r["source_name"],
            "calculated_at": _now(),
        }
        for r in rows
    ]


def _no_movement_items(db: Session, limit: int, scope: ScopeResult) -> list[dict]:
    scope_sql, scope_params = source_scope_sql(scope)
    rows = db.execute(
        text(
            f"""
            SELECT tf.task_id, tf.last_modified_date, ps.name AS source_name
            FROM task_facts tf
            LEFT JOIN pyrus_sources ps ON ps.id = tf.source_id
            WHERE tf.is_open AND tf.freshness_status = 'very_stale' AND {scope_sql}
            ORDER BY tf.last_modified_date ASC NULLS LAST
            LIMIT :limit
            """
        ),
        {"limit": limit, **scope_params},
    ).mappings().all()
    items = []
    for r in rows:
        age_days = (_now() - r["last_modified_date"]).days if r["last_modified_date"] else None
        items.append(
            {
                "reason_code": "no_movement",
                "human_reason": f"Нет изменений {age_days} дней" if age_days else "Нет изменений давно",
                "task_id": r["task_id"],
                "severity": "medium",
                "age_days": age_days,
                "source": r["source_name"],
                "calculated_at": _now(),
            }
        )
    return items


def _due_soon_items(db: Session, limit: int, scope: ScopeResult) -> list[dict]:
    now = _now()
    soon = now + datetime.timedelta(days=_DUE_SOON_DAYS)
    scope_sql, scope_params = source_scope_sql(scope)
    rows = db.execute(
        text(
            f"""
            SELECT tf.task_id, tf.due_date, ps.name AS source_name
            FROM task_facts tf
            LEFT JOIN pyrus_sources ps ON ps.id = tf.source_id
            WHERE tf.is_open AND NOT tf.is_overdue AND tf.due_date IS NOT NULL
              AND tf.due_date >= :now AND tf.due_date < :soon AND {scope_sql}
            ORDER BY tf.due_date ASC
            LIMIT :limit
            """
        ),
        {"now": now, "soon": soon, "limit": limit, **scope_params},
    ).mappings().all()
    return [
        {
            "reason_code": "due_soon",
            "human_reason": "Срок наступает в ближайшие дни",
            "task_id": r["task_id"],
            "severity": "medium",
            "due_date": r["due_date"],
            "source": r["source_name"],
            "calculated_at": _now(),
        }
        for r in rows
    ]


def _reopened_items(db: Session, limit: int, scope: ScopeResult) -> list[dict]:
    """Раздел 16: "повторное открытие" — дорогая проверка (по версиям
    задачи), поэтому сканируется только среди уже открытых задач с
    ненулевым числом версий, не по всей базе (раздел 27: query limits)."""
    scope_sql, scope_params = source_scope_sql(scope)
    candidates = db.execute(
        text(
            f"""
            SELECT tf.task_id, ps.name AS source_name
            FROM task_facts tf
            LEFT JOIN pyrus_sources ps ON ps.id = tf.source_id
            WHERE tf.is_open AND {scope_sql}
            ORDER BY tf.task_id
            LIMIT 2000
            """
        ),
        scope_params,
    ).mappings().all()
    items = []
    for r in candidates:
        if was_reopened(db, r["task_id"]):
            items.append(
                {
                    "reason_code": "reopened",
                    "human_reason": "Задача была переоткрыта после закрытия",
                    "task_id": r["task_id"],
                    "severity": "medium",
                    "source": r["source_name"],
                    "calculated_at": _now(),
                }
            )
        if len(items) >= limit:
            break
    return items


def _financial_conflict_items(db: Session, limit: int, scope: ScopeResult) -> list[dict]:
    # GATE E.1: считаем по payment_facts, а не по сырым financial_facts —
    # по сырым задача с двумя денежными полями давала ДВА одинаковых
    # сигнала об одном и том же конфликте контрагента.
    scope_sql, scope_params = source_scope_sql(scope, column="pf.source_id")
    rows = db.execute(
        text(
            f"""
            SELECT pf.task_id, pf.amount_total AS amount, pf.currency,
                   cp.raw_name AS counterparty_name
            FROM payment_facts pf
            JOIN counterparties cp ON cp.id = pf.counterparty_id
            WHERE cp.match_status = 'conflict'
              AND pf.validation_status = 'valid'
              AND {scope_sql}
            ORDER BY pf.amount_total DESC NULLS LAST, pf.task_id
            LIMIT :limit
            """
        ),
        {"limit": limit, **scope_params},
    ).mappings().all()
    return [
        {
            "reason_code": "financial_conflict",
            "human_reason": f"Контрагент '{r['counterparty_name']}' имеет неоднозначные названия под тем же ИНН+КПП",
            "task_id": r["task_id"],
            "severity": "high",
            "amount": r["amount"],
            "currency": r["currency"],
            "calculated_at": _now(),
        }
        for r in rows
    ]


def _large_amount_items(db: Session, limit: int, scope: ScopeResult) -> list[dict]:
    """Раздел 16: "крупная сумма" — детерминированный порог (95-й
    перцентиль ПО ВАЛЮТЕ среди валидных сумм), не выдуманное фиксированное
    число (раздел: не выдумывай). currency=NULL ранжируется отдельным
    бакетом с явной пометкой "валюта не подтверждена" — для сигнала
    внимания это приемлемо (в отличие от подтверждённых финансовых сумм,
    раздел 11), т.к. неверный порядок приоритета не искажает публикуемую
    цифру, только порядок ручной проверки. Раздел 2 Этапа G6.4: и перцентиль,
    и порог, и сам список считаются ТОЛЬКО по разрешённым источникам —
    запрещённые суммы не влияют даже на распределение (перцентиль).

    GATE E.1, раздел 16: источник — payment_facts.amount_total, а НЕ сырые
    financial_facts. Причина не косметическая: по сырым фактам задача с
    суммой и НДС давала ДВЕ строки внимания, а сам НДС мог сам по себе
    попасть в топ-5% и создать сигнал о «крупной сумме», которой не
    существует. Теперь одна задача может попасть в список по финансовой
    величине только один раз, и величина эта — сумма платежа.

    Задачи с неразрешённой суммой (AMBIGUOUS) в перцентиль не входят и
    сигнал не создают: величина, которую нельзя назвать, не может быть
    «крупной». Они видны через get_payment_register.
    """
    scope_sql, scope_params = source_scope_sql(scope, column="source_id")
    base_filter = (
        "amount_total IS NOT NULL AND amount_resolution_status = 'RESOLVED' "
        "AND validation_status = 'valid'"
    )
    currencies: list[str | None] = list(
        db.execute(
            text(
                f"SELECT DISTINCT currency FROM payment_facts "
                f"WHERE {base_filter} AND {scope_sql}"
            ),
            scope_params,
        ).scalars().all()
    )
    items = []
    for currency in currencies:
        threshold_row = db.execute(
            text(
                f"""
                SELECT percentile_cont(:p) WITHIN GROUP (ORDER BY amount_total) AS threshold
                FROM payment_facts
                WHERE currency IS NOT DISTINCT FROM :currency AND {base_filter} AND {scope_sql}
                """
            ),
            {"p": _LARGE_AMOUNT_PERCENTILE, "currency": currency, **scope_params},
        ).scalar()
        if threshold_row is None:
            continue
        rows = db.execute(
            text(
                f"""
                SELECT task_id, amount_total AS amount FROM payment_facts
                WHERE currency IS NOT DISTINCT FROM :currency
                  AND amount_total >= :threshold AND {base_filter} AND {scope_sql}
                ORDER BY amount_total DESC LIMIT :limit
                """
            ),
            {"currency": currency, "threshold": threshold_row, "limit": limit, **scope_params},
        ).mappings().all()
        label = currency if currency else "валюта не подтверждена"
        for r in rows:
            items.append(
                {
                    "reason_code": "large_amount",
                    "human_reason": f"Сумма платежа в топ-5% по величине ({label})",
                    "task_id": r["task_id"],
                    "severity": "medium",
                    "amount": r["amount"],
                    "currency": currency,
                    "calculated_at": _now(),
                }
            )
    return items[:limit]


def _stalled_sync_items(db: Session, scope: ScopeResult) -> list[dict]:
    """Раздел 3 Этапа G6.4: НАЗВАНИЯ и существование запрещённых источников
    не должны утекать даже через сигнал 'источник давно не синхронизировался'
    — фильтруется по allowed_source_ids до выборки, не постфактум."""
    cutoff = _now() - datetime.timedelta(hours=_STALE_SYNC_HOURS)
    scope_sql, scope_params = source_scope_sql(scope, column="ps.id")
    rows = db.execute(
        text(
            f"""
            SELECT ps.id, ps.name, sw.last_successful_cutoff
            FROM pyrus_sources ps
            JOIN sync_watermarks sw ON sw.source_id = ps.id
            WHERE ps.enabled AND (sw.last_successful_cutoff IS NULL OR sw.last_successful_cutoff < :cutoff)
              AND {scope_sql}
            """
        ),
        {"cutoff": cutoff, **scope_params},
    ).mappings().all()
    return [
        {
            "reason_code": "stalled_synchronization",
            "human_reason": f"Источник '{r['name']}' не синхронизировался более {_STALE_SYNC_HOURS}ч",
            "source_id": r["id"],
            "source": r["name"],
            "severity": "high",
            "last_successful_cutoff": r["last_successful_cutoff"],
            "calculated_at": _now(),
        }
        for r in rows
    ]


def _enrich_items(db: Session, items: list[dict]) -> list[dict]:
    """GATE D.3, раздел 8.5: item["task_id"] здесь — ВНУТРЕННИЙ
    pyrus_tasks.id (первичный ключ Hub), а не идентификатор задачи Pyrus.
    Наружу он бесполезен: по нему нельзя открыть задачу и его нельзя
    передать ни в один другой инструмент, ожидающий настоящий task_id.
    Плюс не возвращались ни заголовок, ни ссылка — item был практически
    неопознаваем ("что это за задача?").

    Обогащаем ОДНИМ батч-запросом по всем собранным сигналам, а не правкой
    семи отдельных SQL-запросов выше: меньше дублирования и ни один из уже
    проверенных сигнальных запросов не меняется."""
    from app.core.config import get_settings

    internal_ids = sorted({i["task_id"] for i in items if i.get("task_id") is not None})
    if not internal_ids:
        return items

    rows = db.execute(
        text(
            """
            SELECT pt.id AS internal_id, pt.pyrus_task_id, tsd.title
            FROM pyrus_tasks pt
            LEFT JOIN task_search_documents tsd ON tsd.task_id = pt.id
            WHERE pt.id = ANY(:ids)
            """
        ),
        {"ids": internal_ids},
    ).mappings().all()
    by_internal = {r["internal_id"]: r for r in rows}

    settings = get_settings()
    for item in items:
        internal_id = item.get("task_id")
        # Всегда присутствует (в т.ч. None) — потребителю не нужно гадать,
        # есть ключ или нет.
        item["internal_task_id"] = internal_id
        row = by_internal.get(internal_id) if internal_id is not None else None
        if row is None:
            # Сигнал не про задачу (напр. stalled_synchronization) либо
            # задача исчезла — не выдумываем идентификатор.
            item["pyrus_task_id"] = None
            item["title"] = None
            item["pyrus_url"] = None
            continue
        item["task_id"] = row["pyrus_task_id"]
        item["pyrus_task_id"] = row["pyrus_task_id"]
        item["title"] = row["title"]
        item["pyrus_url"] = settings.pyrus_task_url(row["pyrus_task_id"])
    return items


def _canonical_scope(db: Session, scope: ScopeResult) -> ScopeResult:
    """GATE D.3, раздел 8.6/19: в operational top по умолчанию попадали
    источники, которые компания сама пометила как неиспользуемые (напр.
    "НЕ ИСПОЛЬЗОВАТЬ Заявка на работы по договору подряда") — просроченные
    задачи мёртвой формы вытесняли реальные сигналы. Ограничиваем область
    каноническими текущими источниками (default_metrics_included), НЕ
    удаляя ничего: владелец получает исключённые источники явным
    include_non_canonical=True и через обычный поиск."""
    # release candidate 2, раздел 6: к признаку «входит в KPI» добавлен governance-статус.
    # release candidate показал шум: при отключённом фильтре в отчёт попадали архивные и
    # помеченные «НЕ ИСПОЛЬЗОВАТЬ» формы, и 131 исключение тонуло в них.
    # Одного default_metrics_included мало — источник может входить в KPI и
    # при этом ещё не иметь подтверждённого governance-статуса.
    canonical_ids: set[int] = {
        int(r[0])
        for r in db.execute(text(
            "SELECT id FROM pyrus_sources "
            "WHERE default_metrics_included IS TRUE "
            "  AND owner_access_enabled IS TRUE "
            "  AND governance_status = :approved"
        ), {"approved": "APPROVED_ACTIVE"}).all()
    }
    # ScopeResult = set[int] | "ALL" | None (см. app/services/auth/query_scope.py).
    if scope == ALL_ALLOWED:
        return canonical_ids
    if not isinstance(scope, set) or not scope:
        # None/пустое множество/любой другой строковый сентинел — честный
        # deny-all, не расширяем его до канонических источников.
        return scope
    return scope & canonical_ids


def get_attention_required(
    db: Session,
    *,
    limit_per_reason: int = 20,
    role: str | None = None,
    external_identity_id: int | None = None,
    include_non_canonical: bool = False,
) -> dict:
    """Раздел 2 Этапа G6.4: role=None — обратная совместимость (внутренние
    вызовы без реального OAuth-контекста, поведение не меняется). role
    задан — единый allowed_source_ids-scope применяется ко ВСЕМ 7 сигналам,
    включая финансовые и stalled_synchronization (раздел 3).

    GATE D.3, раздел 19: include_non_canonical=True возвращает и
    исключённые из KPI источники (архив/дубли/"НЕ ИСПОЛЬЗОВАТЬ") — для
    владельца, который спрашивает про них намеренно."""
    scope = _resolve_scope(db, role, external_identity_id)
    effective_scope = scope if include_non_canonical else _canonical_scope(db, scope)
    items = (
        _overdue_items(db, limit_per_reason, effective_scope)
        + _no_movement_items(db, limit_per_reason, effective_scope)
        + _due_soon_items(db, limit_per_reason, effective_scope)
        + _reopened_items(db, limit_per_reason, effective_scope)
        + _financial_conflict_items(db, limit_per_reason, effective_scope)
        + _large_amount_items(db, limit_per_reason, effective_scope)
        + _stalled_sync_items(db, effective_scope)
    )
    items = _enrich_items(db, items)
    by_reason: dict[str, int] = {}
    for item in items:
        by_reason[item["reason_code"]] = by_reason.get(item["reason_code"], 0) + 1

    # release candidate 2, раздел 6: что именно попало в область и что из неё выпало.
    # Без этих чисел владелец не может отличить «проблем нет» от «смотрели
    # не туда».
    considered = (len(effective_scope) if isinstance(effective_scope, set)
                  else None)
    total_sources = db.execute(text(
        "SELECT count(*) FROM pyrus_sources")).scalar_one()
    excluded = (total_sources - considered) if considered is not None else None

    return {
        "calculated_at": _now(),
        "total_items": len(items),
        "result_count": len(items),
        "by_reason": by_reason,
        "items": items,
        "sources_considered": considered,
        "sources_excluded": excluded,
        "governance_filter_used": (
            "owner_access_enabled AND default_metrics_included "
            "AND governance_status=APPROVED_ACTIVE"
            if not include_non_canonical else "none (forensic mode)"),
        "date_scope": ("без ограничения по дате: сигналы внимания "
                       "оцениваются на текущий момент"),
        "forensic_mode": bool(include_non_canonical),
        "scope": "canonical_current_sources" if not include_non_canonical else "all_authorized_sources",
        "scope_note": (
            "По умолчанию — только канонические текущие источники (default_metrics_included): "
            "архивные, дублирующие и помеченные «НЕ ИСПОЛЬЗОВАТЬ» формы исключены из "
            "операционного топа, но остаются доступны через include_non_canonical=true и поиск."
        ),
        "note": "reconciliation_mismatch и failed_document_scan сейчас всегда 0 — сверка "
        "field-vs-document не построена в G5 (честный пробел, см. docs/ARCHITECTURE.md)",
    }
