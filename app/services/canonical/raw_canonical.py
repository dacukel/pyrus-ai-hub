"""Sprint 1, разделы 3–4: согласованность raw и canonical.

ЧТО СЛОМАЛОСЬ У ВЛАДЕЛЬЦА. Пять задач подряд показали витрине одно, а
карточке Pyrus другое. #7000000001 — статья расходов уже исправлена в raw,
canonical отдаёт прежние «Налоги (патент)». #7000000001 — в raw дата платежа
и ПП №68, canonical: payment_status=probable, payment_date=null. #7000000001
остаётся open/overdue при наличии ПП №402. Обратный случай #7000000001:
canonical утверждает оплату, raw-маркер пуст.

ПОЧЕМУ ЭТО ОПАСНЕЕ ПУСТОГО ОТВЕТА. Пустой ответ виден. Устаревшее значение
выглядит как факт: владелец читает «не оплачено» и платит второй раз.
Именно поэтому голое значение без отметки о свежести здесь запрещено.

ПРИЧИНА, А НЕ СИМПТОМ. Замер на живой базе: 302 payment_facts построены
раньше, чем задача последний раз менялась в Pyrus, а самая свежая сборка
payment_facts на два дня отставала от последней синхронизации. Значит,
чинить надо не пять записей, а момент пересборки: canonical обязан
перестраиваться сразу после инкрементальной синхронизации изменившейся
задачи, а не ждать часового расписания.
"""

from __future__ import annotations

import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

CONTRACT_VERSION = "owner_sprint1_raw_canonical_v1"

# --- статусы (раздел 4) ----------------------------------------------------

RAW_READY_CANONICAL_READY = "RAW_READY_CANONICAL_READY"
CANONICAL_PENDING = "CANONICAL_PENDING"
CANONICAL_FAILED = "CANONICAL_FAILED"
CANONICAL_STALE = "CANONICAL_STALE"
RAW_CANONICAL_CONFLICT = "RAW_CANONICAL_CONFLICT"
RAW_ONLY = "RAW_ONLY"
CANONICAL_ONLY_INVALID = "CANONICAL_ONLY_INVALID"
RAW_NOT_AVAILABLE = "RAW_NOT_AVAILABLE"

STATUSES = (
    RAW_READY_CANONICAL_READY, CANONICAL_PENDING, CANONICAL_FAILED,
    CANONICAL_STALE, RAW_CANONICAL_CONFLICT, RAW_ONLY,
    CANONICAL_ONLY_INVALID, RAW_NOT_AVAILABLE,
)

#: Насколько canonical может отставать от raw, оставаясь «свежим». Ноль был
#: бы бесполезен: сборка занимает секунды, и любая задача секунду считалась
#: бы устаревшей. Минута отделяет нормальную задержку конвейера от
#: настоящего отставания, которое владелец увидит в ответе.
FRESHNESS_TOLERANCE_SECONDS = 60

#: Как часто идёт выборочная пересборка (см. beat_schedule).
REBUILD_INTERVAL_SECONDS = 300

#: Предел, за которым отставание перестаёт быть задержкой конвейера и
#: становится дефектом. Живой инцидент владельца: от 18,7 часа до 4,7 суток.
#: Час с запасом покрывает нормальную работу и уверенно ловит остановку.
MAX_ACCEPTABLE_STALE_SECONDS = 3600

#: Поля raw, ради которых существует fallback. Список закрытый: подставлять
#: вместо canonical произвольное сырое поле нельзя — его роль не
#: подтверждена, и «похожее по имени» уже приводило к ложным выводам.
RAW_FALLBACK_FIELDS = (
    "payment_date",
    "payment_order_number",
    "expense_category",
    "payment_purpose",
)

_FRESHNESS_SQL = """
SELECT t.id                        AS task_pk,
       t.pyrus_task_id             AS pyrus_task_id,
       t.last_modified_date        AS raw_source_modified_at,
       t.content_hash              AS raw_payload_hash,
       tf.id IS NOT NULL           AS has_task_fact,
       tf.updated_at               AS task_fact_built_at,
       pf.id IS NOT NULL           AS has_payment_fact,
       pf.updated_at               AS payment_fact_built_at,
       pf.payment_status           AS canonical_payment_status,
       pf.payment_date             AS canonical_payment_date,
       pf.payment_order_number     AS canonical_payment_order_number
FROM pyrus_tasks t
LEFT JOIN task_facts tf ON tf.task_id = t.id
LEFT JOIN payment_facts pf ON pf.task_id = t.id AND pf.payment_sequence = 1
WHERE t.pyrus_task_id = ANY(:pyrus_task_ids)
"""


