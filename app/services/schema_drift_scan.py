"""GATE E.4D.1C.2, разделы 5/6: живой обход шаблонов Pyrus и запись дрейфа.

Только чтение: GET /forms и GET /forms/{id}. Ни задачи, ни формы, ни
маршруты, ни справочники не изменяются.

ПОЧЕМУ СНАЧАЛА СПИСОК, ПОТОМ ШАБЛОНЫ. Список форм отвечает на вопрос
«что вообще видно этой учётной записи», шаблон — «как форма устроена».
Их нельзя смешивать: форма, пропавшая из списка, и форма, шаблон которой
не читается, — разные события. Первое означает потерю видимости или
удаление, второе может быть и временной ошибкой доступа, и её нельзя
записывать как исчезновение формы.
"""

from __future__ import annotations

import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clients.pyrus import PyrusClient
from app.core.config import Settings
from app.core.logging import get_logger
from app.db.enums import SourceType
from app.db.models.audit import AuditLog
from app.db.models.schema_drift import FormSchemaSnapshot, SchemaDriftEvent
from app.db.models.source import PyrusSource
from app.services import schema_drift as drift

logger = get_logger(__name__)

#: Классы, ради которых заводится событие. UNCHANGED не пишется: он
#: превратил бы таблицу событий в журнал опросов и утопил бы в себе
#: настоящие расхождения.
PERSISTED_CLASSES = frozenset(
    c for c in drift.ALL_DRIFT_CLASSES
    if c not in (drift.UNCHANGED, drift.BASELINE_CAPTURED)
)

TEMPLATE_READ_FAILED = "TEMPLATE_READ_FAILED"


def _now() -> datetime.datetime:
    return datetime.datetime.now(tz=datetime.UTC)


def _load_snapshot(db: Session, form_id: str) -> drift.FormSnapshot | None:
    row = db.execute(
        select(FormSchemaSnapshot).where(FormSchemaSnapshot.form_id == form_id)
    ).scalar_one_or_none()
    if row is None:
        return None
    data = row.snapshot_json or {}
    snap = drift.FormSnapshot(
        form_id=str(data.get("form_id", form_id)),
        name=data.get("name"),
        snapshot_version=str(data.get("snapshot_version", "")),
    )
    for fid, spec in (data.get("fields") or {}).items():
        snap.fields[str(fid)] = drift.FieldSpec(
            field_id=str(spec.get("field_id", fid)),
            name=spec.get("name"),
            type=spec.get("type"),
            path=str(spec.get("path", "")),
            catalog_id=spec.get("catalog_id"),
        )
    snap.steps = tuple(tuple(s) for s in (data.get("steps") or []))
    return snap


def _store_snapshot(
    db: Session, snap: drift.FormSnapshot, *, source_id: int | None, now: datetime.datetime
) -> None:
    row = db.execute(
        select(FormSchemaSnapshot).where(FormSchemaSnapshot.form_id == snap.form_id)
    ).scalar_one_or_none()
    payload = snap.as_dict()
    if row is None:
        db.add(FormSchemaSnapshot(
            form_id=snap.form_id, source_id=source_id, form_name=snap.name,
            template_hash=snap.template_hash(),
            snapshot_version=snap.snapshot_version,
            field_count=len(snap.fields), snapshot_json=payload,
            captured_at=now, last_verified_at=now,
        ))
        return
    row.last_verified_at = now
    new_hash = snap.template_hash()
    if row.template_hash == new_hash:
        # Структура та же — перезаписывать снимок незачем, но подтверждение
        # свежести важно: «не менялось» и «давно не смотрели» — разное.
        return
    row.source_id = source_id if source_id is not None else row.source_id
    row.form_name = snap.name
    row.template_hash = new_hash
    row.snapshot_version = snap.snapshot_version
    row.field_count = len(snap.fields)
    row.snapshot_json = payload
    row.captured_at = now


def _record_events(
    db: Session, events: list[drift.DriftEvent], *, source_id: int | None,
    now: datetime.datetime,
) -> int:
    written = 0
    for e in events:
        if e.drift_class not in PERSISTED_CLASSES:
            continue
        # Повтор того же расхождения не плодит строки: пока событие не
        # разобрано, оно одно.
        existing = db.execute(
            select(SchemaDriftEvent).where(
                SchemaDriftEvent.form_id == e.form_id,
                SchemaDriftEvent.drift_class == e.drift_class,
                SchemaDriftEvent.field_id.is_(e.field_id) if e.field_id is None
                else SchemaDriftEvent.field_id == e.field_id,
                SchemaDriftEvent.review_status == "open",
            )
        ).scalar_one_or_none()
        if existing is not None:
            existing.after_json = e.after
            existing.reason = e.reason
            existing.detected_at = now
            continue
        db.add(SchemaDriftEvent(
            form_id=e.form_id, source_id=source_id, drift_class=e.drift_class,
            field_id=e.field_id, field_name=e.field_name,
            before_json=e.before, after_json=e.after, reason=e.reason,
            detected_at=now, review_status="open", mapping_validated=False,
        ))
        written += 1
    return written


