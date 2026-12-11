"""GATE E.4D.1C.3, разделы 3/4/5: универсальный доступ к сырым полям Pyrus.

ЗАЧЕМ. До сих пор владелец мог получить только то, что кто-то заранее
разметил в field_mappings. Поле «Ставка» в кадровой форме существует в
Pyrus, лежит в синхронизированном payload — и было недоступно ровно
потому, что его каноническая роль не подтверждена. Это ставит телегу
впереди лошади: чтобы подтвердить семантику поля, на него сначала надо
посмотреть.

ЧТО ЗДЕСЬ. Один слой запроса по любому полю любой доступной владельцу
формы, с фильтрами по форме, источнику, задаче, датам, идентификатору и
имени поля. Непромаппированное поле возвращается наравне с промаппированным
— но с честным mapping_status=UNMAPPED и canonical_role=null.

ГРАНИЦА, КОТОРУЮ НЕЛЬЗЯ ПЕРЕХОДИТЬ. Доступность значения и его смысл —
разные вещи. «Ставка»=120000 доступна владельцу немедленно; окладом она
станет только после подтверждения семантики поля. Поэтому canonical_role
остаётся null, а reason_code называет причину: SEMANTICS_NOT_CONFIRMED.
Без этого разделения любое число из кадровой формы превратилось бы в
«оклад» одной неудачной формулировкой вопроса.

ОДИНАКОВЫЕ ИМЕНА В РАЗНЫХ ФОРМАХ. «Сумма» в форме оплаты счетов и «Сумма»
в форме штрафов — разные поля с разной семантикой. Молча складывать их
нельзя, поэтому у каждого значения есть стабильный ключ
<ИмяФормы>::<field_id>::<ИмяПоля>, а совпадение имён при разной семантике
помечается SEMANTIC_NAME_COLLISION.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.services import crypto
from app.services.canonical.pyrus_fields import PARSER_VERSION, flatten_task_fields

CONTRACT_VERSION = "gate_e4d1c3_raw_query_v1"

MAPPED = "MAPPED"
UNMAPPED = "UNMAPPED"
SEMANTICS_NOT_CONFIRMED = "SEMANTICS_NOT_CONFIRMED"
SEMANTIC_NAME_COLLISION = "SEMANTIC_NAME_COLLISION"
NO_RAW_PAYLOAD = "RAW_PAYLOAD_NOT_SYNCED"

#: Потолок задач на один запрос. Каждая задача — расшифровка payload;
#: без потолка один неудачный вопрос забрал бы весь пул воркеров.
MAX_TASKS = 5000
DEFAULT_TASKS = 500


@dataclass
class RawFilters:
    """Что именно спросили. Хранится целиком и возвращается в ответе."""

    form_ids: list[int] | None = None
    source_ids: list[int] | None = None
    task_ids: list[int] | None = None
    field_ids: list[str] | None = None
    field_names: list[str] | None = None
    field_types: list[str] | None = None
    created_from: datetime.date | None = None
    created_to: datetime.date | None = None
    modified_from: datetime.date | None = None
    modified_to: datetime.date | None = None
    include_archived: bool = False
    include_unmapped: bool = True
    include_empty: bool = False
    text_query: str | None = None
    limit: int = DEFAULT_TASKS

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in self.__dict__.items():
            out[k] = [str(x) for x in v] if isinstance(v, list) else (
                v.isoformat() if isinstance(v, datetime.date) else v
            )
        return out


@dataclass
class FieldMappingInfo:
    """Как поле размечено — и размечено ли вообще."""

    canonical_role: str | None = None
    mapping_status: str = UNMAPPED
    mapping_version: str | None = None
    review_status: str | None = None
    reason_code: str | None = SEMANTICS_NOT_CONFIRMED


def load_mapping_index(db: Session) -> dict[tuple[int, str], FieldMappingInfo]:
    """(source_id, field_id) -> разметка. Одним запросом на весь ответ."""
    index: dict[tuple[int, str], FieldMappingInfo] = {}
    for r in db.execute(text(
        "SELECT source_id, pyrus_field_id, canonical_field, mapping_version, "
        "review_status FROM field_mappings"
    )).mappings():
        index[(int(r["source_id"]), str(r["pyrus_field_id"]))] = FieldMappingInfo(
            canonical_role=r["canonical_field"],
            mapping_status=MAPPED,
            mapping_version=str(r["mapping_version"]),
            review_status=r["review_status"],
            reason_code=None,
        )
    return index


def stable_field_key(form_name: str | None, field_id: Any, field_name: str | None) -> str:
    """Ключ, устойчивый к совпадению имён между формами."""
    return f"{form_name or '?'}::{field_id}::{field_name or '?'}"


@dataclass
class RawFieldRow:
    """Одна строка ответа: задача + поле."""

    task_id: int
    form_id: int | None
    source_id: int | None
    source_name: str | None
    field_id: str
    field_name: str | None
    field_type: str | None
    field_key: str
    raw_value: Any
    normalized_typed_value: Any
    value_items: list[dict[str, Any]]
    catalog_item_id: Any
    person_id: Any
    source_path: str
    created_at: str | None
    modified_at: str | None
    closed_at: str | None
    archived: bool
    mapping_status: str
    canonical_role: str | None
    mapping_version: str | None
    reason_code: str | None
    parser_version: str = PARSER_VERSION
    provenance: str = ""

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def _iso(v: Any) -> str | None:
    return v.isoformat() if isinstance(v, datetime.datetime | datetime.date) else None


def _first_of(items: list[dict[str, Any]], *keys: str) -> Any:
    for it in items or []:
        if not isinstance(it, dict):
            continue
        for k in keys:
            if it.get(k) is not None:
                return it[k]
    return None


def _matches(spec_value: Any, wanted: list[str] | None) -> bool:
    if not wanted:
        return True
    s = str(spec_value or "").strip().lower()
    return any(s == str(w).strip().lower() for w in wanted)


def query_raw_fields(
    db: Session,
    filters: RawFilters,
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Возвращает строки «задача + поле» по заданным фильтрам."""
    settings = settings or get_settings()
    limit = max(1, min(int(filters.limit or DEFAULT_TASKS), MAX_TASKS))

    where: list[str] = []
    params: dict[str, Any] = {"limit": limit}
    if filters.form_ids:
        where.append("t.form_id = ANY(:form_ids)")
        params["form_ids"] = [int(x) for x in filters.form_ids]
    if filters.source_ids:
        where.append("ts.source_id = ANY(:source_ids)")
        params["source_ids"] = [int(x) for x in filters.source_ids]
    if filters.task_ids:
        where.append("t.pyrus_task_id = ANY(:task_ids)")
        params["task_ids"] = [int(x) for x in filters.task_ids]
    if filters.created_from:
        where.append("t.create_date >= :created_from")
        params["created_from"] = filters.created_from
    if filters.created_to:
        where.append("t.create_date < :created_to")
        params["created_to"] = filters.created_to + datetime.timedelta(days=1)
    if filters.modified_from:
        where.append("t.last_modified_date >= :modified_from")
        params["modified_from"] = filters.modified_from
    if filters.modified_to:
        where.append("t.last_modified_date < :modified_to")
        params["modified_to"] = filters.modified_to + datetime.timedelta(days=1)
    if not filters.include_archived:
        where.append("coalesce(t.is_archived, false) = false")

    sql = """
        SELECT DISTINCT ON (t.id)
               t.id AS pk, t.pyrus_task_id, t.form_id, t.create_date,
               t.last_modified_date, t.close_date, t.is_archived,
               t.encrypted_raw_payload, t.normalized_payload,
               ts.source_id, s.name AS source_name
        FROM pyrus_tasks t
        LEFT JOIN pyrus_task_sources ts ON ts.task_id = t.id
        LEFT JOIN pyrus_sources s ON s.id = ts.source_id
    """
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY t.id, ts.id LIMIT :limit"

    tasks = db.execute(text(sql), params).mappings().all()
    mapping_index = load_mapping_index(db)

    rows: list[RawFieldRow] = []
    tasks_without_payload = 0
    by_name: dict[str, set[str]] = {}

    for t in tasks:
        payload: dict[str, Any] | None = None
        if t["encrypted_raw_payload"] is not None:
            payload = crypto.decrypt_payload(t["encrypted_raw_payload"], settings)
        elif t["normalized_payload"]:
            payload = t["normalized_payload"]
        if not payload:
            tasks_without_payload += 1
            continue

        for p in flatten_task_fields(payload.get("fields") or []):
            if p.is_group:
                continue
            if not _matches(p.field_id, filters.field_ids):
                continue
            if not _matches(p.field_name, filters.field_names):
                continue
            if not _matches(p.field_type, filters.field_types):
                continue
            empty = p.raw_value in (None, "", [], {})
            if empty and not filters.include_empty:
                continue

            key = (int(t["source_id"]), str(p.field_id)) if t["source_id"] else None
            info = mapping_index.get(key) if key else None
            info = info or FieldMappingInfo()
            if info.mapping_status == UNMAPPED and not filters.include_unmapped:
                continue

            if filters.text_query:
                haystack = " ".join(str(x) for x in (
                    p.field_name, p.raw_value, p.normalized_value) if x is not None).lower()
                if filters.text_query.strip().lower() not in haystack:
                    continue

            items = list(p.value_items or [])
            name_key = str(p.field_name or "").strip().lower()
            if name_key:
                by_name.setdefault(name_key, set()).add(
                    stable_field_key(t["source_name"], p.field_id, p.field_name)
                )

            rows.append(RawFieldRow(
                task_id=int(t["pyrus_task_id"]),
                form_id=t["form_id"],
                source_id=t["source_id"],
                source_name=t["source_name"],
                field_id=str(p.field_id),
                field_name=p.field_name,
                field_type=p.field_type,
                field_key=stable_field_key(t["source_name"], p.field_id, p.field_name),
                raw_value=p.raw_value,
                normalized_typed_value=p.normalized_value,
                value_items=items,
                catalog_item_id=_first_of(items, "item_id", "catalog_item_id"),
                person_id=_first_of(items, "person_id", "id") if p.field_type in
                ("person", "author", "person_responsible") else None,
                source_path=p.source_path,
                created_at=_iso(t["create_date"]),
                modified_at=_iso(t["last_modified_date"]),
                closed_at=_iso(t["close_date"]),
                archived=bool(t["is_archived"]),
                mapping_status=info.mapping_status,
                canonical_role=info.canonical_role,
                mapping_version=info.mapping_version,
                reason_code=info.reason_code,
                provenance=f"pyrus_task:{t['pyrus_task_id']}#field:{p.field_id}",
            ))

    collisions = [
        {"field_name": name, "distinct_field_keys": sorted(keys),
         "reason_code": SEMANTIC_NAME_COLLISION,
         "detail": ("одно имя поля встречается в разных формах; "
                    "значения не следует объединять без подтверждения семантики")}
        for name, keys in sorted(by_name.items()) if len(keys) > 1
    ]

    mapped = sum(1 for r in rows if r.mapping_status == MAPPED)
    return {
        "contract_version": CONTRACT_VERSION,
        "parser_version": PARSER_VERSION,
        "as_of": datetime.datetime.now(datetime.UTC).isoformat(),
        "filters_applied": filters.as_dict(),
        "tasks_scanned": len(tasks),
        "tasks_without_raw_payload": tasks_without_payload,
        "tasks_without_raw_payload_reason": NO_RAW_PAYLOAD if tasks_without_payload else None,
        "row_count": len(rows),
        "mapped_field_rows": mapped,
        "unmapped_field_rows": len(rows) - mapped,
        "semantic_name_collisions": collisions,
        "limit_applied": limit,
        "truncated": len(tasks) >= limit,
        "rows": [r.as_dict() for r in rows],
    }


