"""GATE E.4D.1C.3, разделы 6/20: правда о доступе к источникам и состояние конвейеров.

ЗАЧЕМ. Гейт E.4D.1C.2 нашёл 39 форм, известных Hub и не видимых текущей
учётной записи Pyrus. Их нельзя ни удалить (в них лежат исторические
задачи, по которым владелец задаёт вопросы), ни считать актуальными
(данные заморожены на дне потери доступа). Единственный честный выход —
назвать состояние каждой и пометить ответы по ним как несвежие.

ЧЕГО ЗДЕСЬ НЕТ. Автоматического решения. Отличить «доступ забрали» от
«форму вывели из эксплуатации» снаружи невозможно: и то и другое выглядит
как исчезновение из списка форм. Поэтому модуль готовит владельцу разбор с
рекомендацией, а не отключает источники сам.

РАЗДЕЛ 20. Счётчики Prometheus живут в процессе и обнуляются при каждом
деплое — состояние конвейера по ним не восстановить. Здесь оно
вычисляется по БД, поэтому переживает перезапуск.
"""

from __future__ import annotations

import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

CONTRACT_VERSION = "gate_e4d1c3_source_access_v1"

ACCESS_READY = "ACCESS_READY"
ACCESS_LOST = "ACCESS_LOST"
FORM_RETIRED_CONFIRMED = "FORM_RETIRED_CONFIRMED"
FORM_REPLACED = "FORM_REPLACED"
UNKNOWN_OWNER_DECISION_REQUIRED = "UNKNOWN_OWNER_DECISION_REQUIRED"

STALE_SOURCE_DATA = "STALE_SOURCE_DATA"
FRESH = "FRESH"

RESTORE_ACCESS_RECOMMENDED = "RESTORE_ACCESS_RECOMMENDED"
RETIRE_RECOMMENDED = "RETIRE_RECOMMENDED"
NEEDS_BUSINESS_REVIEW = "NEEDS_BUSINESS_REVIEW"

#: Порог «в форме недавно шла работа». Полгода выбраны не наугад: годовые
#: кадровые и финансовые циклы дают всплески раз в квартал, и более узкое
#: окно объявило бы мёртвыми живые сезонные формы.
RECENT_ACTIVITY_DAYS = 180


def _iso(v: Any) -> str | None:
    return v.isoformat() if isinstance(v, datetime.datetime | datetime.date) else None


