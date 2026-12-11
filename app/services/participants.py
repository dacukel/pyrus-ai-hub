"""Массовый поиск участия сотрудников в задачах за период.

Зачем отдельный сервис, а не расширение поиска задач: существующий
search_tasks фильтрует по инициатору и ответственному — двум ролям из
одиннадцати. Вопрос «в скольких задачах сотрудник вообще участвовал»
по нему отвечался нулём, и этот ноль читался как «не участвовал», хотя
данные об участии в базе есть с самого начала (pyrus_comments.author_ref
заполнен у 100% событий).

Два решения, которые стоит держать в голове при чтении:

1. Период фильтруется по дате СОБЫТИЯ, а не по дате создания задачи.
   Задача, созданная в марте и согласованная в сентябре, обязана попасть
   в сентябрьскую выборку — иначе отчёт о работе за неделю пропускает
   ровно то, чем человек занимался.

2. Агрегаты считаются по всему совпадению, а не по странице. Страница
   ограничивает только список задач. Иначе «найдено 50» при limit=50
   читалось бы как полный ответ, будучи обрезком.
"""

from __future__ import annotations

import datetime
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.services.canonical.date_contract import OWNER_TZ

# Типы событий Pyrus, которые Hub различает в pyrus_comments, плюс
# синтетическое task_created — оно берётся не из журнала событий, а из
# автора задачи, потому что Pyrus не присылает создание отдельным
# событием.
COMMENT_EVENT_TYPES: tuple[str, ...] = (
    "approval",
    "comment",
    "field_update",
    "closed",
    "subscribers_added",
    "system_event",
    "reassignment",
    "decision_revoked",
    "returned_to_step",
    "list_added",
)
TASK_CREATED = "task_created"
ALL_EVENT_TYPES: tuple[str, ...] = COMMENT_EVENT_TYPES + (TASK_CREATED,)

# Человекочитаемые названия — ChatGPT отдаёт их пользователю как есть.
EVENT_TYPE_LABELS: dict[str, str] = {
    "approval": "согласование/ознакомление",
    "comment": "комментарий",
    "field_update": "изменение поля",
    "closed": "закрытие задачи",
    "subscribers_added": "изменение подписчиков",
    "system_event": "системное событие",
    "reassignment": "переназначение",
    "decision_revoked": "отзыв решения",
    "returned_to_step": "возврат на шаг",
    "list_added": "добавление в список",
    TASK_CREATED: "создание задачи",
}

MAX_LIMIT = 500


class ParticipantQueryError(ValueError):
    """Запрос нельзя выполнить честно — лучше отказать, чем вернуть пустоту."""


def _resolve_window(
    date_from: str | None, date_to: str | None
) -> tuple[datetime.datetime | None, datetime.datetime | None]:
    """Даты-строки -> tz-aware границы по Москве, обе включительно."""
    lo = hi = None
    if date_from:
        d = datetime.date.fromisoformat(str(date_from)[:10])
        lo = datetime.datetime.combine(d, datetime.time.min, tzinfo=OWNER_TZ)
    if date_to:
        d = datetime.date.fromisoformat(str(date_to)[:10])
        hi = datetime.datetime.combine(
            d, datetime.time(23, 59, 59, 999999), tzinfo=OWNER_TZ
        )
    if lo and hi and lo > hi:
        raise ParticipantQueryError("event_date_from позже event_date_to")
    return lo, hi


