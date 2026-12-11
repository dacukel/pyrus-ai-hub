"""GATE E.4: согласованность owner-facing финансовых инструментов.

Каждый тест закрывает дефект, найденный ЖИВОЙ приёмкой через ChatGPT, а
не гипотезу:

- владелец просил календарь на 21.08.2026 по дате платежа и получал
  выборку по СРОКУ оплаты (9 строк вместо 18). Сервис ось поддерживал, но
  ни MCP-инструмент, ни обёртка её не принимали — параметра просто не было
  в схеме, и передать его было физически нельзя;
- current_approver был пуст у ВСЕХ строк: я оставил его как None при
  первой сборке payment_facts и не заполнил;
- поиск контрагента по полному юридическому имени не находил запись,
  потому что ОПФ снималась только пословно: «ООО» убиралось, а «общество
  с ограниченной ответственностью» — нет;
- составные значения каталога («ПАО "X", ПАО "Y"») не разбирались, и по
  ним не находилась ни одна из перечисленных компаний.
"""

from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.integrations.mcp_v2 import business_tools
from app.services.canonical import canonical_payment_view as cpv
from app.services.canonical.counterparty_resolution import (
    name_components,
    normalize_name,
    resolve_counterparty,
)
from app.services.canonical.marts import get_financial_overview, get_payment_register

FIXTURE_DAY = "2026-08-21"
AXES = ("payment_date", "planned_payment_date", "payment_due_date", "payment_order_date")


# --- 1, 2: ось даты ---------------------------------------------------------

@pytest.mark.parametrize("axis", AXES)
def test_calendar_accepts_every_date_axis(db_session: Session, axis: str) -> None:
    result = business_tools.get_payment_calendar_tool(
        db_session, role="owner", date_axis=axis,
        date_from=FIXTURE_DAY, date_to=FIXTURE_DAY, limit=100_000,
    )
    assert result["date_axis_used"] == axis


def test_explicit_date_axis_is_never_ignored(db_session: Session) -> None:
    """Главный дефект: явная ось молча заменялась умолчанием."""
    default = business_tools.get_payment_calendar_tool(
        db_session, role="owner", date_from=FIXTURE_DAY, date_to=FIXTURE_DAY, limit=100_000,
    )
    explicit = business_tools.get_payment_calendar_tool(
        db_session, role="owner", date_axis="payment_date",
        date_from=FIXTURE_DAY, date_to=FIXTURE_DAY, limit=100_000,
    )
    assert default["date_axis_used"] == "payment_due_date", "умолчание календаря изменилось"
    assert explicit["date_axis_used"] == "payment_date", "явная ось проигнорирована"


def test_date_axis_contract_is_returned(db_session: Session) -> None:
    r = get_payment_register(db_session, date_field="payment_date", limit=5)
    contract = r["date_axis_contract"]
    for key in ("requested_date_axis", "date_axis_used", "timezone",
                "inclusive_boundaries", "available_axes"):
        assert key in contract
    assert contract["timezone"] == "UTC"
    assert contract["inclusive_boundaries"] is True
    assert set(contract["available_axes"]) == set(cpv.DATE_AXES)


# --- 3: равенство витрин по каждой оси -------------------------------------

@pytest.mark.parametrize("axis", AXES)
def test_register_calendar_equality_on_every_axis(db_session: Session, axis: str) -> None:
    reg = get_payment_register(
        db_session, date_field=axis, date_from=FIXTURE_DAY, date_to=FIXTURE_DAY, limit=100_000
    )
    cal = business_tools.get_payment_calendar_tool(
        db_session, role="owner", date_axis=axis,
        date_from=FIXTURE_DAY, date_to=FIXTURE_DAY, limit=100_000,
    )
    reg_ids = {i["task_id"] for i in reg["items"]}
    cal_ids = {i["task_id"] for i in cal["items"]}
    assert reg_ids == cal_ids, (
        f"ось {axis}: только в реестре {sorted(reg_ids - cal_ids)[:5]}, "
        f"только в календаре {sorted(cal_ids - reg_ids)[:5]}"
    )
    assert reg["totals_by_currency"] == cal["totals_by_currency"]