# --- раздел 4: динамическая схема формы ------------------------------------


def describe_form(db: Session, form_id: int) -> dict[str, Any]:
    """Полный состав полей формы из сохранённого снимка шаблона."""
    snap = db.execute(text(
        "SELECT form_id, form_name, template_hash, snapshot_version, field_count, "
        "snapshot_json, captured_at, last_verified_at, source_id "
        "FROM form_schema_snapshots WHERE form_id = :f"
    ), {"f": str(form_id)}).mappings().first()
    if snap is None:
        return {
            "form_id": form_id, "status": "FORM_SNAPSHOT_NOT_CAPTURED",
            "detail": ("снимок шаблона этой формы ещё не снят; сверка шаблонов "
                       "идёт плановой задачей раз в 6 часов"),
        }

    data = snap["snapshot_json"] or {}
    fields = data.get("fields") or {}
    source_row = db.execute(text(
        "SELECT id, name, governance_status, sensitivity, raw_sync_enabled, "
        "owner_access_enabled, default_metrics_included "
        "FROM pyrus_sources WHERE pyrus_source_id = :f AND source_type = 'FORM'"
    ), {"f": str(form_id)}).mappings().first()

    mapped: dict[str, dict[str, Any]] = {}
    if source_row is not None:
        for m in db.execute(text(
            "SELECT pyrus_field_id, canonical_field, review_status, mapping_version "
            "FROM field_mappings WHERE source_id = :s"
        ), {"s": source_row["id"]}).mappings():
            mapped[str(m["pyrus_field_id"])] = dict(m)

    out_fields = []
    for fid, spec in sorted(fields.items(), key=lambda kv: str(kv[0])):
        # Имя отличается от m выше намеренно: там RowMapping из запроса,
        # здесь — уже разобранный словарь или его отсутствие.
        fm: dict[str, Any] = mapped.get(str(fid)) or {}
        out_fields.append({
            "field_id": fid,
            "field_name": spec.get("name"),
            "field_type": spec.get("type"),
            "path": spec.get("path"),
            "catalog_reference": spec.get("catalog_id"),
            "is_person_reference": spec.get("type") in
            ("person", "author", "person_responsible"),
            "is_file": spec.get("type") == "file",
            "is_table": spec.get("type") == "table",
            "field_key": stable_field_key(snap["form_name"], fid, spec.get("name")),
            "mapping_status": MAPPED if fm else UNMAPPED,
            "canonical_role": fm.get("canonical_field"),
            "mapping_review_status": fm.get("review_status"),
            "reason_code": None if fm else SEMANTICS_NOT_CONFIRMED,
        })

    drift = db.execute(text(
        "SELECT drift_class, count(*) AS n FROM schema_drift_events "
        "WHERE form_id = :f AND review_status = 'open' GROUP BY 1"
    ), {"f": str(form_id)}).mappings().all()

    total = len(out_fields)
    mapped_count = sum(1 for f in out_fields if f["mapping_status"] == MAPPED)
    return {
        "form_id": form_id,
        "form_name": snap["form_name"],
        "source_id": snap["source_id"],
        "template_hash": snap["template_hash"],
        "snapshot_version": snap["snapshot_version"],
        "captured_at": _iso(snap["captured_at"]),
        "last_verified_at": _iso(snap["last_verified_at"]),
        "field_count": total,
        "mapped_field_count": mapped_count,
        "unmapped_field_count": total - mapped_count,
        "mapping_coverage_percent": round(100.0 * mapped_count / total, 2) if total else 0.0,
        "route_steps": data.get("steps") or [],
        "governance": dict(source_row) if source_row else None,
        "schema_drift_open": {r["drift_class"]: r["n"] for r in drift},
        "fields": out_fields,
    }