def _lag_seconds(raw: datetime.datetime | None,
                 built: datetime.datetime | None) -> float | None:
    """Насколько canonical ОТСТАЁТ от raw. Ноль означает «не отстаёт».

    Отрицательного отставания не бывает: пересобранный сегодня canonical
    старше вчерашнего изменения задачи не на «минус сутки», а ни на
    сколько. Знак в этом поле читался как ошибка расчёта.
    """
    if raw is None or built is None:
        return None
    return round(max(0.0, (raw - built).total_seconds()), 3)


def _status_for(row: dict[str, Any]) -> tuple[str, str]:
    """Статус и его причина. Причина обязательна: голого статуса мало."""
    raw_at = row["raw_source_modified_at"]
    if raw_at is None:
        return RAW_NOT_AVAILABLE, "raw-версия задачи не синхронизирована"

    if not row["has_task_fact"] and not row["has_payment_fact"]:
        return RAW_ONLY, ("canonical для задачи не построен; значения "
                          "доступны только из raw")

    lags = [
        _lag_seconds(raw_at, row["task_fact_built_at"]),
        _lag_seconds(raw_at, row["payment_fact_built_at"]),
    ]
    worst = max((x for x in lags if x is not None), default=None)
    if worst is None:
        return CANONICAL_PENDING, "canonical ещё строится"
    if worst > FRESHNESS_TOLERANCE_SECONDS:
        return CANONICAL_STALE, (
            f"canonical построен на {int(worst)} с раньше последнего "
            "изменения задачи в Pyrus")
    return RAW_READY_CANONICAL_READY, "canonical соответствует raw"


def task_freshness(
    db: Session, pyrus_task_ids: list[int]
) -> dict[int, dict[str, Any]]:
    """Свежесть canonical относительно raw по каждой задаче."""
    if not pyrus_task_ids:
        return {}
    rows = db.execute(
        text(_FRESHNESS_SQL),
        {"pyrus_task_ids": [int(x) for x in pyrus_task_ids]},
    ).mappings().all()

    out: dict[int, dict[str, Any]] = {}
    for r in rows:
        row = dict(r)
        status, reason = _status_for(row)
        # СТАРШАЯ из сборок, а не свежая. task_facts пересобирается чаще
        # payment_facts, и максимум прятал бы именно ту витрину, которая
        # отстала: число в ответе противоречило бы собственному статусу.
        built = min(
            (x for x in (row["task_fact_built_at"], row["payment_fact_built_at"])
             if x is not None),
            default=None,
        )
        out[int(row["pyrus_task_id"])] = {
            "pyrus_task_id": int(row["pyrus_task_id"]),
            "raw_source_modified_at": (row["raw_source_modified_at"].isoformat()
                                       if row["raw_source_modified_at"] else None),
            "raw_payload_hash": row["raw_payload_hash"],
            "canonical_built_at": built.isoformat() if built else None,
            "canonical_source_modified_at": (
                row["task_fact_built_at"].isoformat()
                if row["task_fact_built_at"] else None),
            "task_fact_built_at": (row["task_fact_built_at"].isoformat()
                                   if row["task_fact_built_at"] else None),
            "payment_fact_built_at": (row["payment_fact_built_at"].isoformat()
                                      if row["payment_fact_built_at"] else None),
            "canonical_freshness_seconds": _lag_seconds(
                row["raw_source_modified_at"], built),
            "raw_canonical_status": status,
            "raw_canonical_reason": reason,
            "contract_version": CONTRACT_VERSION,
        }
    for tid in pyrus_task_ids:
        out.setdefault(int(tid), {
            "pyrus_task_id": int(tid),
            "raw_canonical_status": RAW_NOT_AVAILABLE,
            "raw_canonical_reason": "задача отсутствует в синхронизированных данных",
            "contract_version": CONTRACT_VERSION,
        })
    return out


