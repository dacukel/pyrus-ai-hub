"""Этап G5, раздел 9/10: извлечение canonical-фактов ОДНОЙ задачи из уже
синхронизированного payload + field_mappings (Этап G3) — без новых
обращений к Pyrus API. Полностью детерминированно, без LLM.

Currency (обновлено GATE D, 2026-08-27): более ранняя формулировка ("money-
поля НИКОГДА не содержат метаданных валюты") была основана на проверке
только источника 16 и не была верна для всего аккаунта — живым тестом
подтверждено, что money-поле "Сумма" источника 81 (форма 700006) содержит
field.info.currency="Rub" в шаблоне формы. app/services/field_mapping.py
теперь захватывает это в FieldMapping.money_currency при детекции
(GET /forms/{id}) — используется здесь, когда есть; когда метаданных валюты
у поля нет (большинство источников), currency остаётся NULL — "не
выдумывай отсутствующие значения" по-прежнему в силе для ЭТИХ форм."""

import datetime
from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.models.analysis import AnalysisResult
from app.db.models.canonical import FinancialFact, ProvenanceLink, TaskFact
from app.db.models.catalog import PyrusCatalogLink
from app.db.models.document import Document
from app.db.models.field_mapping import FieldMapping
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask
from app.services import crypto
from app.services.canonical.catalog_item_resolution import resolve_catalog_item
from app.services.canonical.catalog_mappings import extract_catalog_aware_text
from app.services.canonical.counterparty_matching import (
    get_or_create_counterparty,
    get_or_create_legal_entity,
)
from app.services.canonical.dimensions import get_business_domain_id, get_or_create_department
from app.services.canonical.parsing import parse_datetime, parse_decimal, value_to_text
from app.services.canonical.payload_fields import extract_field_values
from app.services.task_status import compute_task_status


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _first_text(canonical_values: dict[str, list[tuple[int, object]]], field: str) -> tuple[int | None, str | None]:
    entries = canonical_values.get(field)
    if not entries:
        return None, None
    field_id, raw = entries[0]
    return field_id, value_to_text(raw)


def _first_catalog_text(
    db: Session,
    source: PyrusSource | None,
    canonical_values: dict[str, list[tuple[int, object]]],
    field: str,
    canonical_entity: str,
) -> tuple[int | None, str | None]:
    """Как _first_text, но для legal_entity/department/counterparty —
    сначала проверяет catalog_field_mappings (раздел G5B/2), т.к. эти поля
    часто приходят как Pyrus catalog-значения, где выбор "правильной"
    колонки требует ручной проверки. Без source (нет source_id) статус
    отследить негде — используется обычный запасной value_to_text()."""
    entries = canonical_values.get(field)
    if not entries:
        return None, None
    field_id, raw = entries[0]
    if source is None:
        return field_id, value_to_text(raw)
    text, _review_status = extract_catalog_aware_text(
        db,
        source_id=source.id,
        pyrus_field_id=field_id,
        field_name=None,
        canonical_entity=canonical_entity,
        raw_value=raw,
    )
    return field_id, text


def _full_task_payload(task: PyrusTask, settings: Settings) -> dict:
    if task.encrypted_raw_payload is not None:
        return crypto.decrypt_payload(task.encrypted_raw_payload, settings)
    return task.normalized_payload or {}