def resolve_participants(db: Session, queries: list[str]) -> dict[str, Any]:
    """Строки запроса -> идентификаторы Pyrus.

    Источник истины — авторы реальных событий (pyrus_comments.author_ref)
    и авторы задач. Справочник сотрудников тут сознательно не
    используется: искать нужно среди тех, кто реально что-то делал, иначе
    опечатка в фамилии молча даст пустой ответ вместо «не нашёл такого».
    """
    sql = text(
        """
        WITH actors AS (
            SELECT DISTINCT
                (author_ref->>'id')::bigint       AS uid,
                author_ref->>'email'              AS email,
                author_ref->>'first_name'         AS first_name,
                author_ref->>'last_name'          AS last_name,
                NULL::text                    AS full_name
            FROM pyrus_comments
            WHERE author_ref ? 'id'
            UNION
            -- author_name у задачи — уже СОБРАННОЕ "Фамилия Имя". Раньше оно
            -- подставлялось в last_name, и склейка могла дублировать фамилию
            -- в имени участника.
            -- Поэтому хранится отдельной колонкой и служит только запасным
            -- вариантом, когда сотрудник ни разу не оставил события.
            SELECT DISTINCT author_id, NULL, NULL, NULL, author_name
            -- 0 — метка "проверено, автора нет", поставленная backfill,
            -- а не реальный сотрудник: иначе он всплыл бы в справочнике.
            FROM pyrus_tasks WHERE author_id IS NOT NULL AND author_id > 0
        )
        SELECT uid,
               max(email)      AS email,
               max(first_name) AS first_name,
               max(last_name)  AS last_name,
               max(full_name)  AS full_name
        FROM actors
        WHERE uid IS NOT NULL
        GROUP BY uid
        """
    )
    rows = db.execute(sql).mappings().all()

    resolved: list[dict[str, Any]] = []
    unresolved: list[str] = []
    seen_ids: set[int] = set()

    for raw in queries:
        q = str(raw).strip()
        if not q:
            continue
        low = q.casefold()
        hits: list[dict[str, Any]] = []
        for r in rows:
            uid = r["uid"]
            email = (r["email"] or "").casefold()
            first = (r["first_name"] or "").strip()
            last = (r["last_name"] or "").strip()
            whole = (r["full_name"] or "").strip()
            full_a = f"{last} {first}".strip().casefold() or whole.casefold()
            full_b = f"{first} {last}".strip().casefold() or whole.casefold()
            if q.isdigit() and int(q) == uid:
                hits = [dict(r)]
                break
            if email and email == low:
                hits = [dict(r)]
                break
            if low and (low in full_a or low in full_b):
                hits.append(dict(r))
        if not hits:
            unresolved.append(q)
            continue
        for h in hits:
            if h["uid"] in seen_ids:
                continue
            seen_ids.add(h["uid"])
            resolved.append(
                {
                    "query": q,
                    "participant_id": h["uid"],
                    "participant_name": (
                        f"{(h['last_name'] or '').strip()} "
                        f"{(h['first_name'] or '').strip()}"
                    ).strip()
                    or (h["full_name"] or "").strip()
                    or (h["email"] or str(h["uid"])),
                    "email": h["email"] or None,
                }
            )
    return {"resolved": resolved, "unresolved": unresolved}


_EVENTS_CTE = """
WITH ids AS (SELECT unnest(CAST(:uids AS bigint[])) AS uid),
events AS (
    SELECT c.task_id            AS task_pk,
           (c.author_ref->>'id')::bigint AS uid,
           c.event_type         AS event_type,
           c.create_date        AS event_at,
           c.event_detail       AS detail,
           c.pyrus_comment_id   AS event_ref
    FROM pyrus_comments c
    JOIN ids ON ids.uid = (c.author_ref->>'id')::bigint
    UNION ALL
    SELECT t.id, t.author_id, 'task_created', t.create_date, NULL::jsonb, NULL::bigint
    FROM pyrus_tasks t
    JOIN ids ON ids.uid = t.author_id
    WHERE t.create_date IS NOT NULL
),
filtered AS (
    SELECT e.*, t.pyrus_task_id, t.form_id, t.create_date AS task_created_at,
           t.current_step, t.is_archived, t.close_date
    FROM events e
    JOIN pyrus_tasks t ON t.id = e.task_pk
    WHERE (:lo IS NULL OR e.event_at >= :lo)
      AND (:hi IS NULL OR e.event_at <= :hi)
      AND (:use_types IS FALSE OR e.event_type IN :etypes)
      AND (:use_forms IS FALSE OR t.form_id IN :forms)
      AND (:include_archived IS TRUE OR t.is_archived IS NOT TRUE)
)
"""


