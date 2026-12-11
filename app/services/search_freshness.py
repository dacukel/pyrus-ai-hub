"""release candidate 2, раздел 4: свежесть поискового индекса как измеримое состояние.

ЧТО СЛУЧИЛОСЬ В release candidate. Мониторинг вернул CRITICAL, потому что одна только
что созданная задача ещё не попала в индекс. Точные обращения к карточкам
при этом работали, поиск работал, ничего не было сломано. Владелец увидел
слово CRITICAL и обязан был на него отреагировать — на задержку в минуту.

ПОЧЕМУ ОДНОГО СЧЁТЧИКА МАЛО. «Сколько задач нет в индексе» не отличает
конвейер, который идёт с нормальной задержкой, от конвейера, который встал.
Переиндексация ходит раз в шесть минут: в любой момент несколько свежих
задач законно ждут очереди. Признак остановки — не наличие отставших, а их
ВОЗРАСТ.

Отсюда пороги ниже: они заданы в минутах ожидания, а не в количестве строк.
"""

from __future__ import annotations

import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

CONTRACT_VERSION = "owner_rc2_search_freshness_v1"

HEALTHY = "HEALTHY"
DEGRADED_WITHIN_RECOVERY = "DEGRADED_WITHIN_RECOVERY"
STALE = "STALE"
BROKEN = "BROKEN"

STATUSES = (HEALTHY, DEGRADED_WITHIN_RECOVERY, STALE, BROKEN)

#: Как часто ходит инкрементальная переиндексация (см. beat_schedule).
REINDEX_INTERVAL_SECONDS = 360

#: Задача моложе одного интервала может законно отсутствовать в индексе —
#: её очередь ещё не наступила. Это не деградация, а нормальный ход.
GRACE_SECONDS = REINDEX_INTERVAL_SECONDS

#: До двух интервалов — конвейер догоняет. Такое состояние видно, но
#: вмешательства не требует.
RECOVERY_SECONDS = 2 * REINDEX_INTERVAL_SECONDS

#: Полчаса без индексации свежей задачи означает, что переиндексация не
#: отработала пять раз подряд. Это уже отказ, а не задержка.
STALE_SECONDS = 1800

#: Сутки — конвейер стоит. Ровно так выглядел инцидент 25 августа, когда
#: индекс не обновлялся и 13 000 задач остались без строки поиска.
BROKEN_SECONDS = 86400

_SQL = """
SELECT
  (SELECT count(*) FROM pyrus_tasks) AS raw_task_count,
  (SELECT count(*) FROM task_search_documents) AS search_index_task_count,
  (SELECT count(*) FROM pyrus_tasks t
     WHERE NOT EXISTS (SELECT 1 FROM task_search_documents d
                        WHERE d.task_id = t.id)) AS missing_from_index_count,
  (SELECT count(*) FROM pyrus_tasks t
     JOIN task_search_documents d ON d.task_id = t.id
    WHERE d.indexed_at < t.last_modified_date) AS stale_index_count,
  (SELECT max(indexed_at) FROM task_search_documents) AS last_successful_index_at,
  (SELECT coalesce(max(extract(epoch FROM now() - t.first_seen_at)), 0)
     FROM pyrus_tasks t
    WHERE NOT EXISTS (SELECT 1 FROM task_search_documents d
                       WHERE d.task_id = t.id)) AS max_missing_age_seconds
"""

_LAG_SQL = """
SELECT extract(epoch FROM now() - t.first_seen_at) AS lag
FROM pyrus_tasks t
WHERE NOT EXISTS (SELECT 1 FROM task_search_documents d WHERE d.task_id = t.id)
UNION ALL
SELECT extract(epoch FROM now() - t.last_modified_date) AS lag
FROM pyrus_tasks t JOIN task_search_documents d ON d.task_id = t.id
WHERE d.indexed_at < t.last_modified_date
"""


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))
    return round(ordered[index], 1)


def _status_for(max_lag: float, missing: int) -> tuple[str, str]:
    if missing == 0:
        return HEALTHY, "все задачи представлены в индексе"
    if max_lag <= GRACE_SECONDS:
        return (HEALTHY,
                f"{missing} свежих задач ждут ближайшей переиндексации "
                f"(не старше {int(GRACE_SECONDS / 60)} мин) — это нормальный "
                "ход конвейера, а не отказ")
    if max_lag <= RECOVERY_SECONDS:
        return (DEGRADED_WITHIN_RECOVERY,
                f"конвейер догоняет: самая старая неиндексированная задача "
                f"ждёт {int(max_lag / 60)} мин при интервале "
                f"{int(REINDEX_INTERVAL_SECONDS / 60)} мин")
    if max_lag <= BROKEN_SECONDS:
        return (STALE,
                f"переиндексация не отрабатывает: задача ждёт "
                f"{int(max_lag / 60)} мин")
    return (BROKEN,
            f"индекс не обновлялся: самая старая задача ждёт "
            f"{int(max_lag / 3600)} ч")


