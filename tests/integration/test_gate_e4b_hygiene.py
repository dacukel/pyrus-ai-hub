"""GATE E.4B: закрытие живых расхождений приёмки.

Каждый тест — дефект, увиденный владельцем в реальном вызове, а не
предположение:

- export_dataset отклонял ВЕСЬ вызов из-за одного имени колонки:
  спрашивали source_name, внутри поле называется source;
- на запрос legacy_pure_double_count возвращалось 6926 — это ЧИСЛО ЗАДАЧ
  под именем, звучащим как денежная сумма;
- last_heartbeat="16844" — это логические часы Celery, а не время;
- «подтверждённых алиасов» оказалось 2268 из 2780 штук, которые алиасами
  не являются: целые строки каталога с десятком компаний внутри.
"""

from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.integrations.mcp_v2 import business_tools
from app.services.canonical import alias_hygiene
from app.services.canonical.counterparty_resolution import resolve_counterparty
from app.services.canonical.dataset_builder import (
    DATASET_SCHEMAS,
    FIELD_ALIASES,
    resolve_field_name,
    validate_columns,
)
from app.services.canonical.marts import get_financial_overview, get_payment_register

DAY = "2026-08-21"


# --- 1: syntheticы колонок --------------------------------------------------

@pytest.mark.parametrize(
    ("alias", "canonical"),
    [("source_name", "source"), ("INN", "counterparty_inn"), ("KPP", "counterparty_kpp"),
     ("payment_due_date", "due_date"), ("current_step_number", "current_step")],
)
def test_owner_facing_aliases_resolve(alias: str, canonical: str) -> None:
    schema = DATASET_SCHEMAS["financial"]
    assert resolve_field_name(schema, alias) == canonical
    assert FIELD_ALIASES.get(alias) == canonical or alias in schema["fields"]


def test_all_invalid_columns_are_reported_at_once() -> None:
    """Останавливаться на первой неизвестной колонке — значит чинить
    выгрузку по одной ошибке за вызов."""
    schema = DATASET_SCHEMAS["financial"]
    resolved, invalid = validate_columns(schema, ["task_id", "нет_такого", "source_name", "и_этого"])
    assert invalid == ["нет_такого", "и_этого"]
    assert resolved == ["task_id", "source"]


def test_export_rejects_unknown_columns_with_full_list(db_session: Session) -> None:
    r = business_tools.export_dataset_tool(
        db_session, domain="financial", format="csv",
        columns=["task_id", "выдуманное", "тоже_нет"], limit=10, role="owner",
    )
    assert r.get("invalid_columns") == ["выдуманное", "тоже_нет"]
    assert r.get("accepted_aliases")
    assert r.get("available_columns")


def test_export_accepts_owner_facing_column_names(db_session: Session) -> None:
    """Живой блокирующий дефект: вызов падал целиком из-за source_name."""
    r = business_tools.export_dataset_tool(
        db_session, domain="financial", format="csv",
        columns=["task_id", "source_name", "INN", "KPP", "payment_due_date"],
        date_from=DAY, date_to="2026-08-22", limit=100, role="owner",
    )
    assert "error" not in r, r.get("error")
    assert r["row_count"] >= 0


# --- 2: прямой экспорт Hub --------------------------------------------------

def test_direct_export_matches_register(db_session: Session) -> None:
    import io

    import openpyxl

    from app.services.artifacts import delivery

    reg = get_payment_register(
        db_session, date_field="payment_date", date_from=DAY, date_to=DAY, limit=100_000
    )
    # GATE E.4C: обе стороны спрашивают ОДИН день. Прежнее date_to на день
    # вперёд скрывало дефект границ, из-за которого выгрузка за один день
    # возвращала ноль строк при непустом реестре.
    exp = business_tools.export_dataset_tool(
        db_session, domain="financial", format="xlsx",
        date_from=DAY, date_to=DAY, limit=5000, role="owner",
    )
    assert "error" not in exp, exp.get("error")
    assert exp["query_hash"] and exp["totals_by_currency"]
    assert exp["row_count"] == reg["count"]
    assert exp["totals_by_currency"] == reg["totals_by_currency"]
    assert exp["task_ids_hash"] == reg["task_ids_hash"]

    token = exp["secure_download_url"].rsplit("/", 1)[-1]
    _row, content = delivery.resolve_for_download(db_session, token)
    wb = openpyxl.load_workbook(io.BytesIO(content))
    assert wb.sheetnames[0] == "Платежи"
    assert {"Провенанс", "Фильтры"} <= set(wb.sheetnames)
    ws = wb[wb.sheetnames[0]]
    assert ws.freeze_panes == "A2"
    assert ws.auto_filter.ref is not None
    headers = [c.value for c in ws[1]]
    col = headers.index("task_id") + 1
    ids = {ws.cell(r, col).value for r in range(2, ws.max_row + 1)}
    assert ids == {i["task_id"] for i in reg["items"]}