def access_report(db: Session) -> dict[str, Any]:
    """Разбор по каждому источнику, невидимому текущей учётной записи."""
    rows = db.execute(text(
        """
        SELECT s.id AS source_id, s.pyrus_source_id AS form_id, s.name,
               s.governance_status, s.enabled, s.raw_sync_enabled,
               s.owner_access_enabled, s.default_metrics_included,
               s.last_discovered_at, s.superseded_by_id, s.duplicate_of_id,
               (SELECT count(*) FROM form_schema_snapshots f
                 WHERE f.form_id = s.pyrus_source_id) AS has_snapshot,
               (SELECT count(*) FROM pyrus_task_sources ts WHERE ts.source_id = s.id)
                   AS historical_task_count,
               (SELECT count(*) FROM pyrus_task_sources ts
                  JOIN pyrus_tasks t ON t.id = ts.task_id
                 WHERE ts.source_id = s.id AND coalesce(t.is_archived,false) = false)
                   AS active_task_count,
               (SELECT max(t.last_modified_date) FROM pyrus_task_sources ts
                  JOIN pyrus_tasks t ON t.id = ts.task_id
                 WHERE ts.source_id = s.id) AS last_task_modified_at,
               (SELECT max(sr.finished_at) FROM sync_runs sr
                 WHERE sr.source_id = s.id AND sr.status = 'SUCCESS')
                   AS last_successful_sync_at,
               (SELECT max(sr.started_at) FROM sync_runs sr
                 WHERE sr.source_id = s.id AND sr.status <> 'SUCCESS')
                   AS last_failed_sync_at,
               (SELECT count(*) FROM sync_runs sr
                 WHERE sr.source_id = s.id AND sr.status <> 'SUCCESS'
                   AND sr.started_at > now() - interval '7 days')
                   AS recent_failed_runs
        FROM pyrus_sources s
        WHERE s.source_type = 'FORM'
        """
    )).mappings().all()

    now = datetime.datetime.now(datetime.UTC)
    recent_cutoff = now - datetime.timedelta(days=RECENT_ACTIVITY_DAYS)

    ready: list[dict[str, Any]] = []
    lost: list[dict[str, Any]] = []

    for r in rows:
        visible = bool(r["has_snapshot"])
        last_mod = r["last_task_modified_at"]
        recently_active = bool(last_mod and last_mod > recent_cutoff)

        if visible:
            ready.append({
                "form_id": r["form_id"], "source_id": r["source_id"],
                "source_name": r["name"], "current_access_status": ACCESS_READY,
                "freshness_status": FRESH,
            })
            continue

        # Форма невидима. Различаем по следам, но решение оставляем человеку.
        if r["superseded_by_id"] or r["duplicate_of_id"]:
            status, recommendation = FORM_REPLACED, RETIRE_RECOMMENDED
        elif r["historical_task_count"] == 0:
            status, recommendation = FORM_RETIRED_CONFIRMED, RETIRE_RECOMMENDED
        elif recently_active or r["active_task_count"] > 0:
            status, recommendation = ACCESS_LOST, RESTORE_ACCESS_RECOMMENDED
        else:
            status, recommendation = UNKNOWN_OWNER_DECISION_REQUIRED, NEEDS_BUSINESS_REVIEW

        lost.append({
            "form_id": r["form_id"],
            "source_id": r["source_id"],
            "source_name": r["name"],
            "governance_status": str(r["governance_status"]),
            "last_visible_at": _iso(r["last_discovered_at"]),
            "last_successful_sync_at": _iso(r["last_successful_sync_at"]),
            "last_access_denied_at": _iso(r["last_failed_sync_at"]),
            "consecutive_access_denied_count": int(r["recent_failed_runs"] or 0),
            "historical_task_count": int(r["historical_task_count"] or 0),
            "active_task_count": int(r["active_task_count"] or 0),
            "last_task_modified_at": _iso(last_mod),
            "current_access_status": status,
            "freshness_status": STALE_SOURCE_DATA,
            "business_relevance_evidence": (
                f"задач в Hub: {r['historical_task_count'] or 0}, "
                f"из них не в архиве: {r['active_task_count'] or 0}, "
                f"последняя правка: {_iso(last_mod) or 'нет данных'}"
            ),
            "owner_recommendation": recommendation,
            "historical_data_retained": True,
            "excluded_from_fresh_claims": True,
        })

    by_status: dict[str, int] = {}
    by_reco: dict[str, int] = {}
    for item in lost:
        by_status[item["current_access_status"]] = by_status.get(
            item["current_access_status"], 0) + 1
        by_reco[item["owner_recommendation"]] = by_reco.get(
            item["owner_recommendation"], 0) + 1

    return {
        "contract_version": CONTRACT_VERSION,
        "as_of": now.isoformat(),
        "form_source_total": len(rows),
        "access_ready_count": len(ready),
        "access_lost_count": len(lost),
        "access_lost_with_active_tasks": sum(
            1 for i in lost if i["active_task_count"] > 0),
        "historical_tasks_behind_lost_sources": sum(
            i["historical_task_count"] for i in lost),
        "by_access_status": by_status,
        "by_owner_recommendation": by_reco,
        "company_data_completeness": "PARTIAL" if lost else "FULL",
        "company_data_completeness_reason": (
            f"{len(lost)} форм не видны текущей учётной записи Pyrus; их "
            "данные остаются доступны для поиска, но помечены как несвежие и "
            "не участвуют в утверждениях о текущем состоянии."
        ) if lost else None,
        "sources": lost,
    }


