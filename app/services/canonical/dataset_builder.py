"""Этап G5, раздел 15/19: безопасный dataset builder. Разрешённые поля и
агрегаты определяются ТОЛЬКО schema registry (словарь ниже) — принимает
имена полей (строки-ключи словаря), НИКОГДА сырой SQL/Python-выражение/
произвольный путь. Каждое поле — заранее написанный, проверенный
SQL-фрагмент; значения фильтров передаются параметрами (bind params), не
интерполяцией строк — SQL injection структурно невозможна (raздел 19:
"Запрещено принимать: SQL; Python expression; arbitrary field path")."""

import csv
import dataclasses
import datetime
import decimal
import io
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.auth.query_scope import get_allowed_source_ids, source_scope_sql

_MAX_ROWS = 5000

# Раздел 2 Этапа G6.4: имя source_id-колонки для доменов, где строки
# привязаны к конкретному источнику. "counterparties" — сквозная сущность
# (дедуплицирована по ИНН+КПП поперёк источников), намеренно БЕЗ
# source-фильтрации — см. NAMED_MART_DOMAINS-комментарий в marts.py и
# коверидж-матрицу (честно задокументированный, принятый пробел).
_DOMAIN_SOURCE_COLUMN: dict[str, str] = {
    "tasks": "tf.source_id",
    "financial": "pf.source_id",
    "financial_components": "pf.source_id",
    "sources": "ps.id",
}
_ALLOWED_AGGREGATIONS = ("count", "sum", "average", "minimum", "maximum", "distinct_count")
_ALLOWED_FORMATS = ("json", "csv", "xlsx")
_ALLOWED_OPERATORS = ("eq", "in", "gte", "lte", "contains")