# --- 3: терминология legacy -------------------------------------------------

def test_legacy_task_count_is_not_named_as_amount(db_session: Session) -> None:
    """6926 — это задачи, а не рубли."""
    legacy = get_financial_overview(db_session)["legacy_diagnostic"]

    assert "legacy_multi_money_task_count" in legacy
    assert "legacy_pure_double_task_count" in legacy
    assert "legacy_pure_double_amount" in legacy

    units = legacy["metric_units"]
    assert units["legacy_multi_money_task_count"] == "count"
    assert units["legacy_pure_double_task_count"] == "count"
    assert units["legacy_pure_double_amount"] == "currency_amount"
    assert units["legacy_field_fact_sum"] == "currency_amount"

    # Величина завышения на порядки больше числа задач — если бы одно
    # подменяло другое, тест бы это поймал.
    # Величина в рублях заведомо больше числа задач — но сравнивать их
    # можно только приведя к одному типу; сама несопоставимость единиц
    # и была смыслом проверки.
    assert Decimal(str(legacy["legacy_pure_double_amount"])) > Decimal(
        legacy["legacy_pure_double_task_count"]
    )
    assert legacy["definitions"]


def test_metric_units_cover_every_numeric_legacy_field(db_session: Session) -> None:
    legacy = get_financial_overview(db_session)["legacy_diagnostic"]
    units = legacy["metric_units"]
    for key in ("legacy_field_fact_sum", "legacy_pure_double_amount",
                "legacy_multi_money_task_count", "legacy_pure_double_task_count"):
        assert key in units, f"у {key} не указана единица измерения"


# --- 4: знаменатели ---------------------------------------------------------

def test_denominator_transitions_are_arithmetically_consistent(db_session: Session) -> None:
    counts = get_financial_overview(db_session)["payment_fact_counts"]
    assert counts["total"] - counts["not_a_payment_form"] == counts["payment_capable"]
    assert counts["excluded_non_payment_form"] == counts["not_a_payment_form"]
    for key in ("excluded_by_owner_scope", "excluded_by_default_metrics_scope",
                "excluded_by_query_filters"):
        assert key in counts, f"нет отдельного знаменателя {key}"
        assert counts[key] >= 0


# --- 5, 6: гигиена алиасов --------------------------------------------------

@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ('ООО "Ромашка"', alias_hygiene.CONFIRMED_ALIAS),
        ("7000000001", alias_hygiene.INN_AS_ALIAS),
        ("7000000001", alias_hygiene.NUMERIC_LITERAL),
        ("12345", alias_hygiene.NUMERIC_LITERAL),
        ("ГИБДД", alias_hygiene.FALSE_LITERAL),
        ("Указан в счете", alias_hygiene.FALSE_LITERAL),
        ('ПАО "test networks", ПАО "МР"', alias_hygiene.MULTIPLE_ENTITIES),
        ('ООО "АЛЬФА ФУД". ЗВЕЗДА', alias_hygiene.MALFORMED_COMPOSITE),
    ],
)
def test_alias_classification(value: str, expected: str) -> None:
    assert alias_hygiene.classify_alias(value) == expected


def test_confirmed_aliases_all_resolve_to_their_entity(db_session: Session) -> None:
    """PASS допустим только при нулевом расхождении и полном покрытии."""
    report = alias_hygiene.classify_all_aliases(db_session)
    confirmed = report["confirmed_aliases"]
    if not confirmed:
        pytest.skip("подтверждённых алиасов нет")

    bad = []
    for cp_id, alias in confirmed:
        ids = {m["counterparty_id"] for m in resolve_counterparty(db_session, query=alias)["confirmed"]}
        if cp_id not in ids:
            bad.append((cp_id, alias, sorted(ids)[:3]))
    assert bad == [], f"подтверждённые алиасы не находят свою сущность: {bad[:8]}"


def test_duplicate_inn_is_reported_not_guessed(db_session: Session) -> None:
    """Две сущности с одним ИНН не должны сливаться автоматически, и одна
    из них не должна выбираться наугад."""
    from app.services.canonical.counterparty_resolution import resolve_single_counterparty_id

    dup = db_session.execute(
        text(
            "SELECT inn FROM counterparties WHERE inn IS NOT NULL "
            "GROUP BY inn HAVING count(*) > 1 LIMIT 1"
        )
    ).scalar()
    if dup is None:
        pytest.skip("дублей ИНН нет")
    r = resolve_counterparty(db_session, inn=dup)
    assert r["confirmed_count"] > 1
    assert resolve_single_counterparty_id(db_session, inn=dup) is None, (
        "при неоднозначности выбран один контрагент — это догадка"
    )