def pipeline_state(db: Session) -> dict[str, Any]:
    """Раздел 20: состояние конвейеров, вычисленное по БД.

    Не по счётчикам процесса: те обнуляются при каждом деплое, и после
    перезапуска мониторинг показывал бы ноль вместо реального отставания.
    """
    def scalar(sql: str) -> Any:
        return db.execute(text(sql)).scalar()

    now = datetime.datetime.now(datetime.UTC)
    state = {
        "contract_version": CONTRACT_VERSION,
        "as_of": now.isoformat(),
        "last_discovery_run": _iso(scalar(
            "SELECT max(created_at) FROM audit_log WHERE action='pyrus_discover'")),
        "last_schema_drift_scan": _iso(scalar(
            "SELECT max(created_at) FROM audit_log WHERE action='schema_drift_scan'")),
        "last_incremental_sync": _iso(scalar(
            "SELECT max(started_at) FROM sync_runs WHERE sync_type='INCREMENTAL'")),
        "sync_runs_last_hour": scalar(
            "SELECT count(*) FROM sync_runs WHERE started_at > now() - interval '1 hour'"),
        "sync_failures_last_hour": scalar(
            "SELECT count(*) FROM sync_runs WHERE started_at > now() - interval '1 hour'"
            " AND status <> 'SUCCESS'"),
        "sources_with_access_denied_7d": scalar(
            "SELECT count(DISTINCT source_id) FROM sync_runs"
            " WHERE status <> 'SUCCESS' AND started_at > now() - interval '7 days'"),
        "open_schema_drift_events": scalar(
            "SELECT count(*) FROM schema_drift_events WHERE review_status='open'"),
        "unmapped_new_fields": scalar(
            "SELECT count(*) FROM schema_drift_events"
            " WHERE review_status='open' AND drift_class='ADDITIVE_FIELD'"),
        "search_index_missing": scalar(
            "SELECT count(*) FROM pyrus_tasks t WHERE NOT EXISTS"
            " (SELECT 1 FROM task_search_documents d WHERE d.task_id=t.id)"),
        "search_index_missing_recent": scalar(
            "SELECT count(*) FROM pyrus_tasks t"
            " WHERE t.first_seen_at > now() - interval '2 days'"
            " AND NOT EXISTS (SELECT 1 FROM task_search_documents d WHERE d.task_id=t.id)"),
        "documents_awaiting_download": scalar(
            "SELECT count(*) FROM documents WHERE download_status='DISCOVERED'"),
        "documents_created_last_hour": scalar(
            "SELECT count(*) FROM documents WHERE created_at > now() - interval '1 hour'"),
        "documents_processed_last_hour": scalar(
            "SELECT count(*) FROM documents WHERE updated_at > now() - interval '1 hour'"),
        # `encrypted_raw_payload` is intentionally NULL for internal sources:
        # their canonical payload is safe to keep in `normalized_payload`.
        # Counting those rows as "without raw payload" made the diagnostic
        # claim that every task was incomplete, although every current task
        # had a stored payload.  Keep the old key, but make it mean what it
        # says and expose the storage mode explicitly.
        "tasks_with_encrypted_raw_payload": scalar(
            "SELECT count(*) FROM pyrus_tasks "
            "WHERE encrypted_raw_payload IS NOT NULL"),
        "tasks_with_plain_normalized_payload": scalar(
            "SELECT count(*) FROM pyrus_tasks "
            "WHERE encrypted_raw_payload IS NULL AND normalized_payload IS NOT NULL"),
        "tasks_with_any_payload": scalar(
            "SELECT count(*) FROM pyrus_tasks "
            "WHERE encrypted_raw_payload IS NOT NULL OR normalized_payload IS NOT NULL"),
        "tasks_without_raw_payload": scalar(
            "SELECT count(*) FROM pyrus_tasks "
            "WHERE encrypted_raw_payload IS NULL AND normalized_payload IS NULL"),
    }

    alerts: list[dict[str, Any]] = []

    def alert(code: str, detail: str, severity: str = "warning") -> None:
        alerts.append({"code": code, "severity": severity, "detail": detail})

    def stale(value: str | None, hours: int) -> bool:
        if not value:
            return True
        return (now - datetime.datetime.fromisoformat(value)).total_seconds() > hours * 3600

    if stale(state["last_incremental_sync"], 1):
        alert("INCREMENTAL_SYNC_STALE",
              "инкрементальная синхронизация не запускалась больше часа", "critical")
    if stale(state["last_discovery_run"], 3):
        alert("FORM_DISCOVERY_STALE", "обнаружение форм не запускалось больше 3 часов")
    if stale(state["last_schema_drift_scan"], 12):
        alert("SCHEMA_DRIFT_SCAN_STALE", "сверка шаблонов не запускалась больше 12 часов")
    if state["sources_with_access_denied_7d"]:
        alert("SOURCE_ACCESS_LOST",
              "источников с отказом доступа за неделю: "
              f"{state['sources_with_access_denied_7d']}")
    if state["unmapped_new_fields"]:
        alert("UNMAPPED_FIELD_DETECTED",
              f"новых полей без разметки: {state['unmapped_new_fields']}")
    if state["search_index_missing_recent"]:
        alert("SEARCH_INDEXING_LAG",
              "свежих задач без поискового индекса: "
              f"{state['search_index_missing_recent']}", "critical")
    if state["documents_awaiting_download"] > 20000:
        alert("DOCUMENT_DISCOVERY_LAG",
              f"документов в очереди загрузки: {state['documents_awaiting_download']}")

    state["alerts"] = alerts
    state["alert_count"] = len(alerts)
    state["critical_alert_count"] = sum(1 for a in alerts if a["severity"] == "critical")
    state["overall_status"] = (
        "CRITICAL" if state["critical_alert_count"]
        else "DEGRADED" if alerts else "HEALTHY"
    )
    return state