def _upsert_provenance_link(
    db: Session, *, canonical_entity_type: str, canonical_entity_id: int, task_id: int, pyrus_field_id: int | None
) -> None:
    """Раздел G5C-финал: backfill идемпотентен для самих canonical-фактов
    (upsert), но эта функция раньше ВСЕГДА делала db.add() без проверки —
    каждый повторный backfill плодил дубликат ProvenanceLink на тот же
    факт. Найдено при отладке metric lineage (coverage > 1.0 из-за
    LEFT JOIN на задублированные строки) — живая проверка показала 371 512
    строк при 60 481 уникальных (source: docs/ARCHITECTURE.md, "провenance
    duplication"). Теперь — проверка перед вставкой."""
    existing = db.execute(
        select(ProvenanceLink.id).where(
            ProvenanceLink.canonical_entity_type == canonical_entity_type,
            ProvenanceLink.canonical_entity_id == canonical_entity_id,
            ProvenanceLink.task_id == task_id,
            ProvenanceLink.pyrus_field_id == pyrus_field_id,
        )
    ).first()
    if existing is not None:
        return
    db.add(
        ProvenanceLink(
            canonical_entity_type=canonical_entity_type, canonical_entity_id=canonical_entity_id,
            source_type="task_field", task_id=task_id, pyrus_field_id=pyrus_field_id,
        )
    )


def extract_task_canonical_facts(
    db: Session, task: PyrusTask, source: PyrusSource | None, settings: Settings
) -> TaskFact:
    field_mappings: Sequence[FieldMapping] = []
    if source is not None:
        field_mappings = db.execute(
            select(FieldMapping).where(FieldMapping.source_id == source.id)
        ).scalars().all()
    mapping_by_field_id = {fm.pyrus_field_id: fm for fm in field_mappings}

    payload = _full_task_payload(task, settings)
    field_values = extract_field_values(payload)

    canonical_values: dict[str, list[tuple[int, object]]] = {}
    for field_id, raw_value in field_values.items():
        fm = mapping_by_field_id.get(field_id)
        if fm is None:
            continue
        canonical_values.setdefault(fm.canonical_field, []).append((field_id, raw_value))

    status = compute_task_status(task)
    domain_id = get_business_domain_id(db, source.business_domain) if source else None

    legal_entity_id = None
    le_field_id, le_name = _first_catalog_text(db, source, canonical_values, "legal_entity", "legal_entity")
    if le_name:
        entity = get_or_create_legal_entity(db, inn=None, kpp=None, ogrn=None, raw_name=le_name)
        legal_entity_id = entity.id
        _upsert_provenance_link(
            db, canonical_entity_type="legal_entity", canonical_entity_id=entity.id,
            task_id=task.id, pyrus_field_id=le_field_id,
        )

    department_id = None
    _dept_field_id, dept_name = _first_catalog_text(db, source, canonical_values, "department", "department")
    department = get_or_create_department(db, dept_name)
    if department:
        department_id = department.id

    _req_id, requester_raw = _first_text(canonical_values, "requester")
    if requester_raw is None:
        # GATE D: приоритет 1 из мастер-промпта — task-level author metadata.
        # Многие формы (напр. 700006 "Согласование платежа") не имеют
        # отдельного поля с типом author/person для инициатора вообще —
        # task.author (верхний уровень payload, не поле формы) есть всегда
        # и надёжнее любой эвристики по названию поля. Живым тестом
        # подтверждено на задаче 7000000001: requester-поля на форме нет,
        # task["author"] = {"first_name":"Имя","last_name":"Фамилия",...}.
        requester_raw = value_to_text(payload.get("author"))
    _resp_id, responsible_raw = _first_text(canonical_values, "responsible")

    document_count = db.execute(
        select(func.count(Document.id.distinct())).where(Document.task_id == task.id)
    ).scalar() or 0
    comment_count = len(payload.get("comments") or [])
    analysis_available = (
        db.execute(select(AnalysisResult.id).where(AnalysisResult.task_id == task.id).limit(1)).first()
        is not None
    )

    task_fact = db.execute(select(TaskFact).where(TaskFact.task_id == task.id)).scalar_one_or_none()
    if task_fact is None:
        task_fact = TaskFact(task_id=task.id)
        db.add(task_fact)

    task_fact.source_id = source.id if source else None
    task_fact.business_domain_id = domain_id
    task_fact.legal_entity_id = legal_entity_id
    task_fact.department_id = department_id
    task_fact.create_date = task.create_date
    task_fact.last_modified_date = task.last_modified_date
    task_fact.due_date = status.pyrus_due_date
    task_fact.close_date = status.pyrus_close_date
    task_fact.pyrus_is_closed = status.pyrus_is_closed
    task_fact.pyrus_is_archived = status.pyrus_is_archived
    task_fact.pyrus_current_step = status.pyrus_current_step
    task_fact.business_status = status.business_status
    task_fact.is_open = not status.pyrus_is_closed
    task_fact.is_overdue = status.pyrus_overdue
    task_fact.requester_raw = requester_raw
    task_fact.responsible_raw = responsible_raw
    task_fact.has_documents = document_count > 0
    task_fact.document_count = document_count
    task_fact.comment_count = comment_count
    task_fact.analysis_available = analysis_available
    # analysis_valid: раздел G5B/7 требует отдельный сигнал валидности
    # AI-анализа — честный пробел, отдельного признака "устарел ли анализ"
    # в G4/G5 не строилось, поэтому analysis_valid==analysis_available
    # (задокументировано в docs/ARCHITECTURE.md).
    task_fact.analysis_valid = analysis_available
    freshness_days = (
        (_now() - task.last_modified_date).days if task.last_modified_date is not None else None
    )
    if freshness_days is None:
        task_fact.freshness_status = None
    elif freshness_days <= 7:
        task_fact.freshness_status = "fresh"
    elif freshness_days <= 30:
        task_fact.freshness_status = "stale"
    else:
        task_fact.freshness_status = "very_stale"
    task_fact.computed_at = _now()
    db.flush()

    _extract_financial_facts(
        db, task, source, canonical_values, legal_entity_id, status.business_status, mapping_by_field_id
    )

    return task_fact