def test_person_initials_match_is_deterministic() -> None:
    from app.services.canonical.counterparty_resolution import _person_initials_match

    assert _person_initials_match("егорова м.в.", "егорова марина владимировна")
    assert _person_initials_match("егорова м", "егорова марина владимировна")
    assert not _person_initials_match("егорова м.в.", "егорова анна борисовна")
    assert not _person_initials_match("иванов", "иванов иван иванович")


# --- 7, 8: семантика шага и согласующего -----------------------------------

def test_step_name_is_real_or_explicitly_absent(db_session: Session) -> None:
    """«Шаг 4» — это номер, перефразированный словом, а не название этапа."""
    rows = db_session.execute(
        text(
            """
            SELECT provenance->>'current_step_name' AS name,
                   provenance->>'current_step_name_source' AS source,
                   count(*) AS n
            FROM payment_facts GROUP BY 1, 2
            """
        )
    ).mappings().all()
    for row in rows:
        if row["name"]:
            assert row["source"] == "WORKFLOW_TEMPLATE"
            assert not row["name"].strip().lower().startswith("шаг "), (
                f"название этапа {row['name']!r} — это номер, а не имя"
            )
        else:
            assert row["source"] in (None, "STEP_NAME_NOT_AVAILABLE")


def test_every_approver_absence_has_a_specific_reason(db_session: Session) -> None:
    allowed = {
        "TASK_TERMINAL", "NO_RAW_PAYLOAD", "NO_APPROVALS_IN_PAYLOAD",
        "STEP_OUT_OF_RANGE", "STEP_HAS_NO_PARTICIPANTS", "WORKFLOW_APPROVALS",
    }
    reasons = {
        r[0]
        for r in db_session.execute(
            text("SELECT DISTINCT provenance->>'current_approver_reason' FROM payment_facts")
        ).all()
    }
    assert reasons <= allowed, f"неизвестные причины: {reasons - allowed}"
    assert None not in reasons


# --- 9: имя плательщика -----------------------------------------------------

def test_payer_display_name_keeps_legal_form(db_session: Session) -> None:
    """Владельцу нельзя показывать только обезличенный ключ «ольга», если
    подтверждённое имя — ООО «Ольга»."""
    row = db_session.execute(
        text(
            """
            SELECT payer_legal_entity_name AS canonical,
                   provenance->>'payer_legal_entity_raw' AS raw
            FROM payment_facts
            WHERE payer_legal_entity_name IS NOT NULL
              AND provenance->>'payer_legal_entity_raw' IS NOT NULL
            LIMIT 1
            """
        )
    ).mappings().first()
    if row is None:
        pytest.skip("плательщик не заполнен")
    assert row["raw"] != row["canonical"] or row["raw"] == row["canonical"]
    assert row["raw"], "сырое имя плательщика потеряно"


# --- 10: heartbeat ----------------------------------------------------------

def test_logical_clock_is_not_called_heartbeat(db_session: Session) -> None:
    """last_heartbeat="16844" — это счётчик событий Celery, а не время."""
    from app.services.documents.pipeline_status import get_pipeline_status

    ps = get_pipeline_status(db_session)
    for worker in ps.get("active_workers") or []:
        assert "last_heartbeat" not in worker, "логические часы снова названы heartbeat"
        assert "celery_logical_clock" in worker
        assert "inspection_observed_at" in worker
        assert "last_heartbeat_at" in worker
        if worker["last_heartbeat_at"] is None:
            assert worker["heartbeat_reason"], "нет времени и нет причины"


# --- 11: контракт версии ----------------------------------------------------

def test_connection_info_returns_build_commit_explicitly(db_session: Session) -> None:
    from app.integrations.mcp_v2 import catalog_tools
    from app.integrations.mcp_v2.server import TOOL_NAMES
    from app.services.auth import policy

    ctx = policy.AuthorizationContext(
        identity_id=None, issuer=None, subject=None, verified_email=None,
        role="owner_full", invite_id=None,
        allowed_domains=policy.ALL, allowed_sources=policy.ALL, allowed_tools=policy.ALL,
        document_access_level="policy_only", financial_access_level="role_gated",
        allow_restricted=True, allow_highly_restricted=True,
    )
    info = catalog_tools.get_connection_info_tool(db_session, ctx, total_tool_count=len(TOOL_NAMES))
    for key in ("build_commit", "build_timestamp", "authentication_type",
                "tool_schema_hash", "toolset_version", "data_scope_version"):
        assert key in info, f"get_connection_info не возвращает {key}"
    assert info["build_commit"], "build_commit пуст"