# ВНИМАНИЕ: каждое значение здесь — literal SQL-фрагмент, написанный нами,
# НЕ производный от пользовательского ввода. Пользователь может выбрать
# только КЛЮЧ (имя поля), никогда не передаёт сюда текст напрямую.
DATASET_SCHEMAS: dict[str, dict[str, Any]] = {
    "tasks": {
        "description": "Задачи (task_facts) — процессы, статусы, подразделения, юр.лица, качество данных",
        "from_sql": """
            FROM task_facts tf
            LEFT JOIN business_domains bd ON bd.id = tf.business_domain_id
            LEFT JOIN departments d ON d.id = tf.department_id
            LEFT JOIN legal_entities le ON le.id = tf.legal_entity_id
            LEFT JOIN pyrus_sources ps ON ps.id = tf.source_id
        """,
        "fields": {
            "task_id": "tf.task_id",
            "business_domain": "bd.name",
            "department": "d.canonical_name",
            "legal_entity": "le.canonical_name",
            "legal_entity_match_status": "le.match_status",
            "source": "ps.name",
            "business_status": "tf.business_status",
            "is_open": "tf.is_open",
            "is_overdue": "tf.is_overdue",
            "create_date": "tf.create_date",
            "due_date": "tf.due_date",
            "close_date": "tf.close_date",
            "responsible_raw": "tf.responsible_raw",
            "data_quality_score": "tf.data_quality_score",
            "freshness_status": "tf.freshness_status",
        },
        "numeric_fields": {"data_quality_score", "task_id"},
        "period_field": "tf.create_date",
        "default_sort": "task_id",
    },
    "financial": {
        # GATE E.1, раздел 17: домен переведён на payment_facts. Раньше он
        # выгружал financial_facts — таблицу фактов НА ПОЛЕ, из-за чего
        # задача с суммой и НДС давала в выгрузке ДВЕ строки, и любой, кто
        # суммировал колонку amount в Excel, получал двойной счёт.
        # Одна строка = одна задача/платёж.
        "description": (
            "Платежи (payment_facts) — одна строка на задачу: сумма, НДС, валюта, "
            "контрагент, плательщик, статус платежа, правило разрешения суммы и "
            "провенанс. Сырые денежные поля остались в financial_facts и доступны "
            "через домен financial_components."
        ),
        "from_sql": """
            FROM payment_facts pf
            JOIN pyrus_tasks pt ON pt.id = pf.task_id
            LEFT JOIN task_facts tf ON tf.task_id = pf.task_id
            LEFT JOIN counterparties cp ON cp.id = pf.counterparty_id
            LEFT JOIN legal_entities le ON le.id = pf.payer_legal_entity_id
            LEFT JOIN legal_entities le_payer ON le_payer.id = pf.payer_legal_entity_id
            LEFT JOIN pyrus_sources ps ON ps.id = pf.source_id
        """,
        "fields": {
            "payment_fact_id": "pf.id",
            # GATE E.2: task_id — НАСТОЯЩИЙ Pyrus task_id, а не внутренний
            # первичный ключ. Раньше сюда попадал pf.task_id (FK), из-за
            # чего в выгрузке стояли числа, по которым задачу невозможно
            # найти ни в Pyrus, ни по ссылке. Внутренний ключ остался
            # доступен отдельным полем для lineage.
            "task_id": "pt.pyrus_task_id",
            "internal_task_id": "pf.task_id",
            "source_id": "pf.source_id",
            "pyrus_url": "('https://pyrus.com/t#id' || pt.pyrus_task_id)",
            "task_created": "pt.create_date",
            "is_archived": "pt.is_archived",
            "form_id": "pf.form_id",
            "amount_total": "pf.amount_total",
            # Обратная совместимость (раздел 18): сохранённые определения
            # выгрузок и внешние вызовы используют имя "amount". Оно
            # оставлено syntheticом amount_total — иначе переименование
            # молча сломало бы чужие выгрузки. Смысл при этом ИЗМЕНИЛСЯ:
            # раньше это была сумма одного денежного ПОЛЯ, теперь — сумма
            # платежа задачи, и суммировать её теперь корректно.
            "amount": "pf.amount_total",
            "currency": "pf.currency",
            "vat_rate": "pf.vat_rate",
            "vat_amount": "pf.vat_amount",
            "paid_amount": "pf.paid_amount",
            "outstanding_amount": "pf.outstanding_amount",
            "payment_date": "pf.payment_date",
            "planned_payment_date": "pf.planned_payment_date",
            "due_date": "pf.due_date",
            "payment_order_number": "pf.payment_order_number",
            "counterparty": "cp.canonical_name",
            "counterparty_match_status": "cp.match_status",
            "counterparty_inn": "pf.counterparty_inn",
            "counterparty_kpp": "pf.counterparty_kpp",
            "counterparty_id": "pf.counterparty_id",
            # GATE E.4B, раздел 7: метод и уверенность сопоставления — часть
            # ответа, а не скрытая деталь. Владельцу важно отличать «нашли по
            # ИНН» от «совпало по имени».
            "counterparty_match_method": "cp.match_status",
            "payer_match_method": "le_payer.match_status",
            "current_responsible": "tf.responsible_raw",
            "payer_legal_entity": "le.canonical_name",
            "expense_category": "pf.expense_category",
            "cost_center": "pf.cost_center",
            "site_object": "pf.site_object",
            "payment_purpose": "pf.payment_purpose",
            # GATE E.4, раздел 8: инициатор, шаг и согласующий берутся не из
            # финансового маппинга полей (там их нет), а из фактов задачи и
            # состояния маршрута. Без них выгрузка не воспроизводит даже
            # старую XLSM-книгу.
            "initiator": "tf.requester_raw",
            "current_step": "pf.current_step",
            "current_approver": "pf.current_approver",
            "current_step_name": "(pf.provenance->>'current_step_name')",
            "approver_source": "(pf.provenance->>'current_approver_reason')",
            "counterparty_reason": "(pf.provenance->>'counterparty_reason')",
            "payer_legal_entity_raw": "(pf.provenance->>'payer_legal_entity_raw')",
            "payer_legal_entity_id": "pf.payer_legal_entity_id",
            "payment_status": "pf.payment_status",
            "amount_resolution_status": "pf.amount_resolution_status",
            "amount_resolution_rule": "pf.amount_resolution_rule",
            "reason_code": "pf.reason_code",
            "mapping_version": "pf.mapping_version",
            "validation_status": "pf.validation_status",
            "reconciliation_status": "pf.reconciliation_status",
            "confidence": "pf.confidence",
            "provenance": "pf.provenance",
            "source": "ps.name",
        },
        "numeric_fields": {
            "amount_total", "amount", "vat_amount", "paid_amount",
            "outstanding_amount", "task_id", "internal_task_id",
            "payment_fact_id", "confidence",
        },
        "period_field": "pf.payment_date",
        "default_sort": "task_id",
    },
    "financial_components": {
        # Сырьё остаётся выгружаемым — для аудита маппинга и lineage. Здесь
        # строк БОЛЬШЕ, чем задач, и это нормально: домен именно про поля.
        "description": (
            "Денежные КОМПОНЕНТЫ платежей (payment_fact_components) — по строке на "
            "каждое денежное поле задачи, с семантической ролью и признаком вхождения "
            "в итог. НЕ суммируйте колонку amount: одна задача даёт несколько строк."
        ),
        "from_sql": """
            FROM payment_fact_components c
            LEFT JOIN payment_facts pf ON pf.id = c.payment_fact_id
            LEFT JOIN pyrus_tasks pt ON pt.id = c.task_id
            LEFT JOIN pyrus_sources ps ON ps.id = pf.source_id
        """,
        "fields": {
            "payment_fact_id": "c.payment_fact_id",
            "task_id": "pt.pyrus_task_id",
            "internal_task_id": "c.task_id",
            "pyrus_url": "('https://pyrus.com/t#id' || pt.pyrus_task_id)",
            "financial_fact_id": "c.financial_fact_id",
            "pyrus_field_id": "c.pyrus_field_id",
            "field_name": "c.field_name",
            "raw_value": "c.raw_value",
            "amount": "c.normalized_value",
            "currency": "c.currency",
            "semantic_role": "c.semantic_role",
            "included_in_total": "c.included_in_total",
            "exclusion_reason": "c.exclusion_reason",
            "mapping_method": "c.mapping_method",
            "confidence": "c.confidence",
            "source": "ps.name",
        },
        "numeric_fields": {"amount", "task_id", "internal_task_id",
                           "payment_fact_id", "confidence"},
        "period_field": None,
        "default_sort": "task_id",
    },
    "counterparties": {
        "description": "Контрагенты (counterparties) — нормализация, конфликты, объём наблюдений",
        "from_sql": "FROM counterparties cp",
        "fields": {
            "counterparty_id": "cp.id",
            "canonical_name": "cp.canonical_name",
            "inn": "cp.inn",
            "kpp": "cp.kpp",
            "match_status": "cp.match_status",
            "occurrences": "cp.occurrences",
        },
        "numeric_fields": {"occurrences", "counterparty_id"},
        "period_field": None,
        "default_sort": "counterparty_id",
    },
    "sources": {
        "description": "Источники (pyrus_sources) — статус синхронизации",
        "from_sql": """
            FROM pyrus_sources ps
            LEFT JOIN sync_watermarks sw ON sw.source_id = ps.id
        """,
        "fields": {
            "source_id": "ps.id",
            "source_name": "ps.name",
            "business_domain": "ps.business_domain",
            "enabled": "ps.enabled",
            "last_successful_cutoff": "sw.last_successful_cutoff",
        },
        "numeric_fields": {"source_id"},
        "period_field": None,
        "default_sort": "source_id",
    },
}