def stale_task_pks(db: Session, *, limit: int = 5000) -> list[int]:
    """Задачи, чей canonical отстал. Основа выборочной пересборки.

    ДВА ОСНОВАНИЯ, А НЕ ОДНО. Сравнения с датой изменения задачи мало.
    #7000000001 не менялся с 08:39, витрина построена в 08:55 и выглядела
    свежей — а слой разобранных полей пересобрался в 16:10, и платёжных
    полей там уже не было. Витрина отстаёт от слоя, из которого строится,
    без единого изменения самой задачи, и первое условие такого отставания
    не видит вовсе.
    """
    rows = db.execute(text(
        """
        SELECT DISTINCT t.id
        FROM pyrus_tasks t
        LEFT JOIN task_facts tf ON tf.task_id = t.id
        LEFT JOIN payment_facts pf ON pf.task_id = t.id
        LEFT JOIN financial_facts ff ON ff.task_id = t.id
        WHERE (
                (t.last_modified_date IS NOT NULL
                 AND (
                    (tf.updated_at IS NOT NULL
                     AND tf.updated_at
                         < t.last_modified_date - make_interval(secs => :tol))
                 OR (pf.updated_at IS NOT NULL
                     AND pf.updated_at
                         < t.last_modified_date - make_interval(secs => :tol))
                 ))
             OR (pf.updated_at IS NOT NULL AND ff.updated_at IS NOT NULL
                 AND ff.updated_at > pf.updated_at + make_interval(secs => :tol))
          )
        ORDER BY t.id
        LIMIT :limit
        """
    ), {"tol": FRESHNESS_TOLERANCE_SECONDS, "limit": limit}).scalars().all()
    return [int(x) for x in rows]


def consistency_report(db: Session) -> dict[str, Any]:
    """Сколько задач отстаёт и насколько — для приёмки и мониторинга."""
    row = db.execute(text(
        """
        SELECT
          (SELECT count(*) FROM pyrus_tasks) AS tasks_total,
          (SELECT count(*) FROM pyrus_tasks t
             LEFT JOIN task_facts tf ON tf.task_id = t.id
            WHERE tf.id IS NULL) AS raw_without_canonical,
          (SELECT count(DISTINCT t.id) FROM pyrus_tasks t
             JOIN payment_facts pf ON pf.task_id = t.id
            WHERE pf.updated_at < t.last_modified_date
                  - make_interval(secs => :tol)) AS payment_facts_stale,
          (SELECT count(DISTINCT t.id) FROM pyrus_tasks t
             JOIN task_facts tf ON tf.task_id = t.id
            WHERE tf.updated_at < t.last_modified_date
                  - make_interval(secs => :tol)) AS task_facts_stale,
          (SELECT max(updated_at) FROM payment_facts) AS newest_payment_fact_build,
          -- Худшее отставание важнее их количества: сорок задач, отставших
          -- на минуту, — это работающий конвейер, а одна, отставшая на
          -- четверо суток, — остановившийся. Счётчик один эти случаи не
          -- различает, и именно поэтому раньше отставание заметил владелец,
          -- а не мониторинг.
          (SELECT coalesce(max(extract(epoch FROM t.last_modified_date - pf.updated_at)), 0)
             FROM pyrus_tasks t JOIN payment_facts pf ON pf.task_id = t.id
            WHERE pf.updated_at < t.last_modified_date) AS worst_stale_seconds
        """
    ), {"tol": FRESHNESS_TOLERANCE_SECONDS}).mappings().one()

    worst = float(row["worst_stale_seconds"] or 0)
    return {
        "contract_version": CONTRACT_VERSION,
        "tasks_total": int(row["tasks_total"]),
        "raw_without_canonical": int(row["raw_without_canonical"]),
        "payment_facts_stale": int(row["payment_facts_stale"]),
        "task_facts_stale": int(row["task_facts_stale"]),
        "newest_payment_fact_build": (
            row["newest_payment_fact_build"].isoformat()
            if row["newest_payment_fact_build"] else None),
        "freshness_tolerance_seconds": FRESHNESS_TOLERANCE_SECONDS,
        "worst_stale_seconds": round(worst, 1),
        "rebuild_interval_seconds": REBUILD_INTERVAL_SECONDS,
        "pipeline_healthy": worst <= MAX_ACCEPTABLE_STALE_SECONDS,
        "status": ("PASS" if worst <= MAX_ACCEPTABLE_STALE_SECONDS
                   else "PARTIAL" if worst <= 3 * MAX_ACCEPTABLE_STALE_SECONDS
                   else "FAIL"),
        "as_of": datetime.datetime.now(datetime.UTC).isoformat(),
    }


# --- raw fallback (раздел 4, пункт 2) -------------------------------------