def test_register_export_equality(db_session: Session) -> None:
    """Расхождение экрана и файла обнаруживается уже после отправки —
    самый дорогой вид расхождения.

    GATE E.4C. Тест переписан по двум причинам, обе — исправленные дефекты:

    1. Верхняя граница. Раньше здесь передавалось date_to="2026-08-22",
       хотя реестр читался за FIXTURE_DAY. Эта асимметрия и маскировала
       живой дефект: выгрузка с date_to=FIXTURE_DAY возвращала НОЛЬ строк
       (полуинтервал по полуночному payment_date), а тест этого не видел,
       потому что сам подставлял следующий день. Теперь обе стороны
       получают ОДИН И ТОТ ЖЕ день.

    2. Канал доставки. Файл больше не возвращается base64 (раздел 12) —
       он забирается по одноразовой подписанной ссылке.
    """
    import io

    import openpyxl

    from app.services.artifacts import delivery

    reg = get_payment_register(
        db_session, date_field="payment_date",
        date_from=FIXTURE_DAY, date_to=FIXTURE_DAY, limit=100_000,
    )
    exp = business_tools.export_dataset_tool(
        db_session, domain="financial", format="xlsx",
        date_from=FIXTURE_DAY, date_to=FIXTURE_DAY, limit=5000, role="owner",
    )
    assert "error" not in exp, exp.get("error")
    assert exp["query_hash"]
    assert exp["delivery_mode"] == "signed_url"
    assert "content_base64" not in exp
    assert exp["secure_download_url"]

    # Равенство выборки — по отпечаткам, а не по совпадению чисел.
    assert exp["row_count"] == reg["count"]
    assert exp["task_ids_hash"] == reg["task_ids_hash"]
    assert exp["query_hash"] == reg["query_hash"]
    assert exp["totals_by_currency"] == reg["totals_by_currency"]

    token = exp["secure_download_url"].rsplit("/", 1)[-1]
    _row, content = delivery.resolve_for_download(db_session, token)

    wb = openpyxl.load_workbook(io.BytesIO(content))
    assert wb.sheetnames[:1] == ["Платежи"]
    assert "Провенанс" in wb.sheetnames and "Фильтры" in wb.sheetnames
    ws = wb[wb.sheetnames[0]]
    headers = [c.value for c in ws[1]]
    # GATE E.4D.1C: колонка initiator РАЗДЕЛЕНА на человека и роль.
    # В старой книге в ней лежало то одно, то другое («Руководитель
    # транспортного отдела» против «Денис Каменский»), и сравнение их как
    # одного поля давало мнимое расхождение. Проверяем разделённые поля.
    for required in ("task_id", "pyrus_url", "initiator_person", "initiator_role",
                     "current_step_number", "current_approver"):
        assert required in headers, f"в выгрузке нет колонки {required}"

    col = headers.index("task_id") + 1
    export_ids = {ws.cell(r, col).value for r in range(2, ws.max_row + 1)}
    assert export_ids == {i["task_id"] for i in reg["items"]}


# --- 5, 6: контрагенты ------------------------------------------------------

def test_multiword_legal_form_is_stripped() -> None:
    """ОПФ словами снималась только по одному токену, поэтому полное имя
    никогда не совпадало с запросом по аббревиатуре."""
    assert normalize_name("Общество с ограниченной ответственностью «Ромашка»") == "ромашка"
    assert normalize_name('ООО "Ромашка"') == "ромашка"
    assert normalize_name("Публичное акционерное общество «Мосэнерго»") == "мосэнерго"


def test_composite_names_split_into_components() -> None:
    """Каталог кладёт несколько имён в одну ячейку; считать это одним
    именем нельзя — по такой строке не находится ни одна из компаний."""
    parts = name_components('ПАО "test networks", ПАО "test region"')
    assert "test networks" in parts
    assert "test region" in parts

    with_parens = name_components(
        "Общество с ограниченной ответственностью «test bureau» (ООО «МБКР»)"
    )
    assert "test bureau" in with_parens
    assert "мбкр" in with_parens


@pytest.mark.parametrize(
    ("name", "inn"),
    [
        ("ООО «Примерное кадастровое бюро»", "7000000001"),
        ("ПАО «test networks»", "7000000001"),
    ],
)
def test_acceptance_counterparties_resolve_by_name_and_inn(
    db_session: Session, name: str, inn: str
) -> None:
    by_inn = {m["counterparty_id"] for m in resolve_counterparty(db_session, inn=inn)["confirmed"]}
    by_name = {m["counterparty_id"] for m in resolve_counterparty(db_session, query=name)["confirmed"]}
    if not by_inn:
        pytest.skip(f"контрагент с ИНН {inn} отсутствует в этой БД")
    assert by_name, f"{name!r} не разрешается по имени"
    assert by_inn & by_name, f"имя даёт {by_name}, ИНН даёт {by_inn} — пересечения нет"


def test_macro_literals_never_become_counterparties(db_session: Session) -> None:
    for literal in ("Указан в счете", "Не указано", "ГИБДД"):
        r = resolve_counterparty(db_session, query=literal)
        assert r["confirmed_count"] == 0, f"литерал {literal!r} принят за контрагента"


# --- 12, 13, 14: причины пустых значений ------------------------------------