async def scan_schema_drift(
    db: Session,
    *,
    actor: str = "scheduler",
    settings: Settings | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Сверяет живые шаблоны форм с сохранёнными снимками."""
    now = _now()
    counts: dict[str, int] = {}
    read_failures: list[dict[str, Any]] = []
    events_written = 0

    sources = db.execute(
        select(PyrusSource).where(PyrusSource.source_type == SourceType.FORM)
    ).scalars().all()
    source_by_form = {str(s.pyrus_source_id): s for s in sources}

    async with PyrusClient(settings) as client:
        forms_response = await client.get_forms()
        live_forms = forms_response.get("forms", []) or []
        live_ids = {str(f["id"]) for f in live_forms if f.get("id") is not None}

        targets = sorted(live_ids)
        if limit is not None:
            targets = targets[:limit]

        for form_id in targets:
            try:
                template = await client.get_form(int(form_id))
            except Exception as exc:  # доступ, сеть, лимиты — не «форма исчезла»
                read_failures.append({
                    "form_id": form_id, "error": type(exc).__name__,
                })
                counts[TEMPLATE_READ_FAILED] = counts.get(TEMPLATE_READ_FAILED, 0) + 1
                continue

            live = drift.snapshot_form(template)
            stored = _load_snapshot(db, form_id)
            events = drift.classify_drift(
                stored, live, known_source=form_id in source_by_form
            )
            for k, v in drift.summarize(events).items():
                counts[k] = counts.get(k, 0) + v
            src = source_by_form.get(form_id)
            events_written += _record_events(
                db, events, source_id=src.id if src else None, now=now
            )
            _store_snapshot(db, live, source_id=src.id if src else None, now=now)

    # Формы, известные Hub, но отсутствующие в живом списке.
    #
    # Сравнивать надо и со снимками, и с самими источниками: источник,
    # заведённый до появления снимков, иначе выпал бы из проверки — а это
    # ровно те 39 форм, чья синхронизация падает по отказу доступа.
    # «Не видна» здесь означает и потерю доступа, и удаление: различить их
    # снаружи нельзя, и выдавать одно за другое было бы домыслом.
    known_snapshots = set(db.execute(select(FormSchemaSnapshot.form_id)).scalars().all())
    known_sources = set(source_by_form)
    invisible = sorted((known_snapshots | known_sources) - live_ids)
    for form_id in invisible:
        stored = _load_snapshot(db, form_id)
        if stored is None:
            src = source_by_form.get(form_id)
            stored = drift.FormSnapshot(
                form_id=form_id, name=src.name if src else None
            )
        events = drift.classify_drift(stored, None)
        for k, v in drift.summarize(events).items():
            counts[k] = counts.get(k, 0) + v
        src = source_by_form.get(form_id)
        events_written += _record_events(
            db, events, source_id=src.id if src else None, now=now
        )

    result = {
        "scanned_at": now.isoformat(),
        "live_form_count": len(live_ids),
        "templates_read": len(targets) - len(read_failures),
        "template_read_failures": len(read_failures),
        "hub_form_source_count": len(source_by_form),
        "live_not_in_hub": len(live_ids - set(source_by_form)),
        "hub_not_live": len(invisible),
        "drift_counts": counts,
        "events_written": events_written,
        "snapshot_version": drift.SNAPSHOT_VERSION,
    }
    db.add(AuditLog(
        actor=actor, action="schema_drift_scan", entity_type="pyrus_source",
        entity_id=None, details_json=result, created_at=now,
    ))
    db.commit()
    logger.info("schema_drift_scan_done", **{
        k: v for k, v in result.items() if k != "drift_counts"
    })
    return result


def open_drift_summary(db: Session) -> dict[str, Any]:
    """Сводка неразобранных событий — для мониторинга и отчётов."""
    rows = db.execute(
        select(SchemaDriftEvent.drift_class, SchemaDriftEvent.form_id)
        .where(SchemaDriftEvent.review_status == "open")
    ).all()
    by_class: dict[str, int] = {}
    forms: set[str] = set()
    for drift_class, form_id in rows:
        by_class[drift_class] = by_class.get(drift_class, 0) + 1
        forms.add(form_id)
    breaking = sum(v for k, v in by_class.items() if k in drift.BREAKING_DRIFT)
    return {
        "open_events_total": len(rows),
        "open_by_class": by_class,
        "forms_affected": len(forms),
        "breaking_open": breaking,
        "needs_mapping_review": sum(
            v for k, v in by_class.items() if k in drift.NEEDS_MAPPING_REVIEW
        ),
    }
