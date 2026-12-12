"""GATE E.2, раздел 15: манифест покрытия Pyrus API.

ПРИНЦИП. Не утверждать 100%, если endpoint недоступен или не проверялся.
Манифест отвечает на вопрос «что Hub знает и чего он НЕ знает», и второе
здесь важнее первого: доверие к системе создаётся доказанной полнотой, а
не умолчанием о пробелах.

Каждая позиция получает статус:
  COVERED          — есть локальные данные и подтверждённый доступ
  PARTIAL          — данные есть, но заведомо не полные
  BLOCKED          — endpoint или объект недоступен текущей identity
  NOT_IMPLEMENTED  — Hub этот endpoint не синхронизирует
  UNKNOWN          — проверить не удалось; НЕ выдаётся за покрытие
"""

from __future__ import annotations

import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

COVERED = "COVERED"
PARTIAL = "PARTIAL"
BLOCKED = "BLOCKED"
NOT_IMPLEMENTED = "NOT_IMPLEMENTED"
UNKNOWN = "UNKNOWN"
# Локальных объектов БОЛЬШЕ, чем отдаёт API. Это не «покрытие 126%», а
# признак того, что часть источников перестала быть видимой: их данные
# заморожены и больше не обновятся. Отдельный статус, потому что как
# покрытие это читать нельзя.
LOCAL_EXCEEDS_REMOTE = "LOCAL_EXCEEDS_REMOTE"

# Здесь нет tenant-specific исключений. Если конкретная Pyrus identity не
# видит источник, его следует фиксировать результатом текущего reconciliation,
# а не зашивать ID формы в дистрибутив.
KNOWN_BLOCKED_FORMS: dict[str, str] = {}


def _scalar(db: Session, sql: str) -> int:
    return int(db.execute(text(sql)).scalar_one() or 0)