def _resolve_counterparty_catalog_item(
    db: Session,
    task: PyrusTask,
    source: PyrusSource | None,
    canonical_values: dict[str, list[tuple[int, object]]],
    cp_field_id: int | None,
) -> tuple[str | None, str | None, str | None]:
    """GATE D: если поле counterparty пришло как catalog-значение с item_id
    (напр. форма 700006, поле "Контрагент"), достаём структурированные
    ИНН/КПП/ОГРН из уже синхронизированной строки справочника (точное
    совпадение по item_id — не по похожести названия, требование owner)
    вместо угадывания по тексту. Пишет provenance в pyrus_catalog_links."""
    entries = canonical_values.get("counterparty") or []
    if not entries:
        return None, None, None
    _field_id, raw = entries[0]
    resolved = resolve_catalog_item(db, raw)
    if resolved is None:
        return None, None, None
    # resolve_catalog_item уже отвергло всё, кроме dict (см. его тело) —
    # сужаем тип явно для mypy, т.к. `raw: object` пришло из
    # canonical_values (list[tuple[int, object]]).
    raw_dict = raw if isinstance(raw, dict) else None

    if source is not None and cp_field_id is not None:
        existing_link = db.execute(
            select(PyrusCatalogLink).where(
                PyrusCatalogLink.task_id == task.id,
                PyrusCatalogLink.field_id == str(cp_field_id),
            )
        ).scalar_one_or_none()
        if existing_link is None:
            db.add(
                PyrusCatalogLink(
                    task_id=task.id, source_id=source.id, field_id=str(cp_field_id),
                    canonical_field="counterparty", catalog_id=resolved.item.catalog_id,
                    catalog_item_id=resolved.item.id, raw_value=raw_dict,
                    mapping_method="catalog_item_id", confidence=1.0,
                )
            )
        else:
            existing_link.catalog_id = resolved.item.catalog_id
            existing_link.catalog_item_id = resolved.item.id
            existing_link.raw_value = raw_dict

    return resolved.inn, resolved.kpp, resolved.ogrn