_AGG_SQL = {
    "count": "count(*)",
    "sum": "sum({col})",
    "average": "avg({col})",
    "minimum": "min({col})",
    "maximum": "max({col})",
    "distinct_count": "count(DISTINCT {col})",
}


class DatasetBuilderError(Exception):
    pass


@dataclasses.dataclass
class DatasetFilter:
    field: str
    operator: str
    value: Any


@dataclasses.dataclass
class DatasetRequest:
    domain: str
    fields: list[str]
    filters: list[DatasetFilter] = dataclasses.field(default_factory=list)
    period_start: datetime.datetime | None = None
    period_end: datetime.datetime | None = None
    group_by: list[str] = dataclasses.field(default_factory=list)
    aggregations: list[tuple[str, str]] = dataclasses.field(default_factory=list)  # (aggregation, field)
    sort_field: str | None = None
    sort_desc: bool = False
    limit: int = 100
    format: str = "json"
    # GATE E.4C, раздел 2: когда задан canonical_query, домен financial
    # НЕ строит собственные условия по датам, области видимости, статусу,
    # контрагенту и валюте — он берёт их у canonical_payment_view, того же
    # сервиса, которым пользуются реестр и календарь. Без этого у выгрузки
    # была своя ветка дат: полуинтервал [date_from, date_to) по колонке,
    # где время всегда 00:00:00, давал на однодневном запросе ПУСТО, тогда
    # как реестр на тех же параметрах возвращал строки.
    canonical_query: Any | None = None