def _bind(stmt: Any, *, use_types: bool, use_forms: bool) -> Any:
    """Оба списочных параметра связываются ВСЕГДА.

    Условная привязка выглядела экономной, но ломалась: SQL содержит
    "IN :etypes" безусловно, и при выключенном фильтре SQLAlchemy считала
    параметр скалярным, а получала список. Выключение фильтра делает
    флаг use_types в самом запросе, а не отсутствие привязки.
    """
    del use_types, use_forms
    return stmt.bindparams(
        bindparam("etypes", expanding=True),
        bindparam("forms", expanding=True),
    )


def search_participant_activity(
    db: Session,
    *,
    participants: list[str],
    event_date_from: str | None = None,
    event_date_to: str | None = None,
    event_types: list[str] | None = None,
    source_ids: list[int] | None = None,
    form_ids: list[int] | None = None,
    include_archived: bool = False,
    limit: int = 100,
    offset: int = 0,
    settings: Settings | None = None,
) -> dict[str, Any]:
    settings = settings or get_settings()
    if not participants:
        raise ParticipantQueryError("не указан ни один участник")
    limit = max(1, min(int(limit), MAX_LIMIT))
    offset = max(0, int(offset))
    lo, hi = _resolve_window(event_date_from, event_date_to)

    who = resolve_participants(db, list(participants))
    if not who["resolved"]:
        return {
            "matched_unique_tasks": 0,
            "tasks": [],
            "participants_resolved": [],
            "participants_unresolved": who["unresolved"],
            "by_participant": {},
            "intersection_tasks": [],
            "by_form": [],
            "by_event_type": [],
            "pagination": {
                "limit": limit, "offset": offset, "returned": 0,
                "total_tasks": 0, "complete": True,
            },
            "coverage": _coverage(db, lo, hi, settings),
            "note": (
                "Ни одного из указанных участников не нашлось среди авторов "
                "событий. Это не значит «не участвовал» — это значит, что "
                "такого сотрудника Hub в событиях не видел."
            ),
        }

    uids = [r["participant_id"] for r in who["resolved"]]
    names = {r["participant_id"]: r["participant_name"] for r in who["resolved"]}

    # form_ids задаются либо напрямую, либо через внутренние source_id.
    forms: list[int] = [int(f) for f in (form_ids or [])]
    if source_ids:
        rows = db.execute(
            text(
                "SELECT pyrus_source_id FROM pyrus_sources "
                "WHERE id IN :sids AND source_type='FORM'"
            ).bindparams(bindparam("sids", expanding=True)),
            {"sids": [int(s) for s in source_ids]},
        ).scalars().all()
        forms.extend(int(r) for r in rows if str(r).isdigit())
    forms = sorted(set(forms))

    etypes = [t for t in (event_types or []) if t in ALL_EVENT_TYPES]
    if event_types and not etypes:
        raise ParticipantQueryError(
            "event_types не содержит ни одного известного типа; известны: "
            + ", ".join(ALL_EVENT_TYPES)
        )

    params: dict[str, Any] = {
        "uids": uids, "lo": lo, "hi": hi,
        "use_types": bool(etypes), "etypes": etypes or [""],
        "use_forms": bool(forms), "forms": forms or [0],
        "include_archived": bool(include_archived),
    }
    kw = {"use_types": bool(etypes), "use_forms": bool(forms)}

    # --- агрегаты: по всему совпадению, НЕ по странице -----------------
    totals = db.execute(
        _bind(text(_EVENTS_CTE + """
        SELECT count(DISTINCT task_pk) AS unique_tasks,
               count(*)                AS total_events
        FROM filtered"""), **kw),
        params,
    ).mappings().one()

    per_participant = db.execute(
        _bind(text(_EVENTS_CTE + """
        SELECT uid, count(DISTINCT task_pk) AS tasks, count(*) AS events
        FROM filtered GROUP BY uid"""), **kw),
        params,
    ).mappings().all()

    by_type = db.execute(
        _bind(text(_EVENTS_CTE + """
        SELECT event_type, count(DISTINCT task_pk) AS tasks, count(*) AS events
        FROM filtered GROUP BY event_type ORDER BY events DESC"""), **kw),
        params,
    ).mappings().all()

    by_form = db.execute(
        _bind(text(_EVENTS_CTE + """
        SELECT f.form_id,
               coalesce(max(s.name), '(источник не в каталоге)') AS source_name,
               max(s.id) AS source_id,
               count(DISTINCT f.task_pk) AS tasks,
               count(*) AS events
        FROM filtered f
        LEFT JOIN pyrus_sources s
               ON s.pyrus_source_id::bigint = f.form_id AND s.source_type='FORM'
        GROUP BY f.form_id ORDER BY tasks DESC"""), **kw),
        params,
    ).mappings().all()

    intersection = db.execute(
        _bind(text(_EVENTS_CTE + """
        SELECT pyrus_task_id, count(DISTINCT uid) AS participants
        FROM filtered GROUP BY pyrus_task_id
        HAVING count(DISTINCT uid) > 1
        ORDER BY participants DESC, pyrus_task_id"""), **kw),
        params,
    ).mappings().all()

    # --- страница задач ------------------------------------------------
    page = db.execute(
        _bind(text(_EVENTS_CTE + """
        SELECT task_pk, pyrus_task_id, max(event_at) AS last_event_at
        FROM filtered GROUP BY task_pk, pyrus_task_id
        ORDER BY max(event_at) DESC, pyrus_task_id DESC
        LIMIT :lim OFFSET :off"""), **kw),
        {**params, "lim": limit, "off": offset},
    ).mappings().all()
    page_pks = [r["task_pk"] for r in page]

    tasks: list[dict[str, Any]] = []
    if page_pks:
        detail = db.execute(
            _bind(text(_EVENTS_CTE + """
            SELECT f.task_pk, f.pyrus_task_id, f.form_id, f.task_created_at,
                   f.current_step, f.is_archived, f.close_date,
                   f.uid, f.event_type, f.event_at, f.detail, f.event_ref,
                   s.name AS source_name, s.id AS source_id,
                   t.normalized_payload->>'text' AS task_text
            FROM filtered f
            JOIN pyrus_tasks t ON t.id = f.task_pk
            LEFT JOIN pyrus_sources s
                   ON s.pyrus_source_id::bigint = f.form_id AND s.source_type='FORM'
            WHERE f.task_pk IN :pks
            ORDER BY f.pyrus_task_id, f.event_at"""),
                  **kw).bindparams(bindparam("pks", expanding=True)),
            {**params, "pks": page_pks},
        ).mappings().all()

        grouped: dict[int, dict[str, Any]] = {}
        for r in detail:
            g = grouped.setdefault(
                r["task_pk"],
                {
                    "task_id": r["pyrus_task_id"],
                    "pyrus_url": settings.pyrus_task_url(r["pyrus_task_id"]),
                    "form_id": r["form_id"],
                    "source_id": r["source_id"],
                    "source_name": r["source_name"],
                    "created_at": (
                        r["task_created_at"].isoformat() if r["task_created_at"] else None
                    ),
                    "current_step": r["current_step"],
                    "current_status": (
                        "closed" if r["close_date"] else
                        ("archived" if r["is_archived"] else "open")
                    ),
                    "task_summary": (r["task_text"] or "")[:200] or None,
                    "participants": [],
                    "actions": [],
                },
            )
            uid = r["uid"]
            if uid not in g["participants"]:
                g["participants"].append(uid)
            g["actions"].append(
                {
                    "participant": names.get(uid, str(uid)),
                    "participant_id": uid,
                    "event_type": r["event_type"],
                    "event_label": EVENT_TYPE_LABELS.get(r["event_type"], r["event_type"]),
                    "event_at": r["event_at"].isoformat() if r["event_at"] else None,
                    "details": _describe(r["event_type"], r["detail"]),
                    "event_ref": r["event_ref"],
                }
            )
        order = {pk: i for i, pk in enumerate(page_pks)}
        tasks = [grouped[pk] for pk in sorted(grouped, key=lambda p: order.get(p, 0))]
        for t in tasks:
            t["participants"] = [names.get(u, str(u)) for u in t["participants"]]

    total_tasks = int(totals["unique_tasks"] or 0)
    return {
        "matched_unique_tasks": total_tasks,
        "total_matching_events": int(totals["total_events"] or 0),
        "tasks": tasks,
        "participants_resolved": who["resolved"],
        "participants_unresolved": who["unresolved"],
        "by_participant": {
            names.get(r["uid"], str(r["uid"])): {
                "unique_tasks": int(r["tasks"]), "events": int(r["events"])
            }
            for r in per_participant
        },
        "intersection_tasks": [
            {"task_id": r["pyrus_task_id"], "participants": int(r["participants"])}
            for r in intersection
        ],
        "intersection_task_count": len(intersection),
        "by_form": [
            {
                "form_id": r["form_id"], "source_id": r["source_id"],
                "source_name": r["source_name"],
                "unique_tasks": int(r["tasks"]), "events": int(r["events"]),
            }
            for r in by_form
        ],
        "by_event_type": [
            {
                "event_type": r["event_type"],
                "event_label": EVENT_TYPE_LABELS.get(r["event_type"], r["event_type"]),
                "unique_tasks": int(r["tasks"]), "events": int(r["events"]),
            }
            for r in by_type
        ],
        "pagination": {
            "limit": limit,
            "offset": offset,
            "returned": len(tasks),
            "total_tasks": total_tasks,
            "complete": offset + len(tasks) >= total_tasks,
        },
        "date_axis_used": "event_at (дата события, не дата создания задачи)",
        "window": {
            "from": lo.isoformat() if lo else None,
            "to": hi.isoformat() if hi else None,
            "timezone": "Europe/Moscow",
        },
        "coverage": _coverage(db, lo, hi, settings),
    }