def _resolve_payment_purpose(
    canonical_values: dict[str, list[tuple[int, object]]],
    mapping_by_field_id: dict[int, FieldMapping],
) -> tuple[int | None, str | None]:
    """Назначение платежа: приоритет маппинга и пропуск пустых полей.

    GATE E.4D.1C.1, раздел 2. Обычный _first_text берёт ПЕРВУЮ запись в
    порядке обхода payload и отдаёт её даже пустой. Для назначения платежа
    это стоило данных в 973 задачах: на источнике 73 основное поле
    «Назначение платежа» пусто в 288 задачах из 304, хотя «Причина оплаты»
    заполнена; на источнике 21 маппинга не было вовсе — при заполненном
    поле «Нарушение», из которого старая книга и брала своё значение.

    Порядок здесь задаётся id маппинга, а НЕ обходом payload: основной
    маппинг заведён раньше и потому выигрывает, запасной добавляется позже
    и подхватывается только когда основное поле пусто. Правило намеренно
    ограничено назначением платежа — общий порядок трогать нельзя, на нём
    держится выбор суммы (источник 21 маппит и «Сумма штрафа», и «К
    оплате») и выбор контрагента (источник 73 маппит два поля).
    """
    entries = canonical_values.get("payment_purpose") or []
    if not entries:
        return None, None

    def precedence(item: tuple[int, object]) -> tuple[int, int]:
        fm = mapping_by_field_id.get(item[0])
        # Поле без маппинга сюда попасть не должно; если попадёт —
        # уступает любому размеченному.
        return (0, fm.id) if fm is not None else (1, int(item[0]))

    for field_id, raw_value in sorted(entries, key=precedence):
        text_value = value_to_text(raw_value)
        if text_value and text_value.strip():
            return field_id, text_value
    return None, None