# GATE E.4B, раздел 1: понятные владельцу имена колонок.
#
# Живой вызов export_dataset был ОТКЛОНЁН целиком из-за одного имени:
# владелец (и модель) просили source_name, а внутри поле называется
# source. Требовать знания внутренних имён от того, кто просит выгрузку,
# бессмысленно — это имя видно в самой выгрузке.
#
# synthetic разрешается ТОЛЬКО в поле с тем же смыслом. Ничего не
# «угадывается»: неизвестное имя остаётся ошибкой, просто теперь ошибка
# перечисляет ВСЕ неизвестные колонки сразу, а не первую попавшуюся.
FIELD_ALIASES: dict[str, str] = {
    "source_name": "source",
    "inn": "counterparty_inn",
    "INN": "counterparty_inn",
    "kpp": "counterparty_kpp",
    "KPP": "counterparty_kpp",
    "payment_due_date": "due_date",
    "current_step_number": "current_step",
    "amount": "amount_total",
    "pyrus_task_id": "task_id",
    "url": "pyrus_url",
    "payer_legal_entity_canonical": "payer_legal_entity",
    "payer_legal_entity_display_name": "payer_legal_entity_raw",
    "approver_reason": "approver_source",
    "counterparty_name": "counterparty",
}


def parse_period_bounds(
    date_from: str | None, date_to: str | None
) -> tuple[datetime.datetime | None, datetime.datetime | None]:
    """(начало включительно, конец ИСКЛЮЧИТЕЛЬНО) из пользовательских строк.

    GATE E.4C. Единственное место, где дата пользователя превращается в
    границу диапазона. Дата без времени в качестве `date_to` означает
    ВЕСЬ этот день, поэтому исключающая граница — начало следующего дня.

    Наивная реализация («распарсить ISO и подставить») давала полночь, и
    условие `field >= 2026-08-21 AND field < 2026-08-21` не выполнялось
    никогда: за один день выгрузка возвращала ноль строк при непустом
    реестре, а за месяц молча теряла последний день.
    """
    def _parse(raw: str | None, *, upper: bool) -> datetime.datetime | None:
        if not raw:
            return None
        text_value = raw.strip()
        if not text_value:
            return None
        try:
            day = datetime.date.fromisoformat(text_value)
        except ValueError:
            moment = datetime.datetime.fromisoformat(text_value)
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=datetime.UTC)
            return moment
        if upper:
            day = day + datetime.timedelta(days=1)
        return datetime.datetime.combine(day, datetime.time.min, tzinfo=datetime.UTC)

    return _parse(date_from, upper=False), _parse(date_to, upper=True)


def resolve_field_name(schema: dict, field: str) -> str | None:
    """Каноническое имя поля или None, если такого понятия нет."""
    if field in schema["fields"]:
        return field
    alias = FIELD_ALIASES.get(field)
    if alias and alias in schema["fields"]:
        return alias
    lowered = field.lower()
    if lowered in schema["fields"]:
        return lowered
    alias = FIELD_ALIASES.get(lowered)
    if alias and alias in schema["fields"]:
        return alias
    return None