def build_coverage_manifest(
    db: Session, *, remote_counts: dict[str, int] | None = None
) -> dict[str, Any]:
    """Собирает манифест по локальным данным.

    `remote_counts` — фактические значения, полученные живыми вызовами API
    (см. scripts/coverage_probe). Если их нет, покрытие по соответствующей
    позиции остаётся UNKNOWN: считать локальное число полным только потому,
    что удалённое неизвестно, — ровно та ошибка, которую манифест и должен
    предотвращать.
    """
    remote = remote_counts or {}
    now = datetime.datetime.now(datetime.UTC)

    local = {
        "forms": _scalar(db, "SELECT count(*) FROM pyrus_sources WHERE source_type='FORM'"),
        "lists": _scalar(db, "SELECT count(*) FROM pyrus_sources WHERE source_type='LIST'"),
        "tasks": _scalar(db, "SELECT count(*) FROM pyrus_tasks"),
        # Internal sources keep the canonical payload in normalized_payload;
        # only sensitive sources require the encrypted column.  Counting
        # encrypted rows alone falsely reported zero task details on a normal
        # installation.
        "task_details": _scalar(
            db,
            "SELECT count(*) FROM pyrus_tasks "
            "WHERE encrypted_raw_payload IS NOT NULL OR normalized_payload IS NOT NULL",
        ),
        "task_details_encrypted": _scalar(
            db, "SELECT count(*) FROM pyrus_tasks WHERE encrypted_raw_payload IS NOT NULL"
        ),
        "task_details_plain": _scalar(
            db,
            "SELECT count(*) FROM pyrus_tasks "
            "WHERE encrypted_raw_payload IS NULL AND normalized_payload IS NOT NULL",
        ),
        "task_details_missing": _scalar(
            db,
            "SELECT count(*) FROM pyrus_tasks "
            "WHERE encrypted_raw_payload IS NULL AND normalized_payload IS NULL",
        ),
        "comments": _scalar(db, "SELECT count(*) FROM pyrus_comments"),
        "catalogs": _scalar(db, "SELECT count(*) FROM pyrus_catalogs"),
        "catalog_items": _scalar(db, "SELECT count(*) FROM pyrus_catalog_items"),
        "catalog_headers": _scalar(db, "SELECT count(*) FROM pyrus_catalog_headers"),
        "attachments_metadata": _scalar(db, "SELECT count(*) FROM documents"),
        "attachment_binaries": _scalar(
            db, "SELECT count(*) FROM documents WHERE download_status = 'READY'"
        ),
        "task_versions": _scalar(db, "SELECT count(*) FROM pyrus_task_versions"),
    }

    freshness = db.execute(
        text(
            """
            SELECT
              (SELECT max(finished_at) FROM sync_runs WHERE status = 'success') AS last_sync_success,
              (SELECT max(finished_at) FROM sync_runs WHERE status = 'failed') AS last_sync_failure,
              (SELECT max(last_seen_at) FROM pyrus_tasks) AS tasks_last_seen,
              (SELECT max(last_discovered_at) FROM pyrus_sources) AS sources_discovered
            """
        )
    ).mappings().one()

    def entry(
        name: str,
        *,
        local_count: int | None,
        status: str,
        note: str,
        remote_key: str | None = None,
        last_success: Any = None,
    ) -> dict[str, Any]:
        remote_count = remote.get(remote_key or name)
        coverage = None
        resolved = status
        if remote_count is not None and local_count is not None:
            coverage = round(100.0 * local_count / remote_count, 2) if remote_count else 100.0
            if local_count > remote_count:
                # Больше локального, чем удалённого: источники есть в Hub, но
                # API их уже не отдаёт. Покрытие тут неприменимо.
                resolved = LOCAL_EXCEEDS_REMOTE
                coverage = None
                note = (
                    note + f" В Hub {local_count} объектов, API отдаёт {remote_count}: "
                    f"{local_count - remote_count} перестали быть видимыми и их данные "
                    "больше не обновляются."
                )
            elif status == COVERED and coverage < 99.5:
                resolved = PARTIAL
        elif status == COVERED:
            # Удалённое число неизвестно — покрытие НЕ утверждается.
            resolved = UNKNOWN
            note = note + " Удалённое количество не проверялось живым вызовом."
        return {
            "endpoint": name,
            "remote_count": remote_count,
            "local_count": local_count,
            "coverage_pct": coverage,
            "status": resolved,
            "last_success": last_success,
            "last_error": None,
            "blocked_reason": None,
            "note": note,
        }

    items = [
        entry("forms", local_count=local["forms"], status=COVERED, remote_key="forms",
              note="GET /v4/forms.", last_success=freshness["sources_discovered"]),
        entry("lists", local_count=local["lists"], status=COVERED, remote_key="lists",
              note="GET /v4/lists.", last_success=freshness["sources_discovered"]),
        entry("form_registers", local_count=local["tasks"], status=COVERED, remote_key="tasks",
              note="GET /v4/forms/{id}/register с пагинацией по id_gt и дедупликацией.",
              last_success=freshness["last_sync_success"]),
        entry("task_details", local_count=local["task_details"], status=COVERED,
              remote_key="tasks",
              note=(
                  "GET /v4/tasks/{id} — сохранена каноническая карточка. "
                  "Для чувствительных источников полные значения доступны "
                  "только при включённом AES-хранилище; открытая проекция "
                  "может быть редактированной."
              ),
              last_success=freshness["tasks_last_seen"]),
        entry("comments", local_count=local["comments"], status=COVERED,
              note="Комментарии из карточки задачи.",
              last_success=freshness["last_sync_success"]),
        entry("catalogs", local_count=local["catalogs"], status=COVERED, remote_key="catalogs",
              note="GET /v4/catalogs.", last_success=freshness["sources_discovered"]),
        entry("catalog_items", local_count=local["catalog_items"], status=COVERED,
              note="Строки справочников.", last_success=freshness["sources_discovered"]),
        entry("catalog_headers", local_count=local["catalog_headers"], status=COVERED,
              note="Заголовки колонок справочников."),
        entry("attachments_metadata", local_count=local["attachments_metadata"], status=COVERED,
              note="Метаданные вложений из карточек задач."),
        entry("attachment_binaries", local_count=local["attachments_metadata"], status=PARTIAL,
              note=(
                  f"Скачано {local['attachment_binaries']} из "
                  f"{local['attachments_metadata']} — документный конвейер продолжает работу."
              )),
        entry("form_templates", local_count=local["forms"], status=COVERED, remote_key="forms",
              note="Шаблоны форм: структура полей, используется маппингом."),
        entry("workflow_steps", local_count=None, status=NOT_IMPLEMENTED,
              note="Шаги маршрута как отдельная сущность не синхронизируются; "
                   "текущий шаг задачи хранится в task_facts.pyrus_current_step."),
        entry("approvals", local_count=None, status=PARTIAL,
              note="Согласования доступны в карточке задачи, но не вынесены в "
                   "отдельную таблицу — согласующий по шагам не канонизирован."),
        entry("members", local_count=None, status=NOT_IMPLEMENTED,
              note="GET /v4/members не синхронизируется."),
        entry("roles", local_count=None, status=NOT_IMPLEMENTED,
              note="GET /v4/roles не синхронизируется."),
        entry("bots", local_count=None, status=NOT_IMPLEMENTED,
              note="Боты не синхронизируются."),
        entry("assignments_participants_subscribers", local_count=None, status=PARTIAL,
              note="Присутствуют внутри карточки задачи, отдельными сущностями не хранятся."),
        entry("knowledge_base", local_count=None, status=NOT_IMPLEMENTED,
              note="Публичного API Базы знаний Pyrus не обнаружено; статьи Hub ведёт сам."),
    ]

    blocked = []
    for form_id, reason in KNOWN_BLOCKED_FORMS.items():
        exists = _scalar(
            db, f"SELECT count(*) FROM pyrus_sources WHERE pyrus_source_id = '{form_id}'"
        )
        if not exists:
            blocked.append({
                "kind": "form",
                "id": form_id,
                "status": "BLOCKED_NO_PERMISSION",
                "reason": reason,
                "impact": "задачи формы не синхронизируются и не попадают в финансовые витрины",
            })

    counted = [
        i for i in items
        if i["coverage_pct"] is not None and i["status"] != LOCAL_EXCEEDS_REMOTE
    ]
    overall = round(sum(i["coverage_pct"] for i in counted) / len(counted), 2) if counted else None

    by_status: dict[str, int] = {}
    for i in items:
        by_status[i["status"]] = by_status.get(i["status"], 0) + 1

    return {
        "generated_at": now,
        "scope": "PYRUS_ONLY",
        "identity_note": (
            "Покрытие считается для ТЕКУЩЕЙ технической identity Pyrus. "
            "Секреты не выводятся."
        ),
        "items": items,
        "by_status": by_status,
        "measured_coverage_pct": overall,
        "measured_endpoints": len(counted),
        "total_endpoints": len(items),
        "blocked_sources": blocked,
        "freshness": dict(freshness),
        "task_detail_storage": {
            "any_payload": local["task_details"],
            "encrypted_raw_payload": local["task_details_encrypted"],
            "plain_or_redacted_normalized_payload": local["task_details_plain"],
            "missing_payload": local["task_details_missing"],
            "note": (
                "encrypted_raw_payload — полная зашифрованная карточка для "
                "confidential/restricted/highly_restricted; normalized_payload "
                "для internal содержит каноническое представление, а для "
                "чувствительных источников может быть редактированным."
            ),
        },
        "stale_source_warning": (
            "Статус LOCAL_EXCEEDS_REMOTE означает, что Hub хранит источники, которых "
            "API текущей identity больше не отдаёт. Их задачи остаются в базе, но "
            "перестали синхронизироваться — это НЕ полнота, а замороженные данные."
        ),
        "note": (
            "Позиции со статусом UNKNOWN означают, что удалённое количество не "
            "проверялось живым вызовом — они НЕ засчитываются как покрытие. "
            "NOT_IMPLEMENTED означает, что Hub этот endpoint не синхронизирует "
            "вовсе; это осознанный пробел, а не сбой. measured_coverage_pct "
            "считается только по позициям, где известны обе стороны."
        ),
    }