def _extract_financial_facts(
    db: Session,
    task: PyrusTask,
    source: PyrusSource | None,
    canonical_values: dict[str, list[tuple[int, object]]],
    legal_entity_id: int | None,
    business_status: str,
    mapping_by_field_id: dict[int, FieldMapping],
) -> None:
    amount_entries = canonical_values.get("amount") or []
    if not amount_entries:
        return

    counterparty_id = None
    _cp_field_id, cp_name = _first_catalog_text(db, source, canonical_values, "counterparty", "counterparty")
    if cp_name:
        _inn_id, inn = _first_text(canonical_values, "counterparty_inn")
        _kpp_id, kpp = _first_text(canonical_values, "counterparty_kpp")
        _ogrn_id, ogrn = _first_text(canonical_values, "counterparty_ogrn")
        if inn is None and kpp is None and ogrn is None:
            # Форма не имеет отдельных полей ИНН/КПП/ОГРН (напр. 700006) —
            # они закодированы внутри самой строки справочника "Контрагент".
            inn, kpp, ogrn = _resolve_counterparty_catalog_item(
                db, task, source, canonical_values, _cp_field_id
            )
        counterparty = get_or_create_counterparty(
            db, inn=inn, kpp=kpp, ogrn=ogrn, raw_name=cp_name,
            source_id=source.id if source else None, task_id=task.id,
        )
        counterparty_id = counterparty.id
        if _cp_field_id is not None:
            _upsert_provenance_link(
                db, canonical_entity_type="counterparty", canonical_entity_id=counterparty.id,
                task_id=task.id, pyrus_field_id=_cp_field_id,
            )

    _doc_num_id, document_number = _first_text(canonical_values, "document_number")
    _doc_date_id, document_date_raw = canonical_values.get("document_date", [(None, None)])[0]
    document_date = parse_datetime(document_date_raw) if document_date_raw else None
    _budget_id, budget_item = _first_text(canonical_values, "budget_item")
    _pdd_id, payment_due_raw = canonical_values.get("payment_due_date", [(None, None)])[0]
    payment_due_date = parse_datetime(payment_due_raw) if payment_due_raw else None
    _pd_id, payment_raw = canonical_values.get("payment_date", [(None, None)])[0]
    payment_date = parse_datetime(payment_raw) if payment_raw else None
    # GATE D.3, бизнес-правило 14: номер ПП — самостоятельный признак
    # подтверждения оплаты, сильнее закрытия задачи (правила 10-13).
    _pon_id, payment_order_number = _first_text(canonical_values, "payment_order_number")
    _pp_id, payment_purpose = _resolve_payment_purpose(canonical_values, mapping_by_field_id)
    # site_object — catalog-поле, поэтому через catalog-aware путь.
    _obj_id, site_object = _first_catalog_text(
        db, source, canonical_values, "site_object", "department"
    )
    # GATE D.3, бизнес-правило 3: плательщик разрешается тем же
    # catalog-aware путём, что и «наше» юрлицо, но хранится отдельно —
    # смешивать их нельзя, это разные стороны платежа.
    payer_legal_entity_id = None
    _payer_field_id, payer_name = _first_catalog_text(
        db, source, canonical_values, "payer_legal_entity", "legal_entity"
    )
    if payer_name:
        payer_entity = get_or_create_legal_entity(db, inn=None, kpp=None, ogrn=None, raw_name=payer_name)
        payer_legal_entity_id = payer_entity.id
        if _payer_field_id is not None:
            _upsert_provenance_link(
                db, canonical_entity_type="legal_entity", canonical_entity_id=payer_entity.id,
                task_id=task.id, pyrus_field_id=_payer_field_id,
            )
    _ppd_id, planned_payment_raw = canonical_values.get("planned_payment_date", [(None, None)])[0]
    planned_payment_date = parse_datetime(planned_payment_raw) if planned_payment_raw else None
    # GATE D: раньше единый "vat" смешивал Ставку НДС (choice) и Сумму НДС
    # (money) — теперь field_mapping.py различает их по типу поля, здесь
    # используется только денежное значение (vat_rate — текстовая метка,
    # для отдельного числового факта не нужна).
    _vat_field_id, vat_raw = canonical_values.get("vat_amount", [(None, None)])[0]
    vat_numeric = parse_decimal(vat_raw) if vat_raw is not None else None

    for field_id, raw_amount in amount_entries:
        amount_numeric = parse_decimal(raw_amount)
        existing = db.execute(
            select(FinancialFact).where(
                FinancialFact.task_id == task.id, FinancialFact.source_reference == str(field_id)
            )
        ).scalar_one_or_none()
        if existing is None:
            fact = FinancialFact(
                task_id=task.id, source_type="pyrus_field", source_reference=str(field_id)
            )
            db.add(fact)
        else:
            fact = existing

        fact.source_id = source.id if source else None
        fact.legal_entity_id = legal_entity_id
        fact.counterparty_id = counterparty_id
        fact.document_number = document_number
        fact.document_date = document_date
        fact.amount_raw = str(raw_amount) if raw_amount is not None else None
        fact.amount_numeric = amount_numeric
        # GATE D: FieldMapping.money_currency — из field.info.currency
        # шаблона формы (см. app/services/field_mapping.py), НЕ выдумывается
        # для полей/форм без такой метаданной (остаётся None — честный
        # пробел, см. docstring модуля).
        amount_fm = mapping_by_field_id.get(field_id)
        fact.currency = amount_fm.money_currency if amount_fm else None
        fact.vat_raw = str(vat_raw) if vat_raw is not None else None
        fact.vat_numeric = vat_numeric
        fact.budget_item = budget_item
        fact.payment_due_date = payment_due_date
        fact.payment_date = payment_date
        fact.payment_order_number = payment_order_number
        fact.planned_payment_date = planned_payment_date
        fact.payer_legal_entity_id = payer_legal_entity_id
        fact.payment_purpose = payment_purpose
        fact.site_object = site_object
        fact.business_status = business_status
        fact.validation_status = "valid" if amount_numeric is not None else "invalid_amount"
        fact.computed_at = _now()
        db.flush()

        _upsert_provenance_link(
            db, canonical_entity_type="financial_fact", canonical_entity_id=fact.id,
            task_id=task.id, pyrus_field_id=field_id,
        )