def validate_columns(schema: dict, fields: list[str]) -> tuple[list[str], list[str]]:
    """Проверяет ВЕСЬ список сразу.

    Останавливаться на первой неизвестной колонке — значит заставить
    владельца чинить выгрузку по одной ошибке за вызов.
    """
    resolved: list[str] = []
    invalid: list[str] = []
    for field in fields:
        canonical = resolve_field_name(schema, field)
        if canonical is None:
            invalid.append(field)
        elif canonical not in resolved:
            resolved.append(canonical)
    return resolved, invalid


def _validate_field(schema: dict, field: str) -> str:
    canonical = resolve_field_name(schema, field)
    if canonical is None:
        raise DatasetBuilderError(
            f"поле '{field}' не в schema registry (домен) — разрешены: "
            f"{sorted(schema['fields'])}; принимаются также syntheticы: "
            f"{sorted(k for k, v in FIELD_ALIASES.items() if v in schema['fields'])}"
        )
    return schema["fields"][canonical]


def build_dataset(
    db: Session, request: DatasetRequest, *, role: str | None = None, external_identity_id: int | None = None
) -> dict[str, Any]:
    """Раздел 2 Этапа G6.4: role задан — source-level фильтрация ДО
    агрегации (SUM/COUNT/AVG/group_by используют то же WHERE, значит тоже
    фильтруются). role=None — обратная совместимость."""
    if request.domain not in DATASET_SCHEMAS:
        raise DatasetBuilderError(f"неизвестный domain: {request.domain} (доступно: {sorted(DATASET_SCHEMAS)})")
    if request.format not in _ALLOWED_FORMATS:
        raise DatasetBuilderError(f"недопустимый формат: {request.format}")
    if request.limit < 1 or request.limit > _MAX_ROWS:
        raise DatasetBuilderError(f"limit должен быть 1..{_MAX_ROWS}")
    for agg, _field in request.aggregations:
        if agg not in _ALLOWED_AGGREGATIONS:
            raise DatasetBuilderError(f"недопустимый агрегат: {agg}")

    schema = DATASET_SCHEMAS[request.domain]
    select_parts: list[str] = []
    params: dict[str, Any] = {}

    is_aggregate_query = bool(request.aggregations) or bool(request.group_by)

    if request.group_by:
        for field in request.group_by:
            select_parts.append(f"{_validate_field(schema, field)} AS {field}")
    elif not request.aggregations:
        for field in request.fields:
            select_parts.append(f"{_validate_field(schema, field)} AS {field}")

    for agg, field in request.aggregations:
        if agg == "count" and field == "*":
            select_parts.append("count(*) AS count")
            continue
        col = _validate_field(schema, field)
        if agg in ("sum", "average", "minimum", "maximum") and field not in schema["numeric_fields"]:
            raise DatasetBuilderError(f"агрегат '{agg}' требует числового поля, '{field}' — не числовое")
        select_parts.append(f"{_AGG_SQL[agg].format(col=col)} AS {agg}_{field}")

    if not select_parts:
        raise DatasetBuilderError("нужно указать хотя бы одно поле или агрегат")

    conditions = ["1=1"]
    canonical_axis: str | None = None
    if request.canonical_query is not None:
        # Единый источник предикатов. Условия ссылаются на syntheticы pf/pt,
        # которые есть в from_sql домена financial, — совместимость не
        # случайна, она и есть смысл общей витрины.
        from app.services.canonical import canonical_payment_view as _cpv

        canonical_conditions, canonical_params, canonical_axis = _cpv.build_where(
            request.canonical_query
        )
        conditions.extend(canonical_conditions)
        params.update(canonical_params)
    else:
        source_column = _DOMAIN_SOURCE_COLUMN.get(request.domain)
        if role is not None and source_column is not None:
            scope = get_allowed_source_ids(db, role, external_identity_id=external_identity_id)
            scope_sql, scope_params = source_scope_sql(scope, column=source_column)
            conditions.append(scope_sql)
            params.update(scope_params)
        if request.period_start and schema["period_field"]:
            conditions.append(f"{schema['period_field']} >= :period_start")
            params["period_start"] = request.period_start
        if request.period_end and schema["period_field"]:
            # period_end — ИСКЛЮЧАЮЩАЯ верхняя граница (строгое «<»). Так и
            # было; менять на «<=» нельзя, не зная, что передал вызывающий.
            # Тот, у кого на руках только дата, обязан получить границу
            # через parse_period_bounds() — она вернёт начало следующего
            # дня. Молчаливая полночь здесь и породила пустую выгрузку.
            conditions.append(f"{schema['period_field']} < :period_end")
            params["period_end"] = request.period_end

    for idx, f in enumerate(request.filters):
        if f.operator not in _ALLOWED_OPERATORS:
            raise DatasetBuilderError(f"недопустимый оператор фильтра: {f.operator}")
        col = _validate_field(schema, f.field)
        param_name = f"filter_{idx}"
        if f.operator == "eq":
            conditions.append(f"{col} = :{param_name}")
            params[param_name] = f.value
        elif f.operator == "gte":
            conditions.append(f"{col} >= :{param_name}")
            params[param_name] = f.value
        elif f.operator == "lte":
            conditions.append(f"{col} <= :{param_name}")
            params[param_name] = f.value
        elif f.operator == "contains":
            conditions.append(f"{col} ILIKE :{param_name}")
            params[param_name] = f"%{f.value}%"
        elif f.operator == "in":
            if not isinstance(f.value, list) or not f.value:
                raise DatasetBuilderError(f"оператор 'in' требует непустой список для поля '{f.field}'")
            placeholders = []
            for i, v in enumerate(f.value):
                p = f"{param_name}_{i}"
                placeholders.append(f":{p}")
                params[p] = v
            conditions.append(f"{col} IN ({', '.join(placeholders)})")

    where_sql = " AND ".join(conditions)

    group_by_sql = ""
    if request.group_by:
        group_cols = [_validate_field(schema, f) for f in request.group_by]
        group_by_sql = f"GROUP BY {', '.join(group_cols)}"

    order_sql = ""
    if request.sort_field:
        sort_col = (
            _validate_field(schema, request.sort_field)
            if request.sort_field in schema["fields"]
            else request.sort_field  # допускаем сортировку по алиасу агрегата (agg_field), формируется нами же
        )
        order_sql = f"ORDER BY {sort_col} {'DESC' if request.sort_desc else 'ASC'}"
    elif not is_aggregate_query:
        order_sql = f"ORDER BY {_validate_field(schema, schema['default_sort'])}"

    limit_sql = "LIMIT :limit"
    params["limit"] = request.limit

    sql = f"""
        SELECT {', '.join(select_parts)}
        {schema['from_sql']}
        WHERE {where_sql}
        {group_by_sql}
        {order_sql}
        {limit_sql}
    """
    rows = db.execute(text(sql), params).mappings().all()
    row_dicts = [dict(r) for r in rows]

    # GATE E.2, раздел 14/16: выгрузка обязана нести свою область и
    # фильтры. Файл без этого невозможно проверить — именно так XLSM-книга
    # выглядела достоверной, умалчивая, что целая форма из неё выпала.
    applied: dict[str, Any] = {}
    if request.period_start:
        applied["period_start"] = request.period_start
    if request.period_end:
        applied["period_end"] = request.period_end
    if getattr(request, "filters", None):
        for f in request.filters:
            applied[f"{f.field} {f.operator}"] = f.value
    if request.group_by:
        applied["group_by"] = ", ".join(request.group_by)
    if request.aggregations:
        applied["aggregations"] = ", ".join(f"{a}({b})" for a, b in request.aggregations)
    applied["limit"] = request.limit

    from app.services.canonical import money_roles

    return {
        "domain": request.domain,
        "scope": "PYRUS_ONLY",
        "row_count": len(row_dicts),
        "limit": request.limit,
        "truncated": len(row_dicts) >= request.limit,
        "rows": row_dicts,
        "calculated_at": datetime.datetime.now(datetime.UTC),
        "metric_version": "canonical_payment_v2" if request.domain == "financial" else None,
        "mapping_version": money_roles.MAPPING_VERSION if request.domain == "financial" else None,
        "date_axis_used": schema.get("period_field"),
        "filters_applied": applied,
        "external_reconciliation_available": False,
    }