def _describe(event_type: str, detail: Any) -> str | None:
    """Короткое человеческое описание действия."""
    if not detail:
        return None
    if not isinstance(detail, dict):
        return str(detail)[:200]
    if "approval_choice" in detail:
        return f"решение: {detail['approval_choice']}"
    if "reassigned_to" in detail:
        p = detail["reassigned_to"] or {}
        who = f"{p.get('last_name','')} {p.get('first_name','')}".strip()
        return f"переназначено на: {who or p.get('email') or p.get('id')}"
    if "reset_to_step" in detail:
        return f"возврат на шаг {detail['reset_to_step']}"
    if "action" in detail:
        return f"действие: {detail['action']}"
    return None


def _coverage(
    db: Session,
    lo: datetime.datetime | None,
    hi: datetime.datetime | None,
    settings: Settings,
) -> dict[str, Any]:
    """Честная рамка ответа: на каких данных он построен и чего в них нет."""
    row = db.execute(
        text(
            """
            SELECT
              (SELECT count(*) FROM pyrus_sources WHERE source_type='FORM') AS forms_total,
              (SELECT count(*) FROM pyrus_tasks) AS tasks_total,
              (SELECT count(*) FROM pyrus_comments) AS events_total,
              (SELECT count(*) FROM pyrus_tasks WHERE author_id IS NULL) AS tasks_without_author,
              (SELECT max(create_date) FROM pyrus_comments) AS newest_event_at
            """
        )
    ).mappings().one()
    stale = db.execute(
        text(
            """
            SELECT count(DISTINCT s.id) AS blocked
            FROM pyrus_sources s
            WHERE s.source_type='FORM' AND s.id IN (
                SELECT source_id FROM sync_runs
                WHERE started_at > now() - interval '24 hours'
                GROUP BY source_id
                HAVING count(*) FILTER (WHERE status='SUCCESS') = 0
            )
            """
        )
    ).scalar() or 0
    return {
        "forms_in_catalog": int(row["forms_total"]),
        "forms_not_syncing_last_24h": int(stale),
        "tasks_in_hub": int(row["tasks_total"]),
        "events_in_hub": int(row["events_total"]),
        "tasks_without_known_author": int(row["tasks_without_author"]),
        "newest_event_at": (
            row["newest_event_at"].isoformat() if row["newest_event_at"] else None
        ),
        "event_types_covered": list(ALL_EVENT_TYPES),
        "limitations": [
            "Учитываются только источники, к которым у технической учётной "
            "записи есть доступ в Pyrus. Формы без доступа не синхронизируются "
            "и в выборку не попадают.",
            "task_summary доступен не у всех задач: у источников с повышенной "
            "чувствительностью текст задачи в открытом виде не хранится.",
        ],
    }