#: financial_facts строится в момент синхронизации задачи и потому идёт
#: вровень с raw, тогда как payment_facts пересобирается отдельно и
#: отстаёт. Замер: 302 задачи с устаревшим payment_facts против 5 с
#: устаревшим task_facts. Поэтому именно financial_facts служит источником
#: fallback, а не «сырой JSON» — роль поля здесь уже подтверждена разбором.
_RAW_MARKERS_SQL = """
SELECT t.pyrus_task_id,
       max(ff.payment_date)                          AS payment_date,
       max(ff.payment_order_number)                  AS payment_order_number,
       max(ff.payment_purpose)                       AS payment_purpose,
       max(ff.budget_item)                           AS expense_category,
       max(ff.updated_at)                            AS built_at
FROM pyrus_tasks t
JOIN financial_facts ff ON ff.task_id = t.id
WHERE t.pyrus_task_id = ANY(:pyrus_task_ids)
GROUP BY t.pyrus_task_id
"""


def raw_payment_markers(
    db: Session, pyrus_task_ids: list[int]
) -> dict[int, dict[str, Any]]:
    """Признаки платежа прямо из разобранных полей задачи.

    Нужны, когда canonical отстаёт: значение уже есть, и отвечать
    «получить невозможно» в этот момент — неправда.
    """
    if not pyrus_task_ids:
        return {}
    rows = db.execute(text(_RAW_MARKERS_SQL), {
        "pyrus_task_ids": [int(x) for x in pyrus_task_ids],
    }).mappings().all()

    out: dict[int, dict[str, Any]] = {}
    for r in rows:
        bucket: dict[str, Any] = {}
        for field_name in RAW_FALLBACK_FIELDS:
            value = r[field_name]
            if value in (None, ""):
                continue
            bucket[field_name] = (
                value.isoformat()
                if isinstance(value, datetime.date | datetime.datetime)
                else str(value)
            )
        if r["built_at"] is not None:
            bucket["raw_fields_built_at"] = r["built_at"].isoformat()
        out[int(r["pyrus_task_id"])] = bucket
    return out


def payment_evidence(db: Session, pyrus_task_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Сводит raw-маркеры и canonical, называя расхождение своим именем.

    Ключевой запрет владельца: открытый workflow не означает «не оплачено».
    Если raw содержит дату платежа или номер ПП, ответ обязан это показать,
    даже когда витрина ещё говорит probable.
    """
    freshness = task_freshness(db, pyrus_task_ids)
    markers = raw_payment_markers(db, pyrus_task_ids)
    canonical = {
        int(r["pyrus_task_id"]): dict(r)
        for r in db.execute(text(_FRESHNESS_SQL), {
            "pyrus_task_ids": [int(x) for x in pyrus_task_ids]}).mappings().all()
    }

    out: dict[int, dict[str, Any]] = {}
    for tid in (int(x) for x in pyrus_task_ids):
        raw = markers.get(tid, {})
        can = canonical.get(tid, {})
        raw_has = bool(raw.get("payment_date") or raw.get("payment_order_number"))
        can_has = bool(can.get("canonical_payment_date")
                       or can.get("canonical_payment_order_number"))

        if raw_has and not can_has:
            status = CANONICAL_STALE
            reason = ("raw содержит признак платежа, витрина его ещё не "
                      "построила; считать задачу неоплаченной нельзя")
        elif can_has and not raw_has:
            status = RAW_CANONICAL_CONFLICT
            reason = ("витрина утверждает оплату, в raw-полях признака нет; "
                      "требуется разбор, автоматическая правка запрещена")
        else:
            status = freshness.get(tid, {}).get(
                "raw_canonical_status", RAW_NOT_AVAILABLE)
            reason = freshness.get(tid, {}).get("raw_canonical_reason", "")

        out[tid] = {
            **freshness.get(tid, {}),
            "raw_payment_date": raw.get("payment_date"),
            "raw_payment_order_number": raw.get("payment_order_number"),
            "canonical_payment_status": can.get("canonical_payment_status"),
            "canonical_payment_date": (
                can["canonical_payment_date"].isoformat()
                if can.get("canonical_payment_date") else None),
            "canonical_payment_order_number": can.get(
                "canonical_payment_order_number"),
            "raw_canonical_status": status,
            "raw_canonical_reason": reason,
            "payment_marker_present": raw_has or can_has,
            "payment_marker_source": ("raw" if raw_has and not can_has
                                      else "canonical" if can_has and not raw_has
                                      else "both" if raw_has else "none"),
        }
    return out