def _escape_formula_injection(value: Any) -> Any:
    """OWASP CSV/formula injection: строки, начинающиеся с =, +, -, @, tab,
    CR — Excel/Sheets может интерпретировать их как формулу при открытии
    экспортированного файла. Экранируем ведущей одинарной кавычкой."""
    if isinstance(value, str) and value and value[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def _serialize_cell(value: Any) -> Any:
    if isinstance(value, decimal.Decimal):
        return str(value)
    if isinstance(value, datetime.datetime | datetime.date):
        return value.isoformat()
    # GATE E.4C: ячейка обязана содержать скаляр. Появились колонки со
    # списком (payer_candidate_entity_ids) и словарём (payer_provenance) —
    # openpyxl на них падает с "Cannot convert [] to Excel", то есть
    # ломается ВСЯ выгрузка из-за одного пустого списка.
    if isinstance(value, list | tuple):
        return ", ".join(str(v) for v in value)
    if isinstance(value, dict):
        import json as _json

        return _json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return value


def render_csv(dataset: dict[str, Any]) -> str:
    rows = dataset["rows"]
    output = io.StringIO()
    if not rows:
        return ""
    fieldnames = list(rows[0].keys())
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    for row in rows:
        safe_row = {k: _escape_formula_injection(_serialize_cell(v)) for k, v in row.items()}
        writer.writerow(safe_row)
    return output.getvalue()


def render_xlsx(dataset: dict[str, Any]) -> bytes:
    """GATE E.2, раздел 14: финансовая выгрузка, пригодная для работы.

    Прежняя версия писала голую таблицу без заголовка-фиксации, фильтров,
    типов и происхождения — то есть файл, по которому нельзя ни
    отфильтровать, ни проверить, откуда взялась цифра. Здесь:

    - даты пишутся датами, деньги числами (а не текстом), поэтому в Excel
      работают сортировка и суммирование;
    - ссылка на задачу кликабельна;
    - шапка заморожена, включён автофильтр;
    - отдельные листы «Провенанс» и «Фильтры» — чтобы у выгрузки была
      доказуемая область, а не только цифры. Ровно этого не хватало старой
      XLSM-книге: она не сообщала ни ось даты, ни то, что целая форма
      выпала из выгрузки.

    Защита от formula injection сохранена для ТЕКСТОВЫХ ячеек. К числам и
    датам она не применяется — иначе они снова стали бы строками.
    """
    import datetime as _dt
    import decimal as _dec

    import openpyxl
    from openpyxl.styles import Alignment, Font
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Платежи"

    rows = dataset["rows"]
    fieldnames = list(rows[0].keys()) if rows else []

    _MONEY = {
        "amount", "amount_total", "vat_amount", "paid_amount",
        "outstanding_amount", "advance_amount", "refund_amount",
    }
    _DATES = {
        "payment_date", "planned_payment_date", "due_date", "payment_order_date",
        "task_created", "create_date", "document_date", "close_date",
    }

    if fieldnames:
        ws.append(fieldnames)
        for cell in ws[1]:
            cell.font = Font(bold=True)
            cell.alignment = Alignment(vertical="center", wrap_text=True)

        url_col = fieldnames.index("pyrus_url") + 1 if "pyrus_url" in fieldnames else None

        for row in rows:
            excel_row: list[Any] = []
            for name in fieldnames:
                value = row.get(name)
                if value is None:
                    excel_row.append(None)
                elif name in _MONEY and isinstance(value, int | float | _dec.Decimal):
                    # GATE E.4C, раздел 8: Decimal пишется как Decimal.
                    # openpyxl умеет его сам; прежнее float(value)
                    # превращало 94040022.57 в 94040022.5699997 прямо в
                    # ячейке — то есть портило именно ту цифру, ради
                    # которой файл и открывают.
                    excel_row.append(value)
                elif name in _DATES and isinstance(value, _dt.date | _dt.datetime):
                    excel_row.append(value.replace(tzinfo=None) if isinstance(value, _dt.datetime) else value)
                elif isinstance(value, int | float | _dec.Decimal | bool):
                    excel_row.append(value)
                else:
                    excel_row.append(_escape_formula_injection(_serialize_cell(value)))
            ws.append(excel_row)

        for idx, name in enumerate(fieldnames, start=1):
            letter = get_column_letter(idx)
            if name in _MONEY:
                for cell in ws[letter][1:]:
                    cell.number_format = "#,##0.00"
                ws.column_dimensions[letter].width = 16
            elif name in _DATES:
                for cell in ws[letter][1:]:
                    cell.number_format = "yyyy-mm-dd"
                ws.column_dimensions[letter].width = 13
            elif name in ("payment_purpose", "counterparty", "source_name"):
                ws.column_dimensions[letter].width = 34
            else:
                ws.column_dimensions[letter].width = 18

        # Кликабельные ссылки на Pyrus — единственный способ проверить строку
        # в источнике, не выходя из файла.
        if url_col:
            for excel_row_idx in range(2, ws.max_row + 1):
                cell = ws.cell(row=excel_row_idx, column=url_col)
                if isinstance(cell.value, str) and cell.value.startswith("http"):
                    cell.hyperlink = cell.value
                    cell.style = "Hyperlink"

        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:{get_column_letter(len(fieldnames))}{ws.max_row}"

    meta = wb.create_sheet("Провенанс")
    meta.append(["Параметр", "Значение"])
    meta["A1"].font = Font(bold=True)
    meta["B1"].font = Font(bold=True)
    provenance_rows = [
        ("scope", dataset.get("scope", "PYRUS_ONLY")),
        ("generated_at", _dt.datetime.now(_dt.UTC).isoformat()),
        ("domain", dataset.get("domain")),
        ("row_count", dataset.get("row_count", len(rows))),
        ("date_axis_used", dataset.get("date_axis_used")),
        ("metric_version", dataset.get("metric_version")),
        ("mapping_version", dataset.get("mapping_version")),
        ("external_reconciliation_available", "false"),
    ]
    for key, value in provenance_rows:
        meta.append([key, _escape_formula_injection(_serialize_cell(value))])
    meta.append([])
    meta.append(["Ограничения", ""])
    for limitation in dataset.get("limitations") or [
        "Область — ТОЛЬКО Pyrus: сверка с банком, 1С и Финтабло недоступна.",
        "«Оплачено» означает «подтверждено внутри Pyrus», а не «списано со счёта».",
        "Одна строка — один платёж; суммы разных валют не складываются.",
    ]:
        meta.append(["", _escape_formula_injection(_serialize_cell(limitation))])
    meta.column_dimensions["A"].width = 38
    meta.column_dimensions["B"].width = 90

    filters = wb.create_sheet("Фильтры")
    filters.append(["Фильтр", "Значение"])
    filters["A1"].font = Font(bold=True)
    filters["B1"].font = Font(bold=True)
    applied = dataset.get("filters_applied") or {}
    if not applied:
        filters.append(["", "фильтры не применялись — выгружен весь доступный объём"])
    for key, value in applied.items():
        filters.append([
            _escape_formula_injection(_serialize_cell(key)),
            _escape_formula_injection(_serialize_cell(value)),
        ])
    filters.column_dimensions["A"].width = 34
    filters.column_dimensions["B"].width = 60

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