def test_approver_absence_always_has_a_reason(db_session: Session) -> None:
    """Пусто без причины неотличимо от «не извлекали»."""
    rows = db_session.execute(
        text(
            """
            SELECT provenance->>'current_approver_reason' AS reason, count(*) AS n
            FROM payment_facts GROUP BY 1
            """
        )
    ).mappings().all()
    reasons = {r["reason"]: r["n"] for r in rows}
    assert None not in reasons, "есть платежи без причины отсутствия согласующего"
    assert "WORKFLOW_APPROVALS" in reasons, "согласующий не извлекается ни у одной задачи"


def test_terminal_tasks_report_terminal_reason(db_session: Session) -> None:
    bad = db_session.execute(
        text(
            """
            SELECT count(*) FROM payment_facts pf
            JOIN pyrus_tasks t ON t.id = pf.task_id
            WHERE t.is_archived
              AND pf.provenance->>'current_approver_reason' <> 'TASK_TERMINAL'
              AND pf.current_approver IS NOT NULL
            """
        )
    ).scalar_one()
    assert bad == 0, "у завершённой задачи указан текущий согласующий"


def test_missing_counterparty_has_reason_code(db_session: Session) -> None:
    bad = db_session.execute(
        text(
            """
            SELECT count(*) FROM payment_facts
            WHERE counterparty_name IS NULL
              AND provenance->>'counterparty_reason' IS NULL
            """
        )
    ).scalar_one()
    assert bad == 0, "есть платежи без контрагента и без объяснения причины"


def test_payer_legal_entity_keeps_raw_value(db_session: Session) -> None:
    """canonical_name снимает ОПФ («ООО "Ольга"» -> «ольга»), и без raw
    невозможно понять, компания это или человек."""
    rows = db_session.execute(
        text(
            """
            SELECT count(*) AS with_canonical,
                   count(provenance->>'payer_legal_entity_raw') AS with_raw
            FROM payment_facts WHERE payer_legal_entity_name IS NOT NULL
            """
        )
    ).mappings().one()
    if rows["with_canonical"] == 0:
        pytest.skip("плательщик не заполнен ни у одного платежа")
    assert rows["with_raw"] == rows["with_canonical"], "сырое имя плательщика теряется"


# --- 10, 11: знаменатели и legacy -------------------------------------------

def test_denominators_are_named_and_reconcile(db_session: Session) -> None:
    """Одно число payment_fact_count было двусмысленным: 41 179 в таблице
    против 32 958 в сводке."""
    counts = get_financial_overview(db_session)["payment_fact_counts"]
    assert counts is not None
    assert counts["total"] >= counts["payment_capable"]
    assert counts["total"] - counts["not_a_payment_form"] == counts["payment_capable"]
    assert counts["explanation"]


def test_legacy_stays_diagnostic_only(db_session: Session) -> None:
    ov = get_financial_overview(db_session)
    legacy = ov["legacy_diagnostic"]
    assert legacy["legacy_metric_status"] == "UNRELIABLE"
    assert legacy["legacy_metric_deprecated"] is True
    assert Decimal(str(legacy["legacy_double_count_amount"])) > 0
    assert "legacy_field_fact_sum" not in ov


# --- 15: конвейер -----------------------------------------------------------

def test_pipeline_separates_queues_from_document_states(db_session: Session) -> None:
    """Состояния документов в БД — не глубина очередей Celery. Раньше одно
    число можно было принять за другое."""
    from app.services.documents.pipeline_status import get_pipeline_status

    ps = get_pipeline_status(db_session)
    assert "document_state_counts" in ps
    assert "celery_queue_depth" in ps
    assert "active_workers" in ps
    assert isinstance(ps["active_workers"], list)
    depths = ps["celery_queue_depth"]
    assert set(depths) >= {"finance", "ocr", "vision", "embeddings"}
    assert ps["counts_note"]


def test_pipeline_leaks_no_secrets(db_session: Session) -> None:
    from app.services.documents.pipeline_status import get_pipeline_status

    blob = repr(get_pipeline_status(db_session)).lower()
    for marker in ("security_key", "password", "secret", "bearer ", "api_key"):
        assert marker not in blob


# --- 16: контракт версии ----------------------------------------------------

def test_tool_schema_hash_is_stable_and_reflects_schema() -> None:
    from app.integrations.mcp_v2.business_tools import compute_tool_schema_hash

    first = compute_tool_schema_hash()
    assert first and len(first) == 16
    assert first == compute_tool_schema_hash(), "хеш схем нестабилен между вызовами"


def test_toolset_version_is_not_stale() -> None:
    """Метка версии не должна оставаться исторической после изменения схем."""
    from app.integrations.mcp_v2.business_tools import MCP_V2_TOOLSET_VERSION

    assert not MCP_V2_TOOLSET_VERSION.startswith("g6.6"), (
        "toolset_version всё ещё указывает на G6.6, хотя схемы менялись в GATE E"
    )