def search_index_health(db: Session) -> dict[str, Any]:
    """Состояние индекса с порогом по возрасту, а не по количеству."""
    row = db.execute(text(_SQL)).mappings().one()
    lags = [float(r[0]) for r in db.execute(text(_LAG_SQL)).all()
            if r[0] is not None]
    max_lag = float(row["max_missing_age_seconds"] or 0)
    if lags:
        max_lag = max(max_lag, max(lags))

    missing = int(row["missing_from_index_count"])
    status, reason = _status_for(max_lag, missing)

    return {
        "contract_version": CONTRACT_VERSION,
        "raw_task_count": int(row["raw_task_count"]),
        "search_index_task_count": int(row["search_index_task_count"]),
        "missing_from_index_count": missing,
        "stale_index_count": int(row["stale_index_count"]),
        "max_index_lag_seconds": round(max_lag, 1),
        "p50_index_lag_seconds": _percentile(lags, 0.50),
        "p95_index_lag_seconds": _percentile(lags, 0.95),
        "last_successful_index_at": (
            row["last_successful_index_at"].isoformat()
            if row["last_successful_index_at"] else None),
        "reindex_interval_seconds": REINDEX_INTERVAL_SECONDS,
        "thresholds": {
            "healthy_up_to_seconds": GRACE_SECONDS,
            "recovery_up_to_seconds": RECOVERY_SECONDS,
            "stale_up_to_seconds": BROKEN_SECONDS,
        },
        "status": status,
        "reason": reason,
        "as_of": datetime.datetime.now(datetime.UTC).isoformat(),
    }


def indexing_scenarios(db: Session) -> dict[str, Any]:
    """Покрытие инкрементальной индексации по типам изменения.

    Раздел 4 требует проверить не только новую задачу: изменение,
    архивирование, комментарий и вложение тоже обязаны доходить до
    индекса. Здесь измеряется отставание по каждому из них отдельно —
    общий счётчик скрыл бы, что один из путей не работает.
    """
    rows = db.execute(text(
        """
        SELECT 'new_task' AS scenario,
               count(*) FILTER (WHERE d.task_id IS NULL) AS not_indexed,
               count(*) AS total
          FROM pyrus_tasks t
          LEFT JOIN task_search_documents d ON d.task_id = t.id
         WHERE t.first_seen_at > now() - interval '1 day'
        UNION ALL
        SELECT 'modified_task',
               count(*) FILTER (WHERE d.indexed_at < t.last_modified_date),
               count(*)
          FROM pyrus_tasks t
          JOIN task_search_documents d ON d.task_id = t.id
         WHERE t.last_modified_date > now() - interval '1 day'
        UNION ALL
        SELECT 'archived_task',
               count(*) FILTER (WHERE d.task_id IS NULL),
               count(*)
          FROM pyrus_tasks t
          LEFT JOIN task_search_documents d ON d.task_id = t.id
         WHERE t.is_archived
        UNION ALL
        SELECT 'new_comment',
               count(*) FILTER (WHERE d.indexed_at < c.create_date),
               count(*)
          FROM pyrus_comments c
          JOIN pyrus_tasks t ON t.id = c.task_id
          LEFT JOIN task_search_documents d ON d.task_id = t.id
         WHERE c.create_date > now() - interval '1 day'
        UNION ALL
        SELECT 'new_attachment',
               count(*) FILTER (WHERE d.task_id IS NULL),
               count(*)
          FROM documents doc
          JOIN pyrus_tasks t ON t.id = doc.task_id
          LEFT JOIN task_search_documents d ON d.task_id = t.id
         WHERE doc.created_at > now() - interval '1 day'
        """
    )).mappings().all()

    scenarios = {
        r["scenario"]: {
            "total": int(r["total"]),
            "not_reflected": int(r["not_indexed"] or 0),
            "coverage_percent": (
                round(100.0 * (int(r["total"]) - int(r["not_indexed"] or 0))
                      / int(r["total"]), 1) if r["total"] else 100.0),
        }
        for r in rows
    }
    return {
        "contract_version": CONTRACT_VERSION,
        "scenarios": scenarios,
        "window": "24 часа",
        "as_of": datetime.datetime.now(datetime.UTC).isoformat(),
    }
