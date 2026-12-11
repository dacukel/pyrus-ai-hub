"""Этап G6.6, разделы 9-10: универсальный поиск задач и полная карточка
задачи. Построено на уже существующем canonical-слое (task_facts,
financial_facts, pyrus_tasks, pyrus_comments) — без новых таблиц. Разделы
11-12 (task_participants/task_workflow_steps/task_approval_events/...)
описывают ОТДЕЛЬНУЮ структуризацию тех же событий в собственные таблицы —
здесь approval/assignment история строится ЖИВЫМ запросом к pyrus_comments
(event_type IN approval/reassignment/system_event), т.к. эти данные уже
реально синхронизированы (author_ref содержит email/имя/должность) и
дают корректный результат без миграции; материализация в отдельные
таблицы — возможная будущая оптимизация под нагрузку, не блокер для
самой функции."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models.canonical import (
    BusinessDomain,
    Counterparty,
    FinancialFact,
    LegalEntity,
    TaskFact,
)
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusComment, PyrusTask
from app.integrations.mcp_v2 import not_found
from app.services.auth import policy
from app.services.canonical import date_contract

_HUB_TASK_PATH = "/tasks/{pyrus_task_id}"


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _links(pyrus_task_id: int) -> dict[str, str | None]:
    settings = get_settings()
    return {
        "pyrus_url": settings.pyrus_task_url(pyrus_task_id),
        "hub_url": f"{settings.app_base_url.rstrip('/')}{_HUB_TASK_PATH.format(pyrus_task_id=pyrus_task_id)}",
    }


def _authorized_source_ids(db: Session, ctx: policy.AuthorizationContext) -> set[int] | None:
    """None = нет ограничения (owner ALL scope, но всё равно только
    enabled+approved источники — раздел 6: "владелец видит approved").
    Раздел 4: не смешиваем governance-доступность с ролевым allowed_sources."""
    from app.db.enums import SourceGovernanceStatus

    rows = db.execute(
        select(PyrusSource.id, PyrusSource.sensitivity).where(
            PyrusSource.enabled.is_(True),
            PyrusSource.governance_status.in_(
                (SourceGovernanceStatus.APPROVED_ACTIVE, SourceGovernanceStatus.APPROVED_LOW_ACTIVITY)
            ),
        )
    ).all()
    # Раздел 6/17 Этапа G6.7: restricted/highly_restricted источники
    # требуют отдельного разрешения в ctx, даже если approved+enabled.
    enabled_approved = {
        source_id for source_id, sensitivity in rows if policy.check_sensitivity_allowed(ctx, sensitivity.value)
    }
    if ctx.allowed_sources == policy.ALL:
        return enabled_approved
    if isinstance(ctx.allowed_sources, frozenset):
        return enabled_approved & set(ctx.allowed_sources)
    return set()


def _domain_ids_by_name(db: Session, names: list[str]) -> list[int]:
    if not names:
        return []
    return list(db.execute(select(BusinessDomain.id).where(BusinessDomain.name.in_(names))).scalars().all())


def search_tasks_tool(
    db: Session,
    ctx: policy.AuthorizationContext,
    *,
    query: str | None = None,
    task_id: int | None = None,
    source_ids: list[int] | None = None,
    source_names: list[str] | None = None,
    domains: list[str] | None = None,
    status: str | None = None,
    is_open: bool | None = None,
    is_overdue: bool | None = None,
    is_archived: bool | None = None,
    create_date_from: str | None = None,
    create_date_to: str | None = None,
    due_date_from: str | None = None,
    due_date_to: str | None = None,
    close_date_from: str | None = None,
    close_date_to: str | None = None,
    initiator: str | None = None,
    responsible: str | None = None,
    counterparty: str | None = None,
    counterparty_inn: str | None = None,
    legal_entity: str | None = None,
    amount_min: float | None = None,
    amount_max: float | None = None,
    currency: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    allowed_source_ids = _authorized_source_ids(db, ctx)
    if allowed_source_ids is not None and not allowed_source_ids:
        return {"items": [], "total": 0, "limit": limit, "offset": offset, "coverage_note": "Нет доступных источников для этой identity."}

    q = select(TaskFact, PyrusTask.pyrus_task_id).join(PyrusTask, PyrusTask.id == TaskFact.task_id)

    if allowed_source_ids is not None:
        q = q.where(TaskFact.source_id.in_(allowed_source_ids))
    resolved_source_ids: set[int] = set(source_ids) if source_ids else set()
    if source_names:
        # GATE C/D живой найденный баг: "источник" и "текстовый запрос" —
        # разные понятия (найдено live ChatGPT тестом на source_id=81
        # "Согласование платежа" — query="согласование платежа" искал ТОЛЬКО
        # по business_process/service/... и получил 0, хотя источник с этим
        # именем реально существует и содержит 3 задачи). source_names —
        # явный, предсказуемый способ найти источник по имени, без гадания
        # через query text.
        by_name_ids = set(
            db.execute(select(PyrusSource.id).where(PyrusSource.name.in_(source_names))).scalars().all()
        )
        resolved_source_ids |= by_name_ids
    if resolved_source_ids:
        requested = resolved_source_ids & (allowed_source_ids or resolved_source_ids)
        q = q.where(TaskFact.source_id.in_(requested) if requested else TaskFact.source_id.in_([-1]))
    if task_id is not None:
        q = q.where(PyrusTask.pyrus_task_id == task_id)
    if domains:
        domain_ids = _domain_ids_by_name(db, domains)
        q = q.where(TaskFact.business_domain_id.in_(domain_ids) if domain_ids else TaskFact.business_domain_id.in_([-1]))
    if status:
        q = q.where(TaskFact.business_status == status)
    if is_open is not None:
        q = q.where(TaskFact.is_open.is_(is_open))
    if is_overdue is not None:
        q = q.where(TaskFact.is_overdue.is_(is_overdue))
    # Sprint 1, раздел 10. Границы приводятся к timezone-aware datetime до
    # SQL. Прежде сюда попадала строка, и PostgreSQL отвергал сравнение
    # timestamptz с varchar — инструмент падал, а не отвечал пусто.
    date_windows: list[dict[str, Any]] = []
    excluded_null_dates = 0
    for lo, hi, column, axis in (
        (create_date_from, create_date_to, TaskFact.create_date,
         date_contract.AXIS_CREATED),
        (due_date_from, due_date_to, TaskFact.due_date, date_contract.AXIS_DUE),
        (close_date_from, close_date_to, TaskFact.close_date,
         date_contract.AXIS_CLOSED),
    ):
        if not lo and not hi:
            continue
        window = date_contract.resolve_window(
            date_from=lo, date_to=hi, axis=axis, default_axis=axis)
        if window.date_from is not None:
            q = q.where(column >= window.date_from)
        if window.date_to is not None:
            q = q.where(column <= window.date_to)
        # Задача без даты по этой оси в диапазон не попадает — и это
        # сообщается числом, а не умалчивается.
        excluded_null_dates += db.execute(
            select(func.count()).select_from(TaskFact).where(column.is_(None))
        ).scalar() or 0
        date_windows.append(window.as_dict())
    if initiator:
        q = q.where(TaskFact.requester_raw.ilike(f"%{initiator}%"))
    if responsible:
        q = q.where(TaskFact.responsible_raw.ilike(f"%{responsible}%"))

    if counterparty or counterparty_inn or legal_entity or amount_min is not None or amount_max is not None or currency:
        fq = select(FinancialFact.task_id).join(
            Counterparty, Counterparty.id == FinancialFact.counterparty_id, isouter=True
        ).join(
            LegalEntity, LegalEntity.id == FinancialFact.legal_entity_id, isouter=True
        )
        if counterparty:
            fq = fq.where(Counterparty.canonical_name.ilike(f"%{counterparty}%"))
        if counterparty_inn:
            fq = fq.where(Counterparty.inn == counterparty_inn)
        if legal_entity:
            fq = fq.where(LegalEntity.canonical_name.ilike(f"%{legal_entity}%"))
        if amount_min is not None:
            fq = fq.where(FinancialFact.amount_numeric >= Decimal(str(amount_min)))
        if amount_max is not None:
            fq = fq.where(FinancialFact.amount_numeric <= Decimal(str(amount_max)))
        if currency:
            fq = fq.where(FinancialFact.currency == currency)
        matching_task_ids = fq.subquery()
        q = q.where(TaskFact.task_id.in_(select(matching_task_ids.c.task_id)))

    # base_q — все фильтры КРОМЕ is_archived и текстового query: нужен
    # отдельно для честной active/archived-разбивки (раздел 3), которая
    # обязана видеть оба статуса независимо от того, что запросил
    # пользователь. scoped_q — base_q + is_archived (если задан) —
    # реальная область видимости результата. q — scoped_q + текстовый
    # query (если задан) — то, что реально возвращается. (Раньше query-
    # ветка ошибочно строила q из base_q напрямую, теряя is_archived —
    # найдено этим же regression-тестом.)
    base_q = q
    resolved_via_source_name: str | None = None

    scoped_q = base_q
    if is_archived is not None:
        scoped_q = scoped_q.where(TaskFact.pyrus_is_archived.is_(is_archived))
    q = scoped_q

    if query:
        # Раздел 9: заголовка задачи как отдельного поля в task_facts нет
        # (title приходит из Pyrus normalized_payload, не денормализован) —
        # ищем по business_process/service/request_type/канонической
        # категории и по requester_raw/responsible_raw. Полнотекстовый
        # поиск по comments/document text здесь НЕ подключён — это
        # search_documents (отдельный tool), не дублируем его логику.
        like = f"%{query}%"
        # Sprint 1, сценарий 17. «sample counterparty» — контрагент, а не бизнес-процесс.
        # Раньше поиск смотрел только в канонические колонки процесса и
        # участников: 92 задачи с таким контрагентом давали 0 совпадений, и
        # владельцу пришлось обходить инструмент raw-запросом.
        by_party = select(FinancialFact.task_id).join(
            Counterparty, Counterparty.id == FinancialFact.counterparty_id,
            isouter=True,
        ).join(
            LegalEntity, LegalEntity.id == FinancialFact.legal_entity_id,
            isouter=True,
        ).where(
            Counterparty.canonical_name.ilike(like)
            | LegalEntity.canonical_name.ilike(like)
        )
        q = scoped_q.where(
            (TaskFact.business_process.ilike(like))
            | (TaskFact.service.ilike(like))
            | (TaskFact.request_type.ilike(like))
            | (TaskFact.canonical_category.ilike(like))
            | (TaskFact.requester_raw.ilike(like))
            | (TaskFact.responsible_raw.ilike(like))
            | (TaskFact.task_id.in_(by_party))
        )

    total = db.execute(select(func.count()).select_from(q.subquery())).scalar() or 0

    # GATE C/D живой найденный баг (source_id=81 "Согласование платежа"):
    # query="согласование платежа" — это ИМЯ ИСТОЧНИКА, не бизнес-процесс —
    # 0 совпадений в business_process/service/... не значит "задач нет".
    # Если явный текстовый поиск ничего не нашёл и источник не был задан
    # явно — проверяем, не является ли query именем реального источника
    # (в разрешённом scope), и если да — переключаемся на поиск по
    # источнику вместо текста, честно сообщая об этом в ответе.
    if total == 0 and query and not resolved_source_ids:
        name_match_ids = set(
            db.execute(
                select(PyrusSource.id).where(PyrusSource.name.ilike(f"%{query}%"))
            ).scalars().all()
        )
        if allowed_source_ids is not None:
            name_match_ids &= allowed_source_ids
        if name_match_ids:
            matched_name = db.execute(
                select(PyrusSource.name).where(PyrusSource.id.in_(name_match_ids)).limit(1)
            ).scalar()
            resolved_via_source_name = matched_name
            # scoped_q (не base_q) — чтобы явный is_archived, если он был
            # передан, продолжал действовать и в fallback-ветке (найдено
            # той же переработкой: base_q не несёт is_archived, и его
            # использование здесь молча теряло бы явное предпочтение
            # вызывающего).
            q = scoped_q.where(TaskFact.source_id.in_(name_match_ids))
            total = db.execute(select(func.count()).select_from(q.subquery())).scalar() or 0

    rows = db.execute(q.order_by(TaskFact.last_modified_date.desc().nulls_last()).limit(min(limit, 100)).offset(max(offset, 0))).all()

    # Раздел 3: "пустой результат не должен быть просто пустым" — честная
    # разбивка active/archived В ТЕКУЩЕМ scope (после role/source/domain/
    # прочих фильтров, БЕЗ текстового query — тот сужает по содержанию,
    # не по факту существования задач).
    active_count = db.execute(
        select(func.count()).select_from(base_q.where(TaskFact.pyrus_is_archived.is_(False)).subquery())
    ).scalar() or 0
    archived_count = db.execute(
        select(func.count()).select_from(base_q.where(TaskFact.pyrus_is_archived.is_(True)).subquery())
    ).scalar() or 0

    source_name_by_id = {
        s.id: s.name for s in db.execute(select(PyrusSource.id, PyrusSource.name)).all()
    } if rows else {}

    items = []
    for tf, pyrus_task_id in rows:
        links = _links(pyrus_task_id)
        items.append({
            "task_id": pyrus_task_id,
            "source_id": tf.source_id,
            "source_name": source_name_by_id.get(tf.source_id),
            "business_domain_id": tf.business_domain_id,
            "business_process": tf.business_process,
            "is_open": tf.is_open,
            "is_overdue": tf.is_overdue,
            "is_archived": tf.pyrus_is_archived,
            "business_status": tf.business_status,
            "create_date": _iso(tf.create_date),
            "last_modified_date": _iso(tf.last_modified_date),
            "due_date": _iso(tf.due_date),
            "close_date": _iso(tf.close_date),
            "requester_raw": tf.requester_raw,
            "responsible_raw": tf.responsible_raw,
            **links,
        })

    exclusion_reason = None
    if total == 0 and (active_count > 0 or archived_count > 0):
        exclusion_reason = (
            f"В текущей области видны {active_count} активных и {archived_count} архивных задач, "
            "но ни одна не совпала по текстовому запросу/фильтрам — попробуйте source_ids/source_names "
            "или ослабьте фильтр."
        )
    elif active_count == 0 and archived_count > 0 and (is_archived is None or is_archived):
        exclusion_reason = f"В источнике нет активных задач — показаны {archived_count} архивных."

    return {
        "items": items,
        "total": total,
        "active_count": active_count,
        "archived_count": archived_count,
        "matched_count": total,
        "resolved_via_source_name": resolved_via_source_name,
        "exclusion_reason": exclusion_reason,
        "limit": limit,
        "offset": offset,
        # Sprint 1, раздел 10: по какой оси и с какими границами реально
        # искали. Без этого блока владелец не отличит «за август» от
        # «созданные до полуночи UTC 31 августа».
        "date_windows": date_windows,
        "excluded_null_date_count": excluded_null_dates,
        "timezone": date_contract.OWNER_TZ_NAME,
        "boundary_semantics": date_contract.BOUNDARY_SEMANTICS,
        "coverage_note": (
            "Поиск покрывает business_process/service/request_type/канонические категории, "
            "requester_raw/responsible_raw И контрагента/юрлицо платежа. Полнотекстовый поиск "
            "по тексту комментариев/документов — search_documents (отдельный tool). Фильтры "
            "approver/current_step/department/site_or_object не подключены — требуют "
            "task_workflow_steps/task_participants (раздел 11-12, ещё не построено). "
            "Даты приводятся к московским суткам целиком, обе границы включительно."
        ),
    }


_ALL_EVENT_TYPES = ("comment", "approval", "reassignment", "subscribers_added", "list_added", "field_update", "system_event")


def get_task_timeline_tool(
    db: Session,
    ctx: policy.AuthorizationContext,
    *,
    task_id: int,
    event_types: list[str] | None = None,
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any] | None:
    """Полная хронология задачи — раздел "восстановление временной шкалы"
    Этапа "Единый Hub 1.0". В отличие от get_task_details (который
    показывает только approval/reassignment/system_event в отдельных
    полях approval_history/assignment_history/status_history), здесь —
    ВСЕ 6 классифицированных типов событий pyrus_comments одним
    хронологическим потоком, включая comment/field_update/
    subscribers_added, которые get_task_details не показывает вовсе.

    Отдельные таблицы task_timeline_events/task_participants/
    task_workflow_steps и т.п. НЕ созданы намеренно (тот же принцип, что
    задокументирован в module docstring этого файла) — здесь тот же живой
    запрос к pyrus_comments, дающий корректный результат без миграции и
    без риска рассинхронизации между сырыми событиями и материализованной
    копией. route_steps — лучшее из доступного: Pyrus API в этом tenant'е
    возвращает steps только как список пройденных номеров шагов, без
    имён/согласующих на шаг (подтверждено live-проверкой сырых данных,
    не предположение) — полный маршрут с согласующими per-step в текущих
    данных не восстановим без отдельного запроса к Pyrus route API."""
    row = db.execute(
        select(TaskFact.source_id, PyrusTask.id, PyrusTask.normalized_payload, PyrusTask.is_archived)
        .join(PyrusTask, PyrusTask.id == TaskFact.task_id)
        .where(PyrusTask.pyrus_task_id == task_id)
    ).first()
    if row is None:
        exists = db.execute(
            select(PyrusTask.id).where(PyrusTask.pyrus_task_id == task_id)
        ).scalar_one_or_none()
        if exists is None:
            return not_found.task_not_in_hub(task_id)
        return not_found.canonical_fact_not_built(task_id)
    source_id, internal_task_id, normalized_payload, is_archived = row

    if not policy.check_source_allowed(ctx, source_id):
        raise policy.AccessDenied("source_not_allowed")

    requested_types = [t for t in (event_types or _ALL_EVENT_TYPES) if t in _ALL_EVENT_TYPES]
    if not requested_types:
        requested_types = list(_ALL_EVENT_TYPES)

    total = db.execute(
        select(func.count()).select_from(PyrusComment).where(
            PyrusComment.task_id == internal_task_id, PyrusComment.event_type.in_(requested_types)
        )
    ).scalar() or 0
    rows = db.execute(
        select(PyrusComment)
        .where(PyrusComment.task_id == internal_task_id, PyrusComment.event_type.in_(requested_types))
        .order_by(PyrusComment.create_date)
        .limit(min(limit, 500))
        .offset(max(offset, 0))
    ).scalars().all()

    def _actor(ref: dict[str, Any] | None) -> dict[str, Any] | None:
        if not ref:
            return None
        return {
            "name": " ".join(p for p in (ref.get("first_name"), ref.get("last_name")) if p) or None,
            "email": ref.get("email"),
            "position": ref.get("position"),
            "department_id": ref.get("department_id"),
        }

    def _event_detail(e: PyrusComment) -> dict[str, Any] | None:
        # GATE C, раздел 5: approval_choice/reassigned_to — структурная
        # деталь события, не текст комментария (тот же принцип открытого
        # хранения, что author_ref).
        detail = e.event_detail
        if not detail:
            return None
        if "reassigned_to" in detail:
            return {"reassigned_to": _actor(detail["reassigned_to"])}
        return detail

    events = [
        {
            "event_type": e.event_type,
            "actor": _actor(e.author_ref),
            "at": _iso(e.create_date),
            "text": e.text_redacted,  # None, если sensitivity источника требует encrypted/redacted (см. sensitive_storage.comment_storage_mode)
            "detail": _event_detail(e),
        }
        for e in rows
    ]

    steps = normalized_payload.get("steps") if isinstance(normalized_payload, dict) else None
    route_steps = [s.get("step") for s in steps if isinstance(s, dict) and "step" in s] if isinstance(steps, list) else []

    links = _links(task_id)
    return {
        "task_id": task_id,
        "source_id": source_id,
        "is_archived": is_archived,
        "events": events,
        "total_events": total,
        "limit": limit,
        "offset": offset,
        "route_steps": route_steps,
        "provenance": "pyrus_comments, живой запрос (Этап 'Единый Hub 1.0')",
        "coverage_note": (
            "text=null означает, что текст комментария не хранится в открытом виде для "
            "источника с этим уровнем sensitivity (encrypted/redacted политика хранения) — "
            "событие/автор/время всё равно доступны. route_steps — список НОМЕРОВ пройденных "
            "шагов, без имён согласующих на каждый шаг (Pyrus API этого tenant'а не отдаёт "
            "route detail в task detail response)."
        ),
        **links,
    }


def _actor(ref: dict[str, Any] | None) -> dict[str, Any] | None:
    """Вынесено на уровень модуля: тот же формат участника нужен и
    таймлайну, и списку комментариев (раздел 20)."""
    if not ref:
        return None
    return {
        "name": " ".join(p for p in (ref.get("first_name"), ref.get("last_name")) if p) or None,
        "email": ref.get("email"),
        "position": ref.get("position"),
    }


def _build_comments(db: Session, internal_task_id: int) -> list[dict[str, Any]]:
    """GATE D.3, раздел 20: раньше наружу отдавался только comment_count —
    сам разговор по задаче (кто что написал и почему приняли решение) был
    недоступен, хотя текст уже хранился.

    Три режима хранения текста (см. app/services/sync/forms.py):
    text_redacted — открытый текст; encrypted_text — AES-256-GCM для
    restricted/highly_restricted источников; ни то ни другое — для
    confidential-источников текст СОЗНАТЕЛЬНО не сохранялся при синхронизации,
    и это не чинится на стороне выдачи (честный пробел, отражён в
    text_availability).

    Раздел 12: персональные/кадровые данные владельцу НЕ режутся — режутся
    только учётные данные (redact_credentials), с явной пометкой и записью
    в аудит."""
    from app.db.models.audit import AuditLog
    from app.services import crypto
    from app.services.redaction import redact_credentials

    settings = get_settings()
    rows = db.execute(
        select(PyrusComment)
        .where(PyrusComment.task_id == internal_task_id)
        .order_by(PyrusComment.create_date, PyrusComment.pyrus_comment_id)
    ).scalars().all()

    items: list[dict[str, Any]] = []
    for row in rows:
        text: str | None = row.text_redacted
        availability = "plaintext" if text else "not_stored"
        if text is None and row.encrypted_text is not None:
            try:
                text = crypto.decrypt_payload(row.encrypted_text, settings).get("text")
                availability = "decrypted"
            except Exception:  # noqa: BLE001 — недоступный ключ не должен рушить карточку
                text = None
                availability = "decryption_failed"

        secret_categories: list[str] = []
        if text:
            text, secret_categories = redact_credentials(text)
            if secret_categories:
                availability = "credentials_redacted"
                db.add(
                    AuditLog(
                        actor="mcp_v2",
                        action="comment_credentials_redacted",
                        entity_type="pyrus_comment",
                        # entity_id — VARCHAR в audit_log; created_at NOT NULL
                        # и не имеет server_default (найдено этим же тестом).
                        entity_id=str(row.id),
                        details_json={
                            "task_id": internal_task_id,
                            "categories": secret_categories,
                        },
                        created_at=datetime.now(UTC),
                    )
                )

        detail = row.event_detail or {}
        items.append(
            {
                "comment_id": row.pyrus_comment_id,
                "at": _iso(row.create_date),
                "author": _actor(row.author_ref),
                "author_type": (row.author_ref or {}).get("type"),
                "event_type": row.event_type,
                "text": text,
                "text_availability": availability,
                "secret_detected": bool(secret_categories),
                "redaction_applied": bool(secret_categories),
                "secret_categories": secret_categories,
                "approval_choice": detail.get("approval_choice"),
                "reassigned_to": _actor(detail.get("reassigned_to")),
                "reset_to_step": detail.get("reset_to_step"),
                "action": detail.get("action"),
                "provenance": "pyrus_comments",
            }
        )
    if any(i["secret_detected"] for i in items):
        db.commit()
    return items


def get_task_details_tool(db: Session, ctx: policy.AuthorizationContext, *, task_id: int) -> dict[str, Any] | None:
    row = db.execute(
        select(TaskFact, PyrusTask, PyrusSource.name.label("source_name"), PyrusSource.business_domain)
        .join(PyrusTask, PyrusTask.id == TaskFact.task_id)
        .join(PyrusSource, PyrusSource.id == TaskFact.source_id, isouter=True)
        .where(PyrusTask.pyrus_task_id == task_id)
    ).first()
    if row is None:
        # Раздел 2: голый null неотличим от «нет доступа» и от «нет такой
        # задачи». Различаем: задача в Hub есть, но канонический факт ещё
        # не собран — это временно и разрешится плановой сборкой.
        exists = db.execute(
            select(PyrusTask.id).where(PyrusTask.pyrus_task_id == task_id)
        ).scalar_one_or_none()
        if exists is None:
            return not_found.task_not_in_hub(task_id)
        return not_found.canonical_fact_not_built(task_id)
    tf, task, source_name, business_domain = row

    if not policy.check_source_allowed(ctx, tf.source_id):
        raise policy.AccessDenied("source_not_allowed")

    financial = db.execute(
        select(
            FinancialFact,
            Counterparty.canonical_name.label("counterparty_name"),
            Counterparty.inn.label("counterparty_inn"),
            Counterparty.kpp.label("counterparty_kpp"),
            LegalEntity.canonical_name.label("legal_entity_name"),
        )
        .join(Counterparty, Counterparty.id == FinancialFact.counterparty_id, isouter=True)
        .join(LegalEntity, LegalEntity.id == FinancialFact.legal_entity_id, isouter=True)
        .where(FinancialFact.task_id == tf.task_id)
    ).all()

    events = db.execute(
        select(PyrusComment)
        .where(
            PyrusComment.task_id == tf.task_id,
            PyrusComment.event_type.in_(
                ("approval", "reassignment", "system_event", "returned_to_step", "closed", "decision_revoked")
            ),
        )
        .order_by(PyrusComment.create_date)
    ).scalars().all()

    approval_history = [
        {
            "event_type": e.event_type, "actor": _actor(e.author_ref), "at": _iso(e.create_date),
            "decision": (e.event_detail or {}).get("approval_choice"),
        }
        for e in events if e.event_type == "approval"
    ]
    assignment_history = [
        {
            "event_type": e.event_type, "actor": _actor(e.author_ref), "at": _iso(e.create_date),
            "reassigned_to": _actor((e.event_detail or {}).get("reassigned_to")),
        }
        for e in events if e.event_type == "reassignment"
    ]
    status_history = [
        {"event_type": e.event_type, "actor": _actor(e.author_ref), "at": _iso(e.create_date)}
        for e in events if e.event_type == "system_event"
    ]
    # GATE D.2, раздел 7: живым тестом (задача 7000000001) подтверждено, что
    # "возврат на этап"/"отменено решение" — раздельные СТРУКТУРНЫЕ события
    # Pyrus (reset_to_step/action), не approval и не обычный system_event —
    # раньше маскировались под один из этих двух. Отдельный список отличает
    # raw-событие маршрута от логического решения по согласованию.
    route_events = [
        {
            "event_type": e.event_type, "actor": _actor(e.author_ref), "at": _iso(e.create_date),
            "reset_to_step": (e.event_detail or {}).get("reset_to_step"),
            "action": (e.event_detail or {}).get("action"),
        }
        for e in events if e.event_type in ("returned_to_step", "closed", "decision_revoked")
    ]

    comments = _build_comments(db, tf.task_id)

    comment_count = db.execute(
        select(func.count()).select_from(PyrusComment).where(PyrusComment.task_id == tf.task_id)
    ).scalar() or 0

    financial_items = [
        {
            "counterparty": row.counterparty_name,
            "counterparty_inn": row.counterparty_inn,
            "counterparty_kpp": row.counterparty_kpp,
            "legal_entity": row.legal_entity_name,
            "amount": float(row.FinancialFact.amount_numeric) if row.FinancialFact.amount_numeric is not None else None,
            "amount_raw": row.FinancialFact.amount_raw,
            "currency": row.FinancialFact.currency,
            # GATE D: были посчитаны extraction.py, но раньше не возвращались
            # этим tool — молчаливый output-gap, не отсутствие данных.
            "vat_amount": float(row.FinancialFact.vat_numeric) if row.FinancialFact.vat_numeric is not None else None,
            "vat_raw": row.FinancialFact.vat_raw,
            "budget_item": row.FinancialFact.budget_item,
            # GATE D.3, бизнес-правило 3: плательщик отдельно от «нашего» юрлица.
            "payer_legal_entity_id": row.FinancialFact.payer_legal_entity_id,
            "payment_purpose": row.FinancialFact.payment_purpose,
            "site_object": row.FinancialFact.site_object,
            "payment_order_number": row.FinancialFact.payment_order_number,
            "planned_payment_date": _iso(row.FinancialFact.planned_payment_date),
            "payment_due_date": _iso(row.FinancialFact.payment_due_date),
            "payment_date": _iso(row.FinancialFact.payment_date),
            "business_status": row.FinancialFact.business_status,
            "contract_reference": row.FinancialFact.contract_reference,
            "document_number": row.FinancialFact.document_number,
            "validation_status": row.FinancialFact.validation_status,
            "reconciliation_status": row.FinancialFact.reconciliation_status,
        }
        for row in financial
    ]

    limitations: list[str] = []
    if not tf.responsible_raw:
        limitations.append("responsible_raw не заполнено — ответственный не извлечён из этой формы (известный пробел).")
    if not financial_items and tf.business_process:
        limitations.append("Нет ни одного financial_fact для этой задачи — не платёжная форма либо суммы не сматчились.")
    if events and not any(e.event_type == "approval" for e in events):
        limitations.append("Есть системные события, но ни одного approval — маршрут мог не требовать согласования либо события не размечены.")

    from app.services.canonical import raw_canonical, step_contract
    from app.services.owner_scenarios import document_fixtures

    step_block = step_contract.step_state(db, task_id)
    freshness_block = raw_canonical.payment_evidence(db, [task_id]).get(task_id, {})
    document_block = document_fixtures.document_contract(db, [task_id]).get(
        task_id, {"documents": []})
    if freshness_block.get("raw_canonical_status") in (
            raw_canonical.CANONICAL_STALE, raw_canonical.RAW_CANONICAL_CONFLICT):
        limitations.append(
            f"{freshness_block['raw_canonical_status']}: "
            f"{freshness_block.get('raw_canonical_reason', '')}")
    if step_block.get("step_consistency_status") == step_contract.DIVERGENT:
        limitations.append(step_block["step_reason"])
    if document_block.get("pending_count"):
        limitations.append(
            f"{document_block['pending_count']} вложений ещё не разобраны "
            "(DOCUMENT_PROCESSING_PENDING, retryable) — по их содержанию "
            "выводы делать нельзя, но сами файлы существуют")

    links = _links(task_id)
    return {
        "task_id": task_id,
        "source_id": tf.source_id,
        "source_name": source_name,
        "business_domain": business_domain,
        "business_process": tf.business_process,
        "request_type": tf.request_type,
        "create_date": _iso(tf.create_date),
        "last_modified_date": _iso(tf.last_modified_date),
        "due_date": _iso(tf.due_date),
        "close_date": _iso(tf.close_date),
        "factual_status": tf.business_status,
        "is_open": tf.is_open,
        "is_closed": tf.pyrus_is_closed,
        "is_archived": tf.pyrus_is_archived,
        "is_overdue": tf.is_overdue,
        "current_step": tf.pyrus_current_step,
        "requester_raw": tf.requester_raw,
        "responsible_raw": tf.responsible_raw,
        "priority": tf.priority,
        "approval_history": approval_history,
        "assignment_history": assignment_history,
        "status_history": status_history,
        "route_events": route_events,
        "comment_count": comment_count,
        # Раздел 20: сам разговор по задаче, а не только его размер.
        "comments": comments,
        "financial_facts": financial_items,
        "document_count": tf.document_count,
        "has_documents": tf.has_documents,
        # Sprint 1, раздел 6: один документный контракт на все инструменты.
        # Прежде один tool видел файлы, а другой отвечал «документов нет» —
        # владелец не мог понять, какому верить.
        "documents": document_block.get("documents", []),
        "documents_summary": {
            k: v for k, v in document_block.items() if k != "documents"},
        # Sprint 1, раздел 4: свежесть витрины относительно raw. Устаревшее
        # значение выглядит как факт, поэтому отдаётся вместе со статусом.
        "raw_canonical": freshness_block,
        # release candidate 2, раздел 5: номер шага маршрута и номер бизнес-этапа названы
        # раздельно. Молчаливый выбор одного из них выглядел бы фактом.
        "step": step_block,
        "data_quality_score": float(tf.data_quality_score) if tf.data_quality_score is not None else None,
        "completeness": float(tf.completeness) if tf.completeness is not None else None,
        "provenance": "task_facts + financial_facts + pyrus_comments (canonical-слой, Этап G5/G6.6)",
        "limitations": limitations,
        **links,
    }