def find_name_collisions(db: Session, field_name: str) -> dict[str, Any]:
    """Где ещё встречается это имя поля — и одно ли это по смыслу."""
    rows = db.execute(text(
        "SELECT form_id, form_name, snapshot_json FROM form_schema_snapshots"
    )).mappings().all()
    wanted = field_name.strip().lower()
    hits = []
    for r in rows:
        for fid, spec in ((r["snapshot_json"] or {}).get("fields") or {}).items():
            if str(spec.get("name") or "").strip().lower() == wanted:
                hits.append({
                    "form_id": r["form_id"], "form_name": r["form_name"],
                    "field_id": fid, "field_type": spec.get("type"),
                    "field_key": stable_field_key(r["form_name"], fid, spec.get("name")),
                })
    return {
        "field_name": field_name,
        "occurrences": len(hits),
        "distinct_forms": len({h["form_id"] for h in hits}),
        "distinct_types": sorted({str(h["field_type"]) for h in hits}),
        "status": SEMANTIC_NAME_COLLISION if len({h["form_id"] for h in hits}) > 1 else "UNIQUE",
        "detail": ("одно имя в разных формах может означать разное; "
                   "объединять значения без подтверждения семантики нельзя")
        if len({h["form_id"] for h in hits}) > 1 else None,
        "matches": hits,
    }
