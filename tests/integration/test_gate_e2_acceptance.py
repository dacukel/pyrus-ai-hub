"""GATE E.2, раздел 20: приёмочные тесты канонического финансового слоя.

Все проверки идут по РЕАЛЬНЫМ production-данным. Синтетика здесь не
годится: проверяется не «работает ли код на трёх строках», а сходится ли
Hub с фактическим Pyrus и с историческими выгрузками.

Контрольные величины (1096 строк XLSM, 8 платежей ИП Иванов на 643 130,00)
получены АВТОМАТИЧЕСКИ из REDACTED-книги и из БД, а не переписаны со
скриншота.
"""

import datetime
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.canonical import canonical_payment_view as cpv
from app.services.canonical import money_roles
from app.services.canonical.counterparty_resolution import (
    CONFIRMED_METHODS,
    METHOD_PROBABLE,
    resolve_counterparty,
)
from app.services.canonical.marts import (
    get_financial_overview,
    get_payment_calendar,
    get_payment_register,
)

NUSS_INN = "7000000001"
NUSS_FROM = "2026-07-03"
NUSS_TO = "2026-07-23"

# Ровно те задачи, что даёт XLSM-книга по ИП Иванов в этом окне (получены
# разбором REDACTED-копии; 9-я строка окна — платёж ДРУГОМУ получателю, где
# Иванов лишь согласующий, поэтому её здесь нет).
NUSS_XLSM_TASK_IDS = [
    7000000001, 7000000001, 7000000001, 7000000001, 7000000001, 7000000001,
    7000000001, 7000000001,
]
NUSS_XLSM_TOTAL = 643130.00


# --- 2, 3, 6: контрагент и его алиасы -------------------------------------

def test_inn_finds_the_counterparty(db_session: Session) -> None:
    r = resolve_counterparty(db_session, inn=NUSS_INN)
    assert r["confirmed_count"] == 1
    assert r["confirmed"][0]["inn"] == NUSS_INN
    assert r["confirmed"][0]["match_method"] == "inn"


@pytest.mark.parametrize(
    "alias",
    ["ИП Иванов Алексей", "Иванов Алексей", "ИП Иванов Алексей Сергеевич",
     "Иванов Алексей Сергеевич", "  ИП   Иванов  Test User  "],
)
def test_all_name_aliases_resolve_to_one_entity(db_session: Session, alias: str) -> None:
    """Живой дефект: по ИНН платежи находились, по имени — ноль."""
    by_inn = resolve_counterparty(db_session, inn=NUSS_INN)
    expected_id = by_inn["confirmed"][0]["counterparty_id"]

    r = resolve_counterparty(db_session, query=alias)
    assert r["confirmed_count"] >= 1, f"алиас {alias!r} не разрешился ни во что"
    ids = {m["counterparty_id"] for m in r["confirmed"]}
    assert ids == {expected_id}, f"алиас {alias!r} указал на {ids}, ожидался {expected_id}"
    assert r["confirmed"][0]["match_method"] in CONFIRMED_METHODS


def test_single_surname_is_probable_not_confirmed(db_session: Session) -> None:
    """«Иванов» без имени — кандидат, а не подтверждённая личность.
    Приписывать платежи по одной фамилии нельзя."""
    r = resolve_counterparty(db_session, query="иванов")
    assert r["confirmed_count"] == 0
    assert r["probable_count"] >= 1
    assert all(m["match_method"] == METHOD_PROBABLE for m in r["probable"])


def test_nuss_payment_window_matches_xlsm(db_session: Session) -> None:
    """Контрольный кейс раздела 6: Hub обязан вернуть тот же набор задач и
    ту же сумму, что историческая выгрузка."""
    r = resolve_counterparty(db_session, inn=NUSS_INN)
    cp_id = r["confirmed"][0]["counterparty_id"]

    register = get_payment_register(
        db_session, date_field="payment_date",
        date_from=NUSS_FROM, date_to=NUSS_TO,
        counterparty_id=cp_id, limit=10_000,
    )
    hub_ids = {i["task_id"] for i in register["items"]}
    assert hub_ids == set(NUSS_XLSM_TASK_IDS), (
        f"лишние: {sorted(hub_ids - set(NUSS_XLSM_TASK_IDS))}, "
        f"недостающие: {sorted(set(NUSS_XLSM_TASK_IDS) - hub_ids)}"
    )
    # GATE E.4C: сравнение точное — деньги больше не проходят через float.
    total = Decimal(str(register["totals_by_currency"].get("RUB", "0")))
    assert total == Decimal(str(NUSS_XLSM_TOTAL)), f"{total} != {NUSS_XLSM_TOTAL}"


def test_nuss_lookup_by_name_gives_same_payments_as_by_inn(db_session: Session) -> None:
    """Смысл исправления: имя и ИНН обязаны вести к одним деньгам."""
    by_name = resolve_counterparty(db_session, query="ИП Иванов Алексей")
    by_inn = resolve_counterparty(db_session, inn=NUSS_INN)
    assert by_name["confirmed"][0]["counterparty_id"] == by_inn["confirmed"][0]["counterparty_id"]


# --- 4, 5, 6, 16, 17: реальные задачи и формы ------------------------------

def test_legacy_named_form_is_still_active(db_session: Session) -> None:
    """Форма 700001 называется «НЕ ИСПОЛЬЗОВАТЬ! …», но остаётся крупнейшим
    источником платежей. Имя формы — не признак неактуальности."""
    row = db_session.execute(
        text(
            """
            SELECT (SELECT count(*) FROM pyrus_tasks WHERE form_id = 700001) AS tasks,
                   (SELECT count(*) FROM payment_facts WHERE form_id = 700001) AS payments,
                   (SELECT name FROM pyrus_sources WHERE pyrus_source_id = '700001') AS name
            """
        )
    ).mappings().one()
    assert row["tasks"] > 10_000
    assert row["payments"] > 10_000
    assert "НЕ ИСПОЛЬЗОВАТЬ" in (row["name"] or "")


#: OWNER FEEDBACK SPRINT 1. Сумма задачи #7000000001 изменена в Pyrus
#: 27.08.2026 16:25 с 400000 на 300000 (НДС 36363.64 -> 27272.73) —
#: изменение подтверждено двумя событиями field_updates в сыром ответе
#: Pyrus. Фикстура держала значение от 25.08 и проходила ровно потому, что
#: витрина отставала на шесть суток: тест утверждал устаревшее число, а не
#: проверял расчёт. После выборочной пересборки витрина отражает текущее
#: значение, и ожидание приведено к нему.
@pytest.mark.parametrize(
    ("pyrus_task_id", "expected_amount", "expected_vat"),
    [(7000000001, 1000.00, None), (7000000001, 300000.00, 27272.73)],
)
def test_acceptance_fixture_amounts(
    db_session: Session, pyrus_task_id: int, expected_amount: float, expected_vat: float | None
) -> None:
    row = db_session.execute(
        text(
            """
            SELECT pf.amount_total, pf.vat_amount, pf.currency, pf.amount_resolution_status
            FROM payment_facts pf JOIN pyrus_tasks t ON t.id = pf.task_id
            WHERE t.pyrus_task_id = :tid
            """
        ),
        {"tid": pyrus_task_id},
    ).mappings().one()
    assert float(row["amount_total"]) == expected_amount
    assert row["currency"] == "RUB"
    if expected_vat is None:
        assert row["vat_amount"] is None
    else:
        assert float(row["vat_amount"]) == expected_vat
        # НДС не прибавлен второй раз к сумме, которая уже с НДС.
        assert float(row["amount_total"]) != expected_amount + expected_vat


def test_task_ids_are_real_pyrus_ids_and_links_point_at_them(db_session: Session) -> None:
    """Идентификаторы в выдаче — настоящие Pyrus task_id, а не внутренние
    первичные ключи, и ссылка ведёт на ту же задачу."""
    register = get_payment_register(db_session, date_field="payment_date", limit=50)
    assert register["items"], "регистр пуст — проверять нечего"
    for item in register["items"][:20]:
        task_id = item["task_id"]
        assert task_id > 1_000_000, "похоже на внутренний id, а не на Pyrus task_id"
        assert str(task_id) in item["pyrus_url"]
        exists = db_session.execute(
            text("SELECT 1 FROM pyrus_tasks WHERE pyrus_task_id = :t"), {"t": task_id}
        ).first()
        assert exists is not None


def test_blocked_form_900001_is_declared_not_silently_absent(db_session: Session) -> None:
    """Раздел 15: недоступная форма обязана быть НАЗВАНА, а не просто
    отсутствовать. Молчаливое отсутствие неотличимо от «данных нет»."""
    from app.services.coverage_manifest import build_coverage_manifest

    manifest = build_coverage_manifest(db_session)
    exists = db_session.execute(
        text("SELECT count(*) FROM pyrus_sources WHERE pyrus_source_id = '900001'")
    ).scalar_one()
    if exists:
        pytest.skip("доступ к форме 900001 выдан — блокировка более не актуальна")
    blocked_ids = {b["id"] for b in manifest["blocked_sources"]}
    assert "900001" in blocked_ids
    entry = next(b for b in manifest["blocked_sources"] if b["id"] == "900001")
    assert entry["status"] == "BLOCKED_NO_PERMISSION"
    assert entry["reason"]


# --- 7, 8: оси дат ---------------------------------------------------------

def test_payment_date_filter_is_typed_and_effective(db_session: Session) -> None:
    r = get_payment_register(
        db_session, date_field="payment_date",
        date_from="2026-07-01", date_to="2026-07-31", limit=100_000,
    )
    assert r["date_axis_used"] == "payment_date"
    for item in r["items"]:
        if item["payment_date"]:
            assert "2026-07-01" <= item["payment_date"][:10] <= "2026-07-31"


def test_malformed_date_is_rejected_not_silently_ignored(db_session: Session) -> None:
    """varchar-сравнение молча возвращало бы пусто; типизация обязана
    сказать, что параметр плохой."""
    with pytest.raises(cpv.DateFilterError):
        get_payment_register(db_session, date_from="01.07.2026", limit=10)


def test_created_and_payment_axes_select_different_tasks(db_session: Session) -> None:
    by_payment = get_payment_register(
        db_session, date_field="payment_date",
        date_from="2026-07-01", date_to="2026-07-31", limit=100_000,
    )
    by_created = get_payment_register(
        db_session, date_field="task_created",
        date_from="2026-07-01", date_to="2026-07-31", limit=100_000,
    )
    assert {i["task_id"] for i in by_payment["items"]} != {i["task_id"] for i in by_created["items"]}


# --- 9-13: правила денег ---------------------------------------------------

def test_multiple_money_fields_do_not_duplicate_a_task(db_session: Session) -> None:
    dupes = db_session.execute(
        text("SELECT count(*) FROM (SELECT task_id FROM payment_facts "
             "GROUP BY task_id HAVING count(*) > 1) q")
    ).scalar_one()
    assert dupes == 0


def test_vat_is_never_added_twice() -> None:
    components = [
        money_roles.Component(
            source_reference="12", field_name="Сумма", raw_value="400000",
            amount=__import__("decimal").Decimal("400000"), currency="RUB",
            role=money_roles.PAYMENT_TOTAL, confidence=0.9, method="field_name",
        ),
        money_roles.Component(
            source_reference="14", field_name="Сумма НДС", raw_value="36363.64",
            amount=__import__("decimal").Decimal("36363.64"), currency="RUB",
            role=money_roles.VAT_AMOUNT, confidence=0.99, method="field_name",
        ),
    ]
    r = money_roles.resolve_amount(form_id=700002, components=components)
    assert str(r.amount_total) == "400000"


def test_tax_plus_penalty_rule_is_applied_and_named(db_session: Session) -> None:
    row = db_session.execute(
        text(
            "SELECT count(*) FROM payment_facts "
            "WHERE amount_resolution_rule = 'TAX_PLUS_PENALTY'"
        )
    ).scalar_one()
    assert row > 0, "правило налог+пеня не применилось ни разу — проверьте форму 700005"


def test_salary_rate_forms_produce_no_payments(db_session: Session) -> None:
    """Форма «Заявка на перевод» — изменение оклада, а не платёж.
    Её суммы не должны попадать ни в один финансовый итог."""
    leaked = db_session.execute(
        text(
            """
            SELECT count(*) FROM payment_facts
            WHERE form_id = ANY(:forms) AND amount_total IS NOT NULL
            """
        ),
        {"forms": list(money_roles.NON_PAYMENT_FORMS)},
    ).scalar_one()
    assert leaked == 0, "у непплатёжной формы появилась сумма платежа"


def test_internal_transfers_are_visible_as_their_own_category(db_session: Session) -> None:
    """Раздел 10: внутренние переводы не смешиваются с внешним оборотом,
    но и не исчезают — они видны отдельной формой."""
    row = db_session.execute(
        text(
            """
            SELECT count(*) AS n, count(*) FILTER (WHERE amount_total IS NOT NULL) AS with_amount
            FROM payment_facts WHERE form_id = 700012
            """
        )
    ).mappings().one()
    assert row["n"] > 0
    register = get_payment_register(
        db_session, date_field="task_created", limit=100_000,
    )
    forms = {i["form_id"] for i in register["items"]}
    assert 700012 in forms, "внутренние переводы пропали из регистра целиком"


# --- 15: равенство витрин --------------------------------------------------

def test_overview_register_calendar_agree(db_session: Session) -> None:
    kwargs = {"date_from": "2026-07-01", "date_to": "2026-07-31"}
    register = get_payment_register(db_session, date_field="payment_date", limit=100_000, **kwargs)
    calendar = get_payment_calendar(db_session, date_field="payment_date", limit=100_000, **kwargs)
    overview = get_financial_overview(db_session, date_axis="payment_date", **kwargs)

    # GATE E.4C, раздел 8: три витрины обязаны совпадать ТОЧНО. Допуск в
    # копейку существовал только из-за float-сериализации и мог бы скрыть
    # настоящее расхождение.
    for currency in set(register["totals_by_currency"]) | set(overview["canonical_payment_total"]):
        a = Decimal(str(register["totals_by_currency"].get(currency, "0")))
        b = Decimal(str(calendar["totals_by_currency"].get(currency, "0")))
        c = Decimal(str(overview["canonical_payment_total"].get(currency, "0")))
        assert a == b == c, f"{currency}: {a} / {b} / {c}"


# --- 20: секреты ----------------------------------------------------------

_SECRET_MARKERS = (
    "security_key", "access_token", "password", "passwd", "secret",
    "private_key", "BEGIN RSA", "Bearer ",
)


def test_no_credentials_in_financial_output(db_session: Session) -> None:
    """Ни один owner-facing ответ не должен нести учётные данные."""
    payloads = [
        get_payment_register(db_session, limit=25),
        get_financial_overview(db_session),
        get_payment_calendar(db_session, limit=25),
        resolve_counterparty(db_session, inn=NUSS_INN),
    ]
    blob = repr(payloads).lower()
    for marker in _SECRET_MARKERS:
        assert marker.lower() not in blob, f"в выдаче найден маркер секрета: {marker}"


def test_trust_envelope_is_present_and_honest(db_session: Session) -> None:
    """Раздел 16: у ответа обязана быть доказуемая область."""
    r = get_payment_register(db_session, limit=10)
    trust = r["trust"]
    for key in ("scope", "as_of", "coverage", "freshness", "limitations",
                "metric_definition_version", "mapping_version", "blocked_sources"):
        assert key in trust, f"в trust-конверте нет {key}"
    assert trust["scope"] == "PYRUS_ONLY"
    assert trust["external_reconciliation_available"] is False
    assert trust["limitations"], "ограничения обязаны быть перечислены явно"


def test_xlsx_export_has_provenance_and_filters(db_session: Session) -> None:
    """Раздел 14: файл обязан нести свою область и фильтры."""
    import io as _io

    import openpyxl

    from app.services.canonical.dataset_builder import (
        DatasetRequest,
        build_dataset,
        render_xlsx,
    )

    dataset = build_dataset(
        db_session,
        DatasetRequest(
            domain="financial",
            fields=["task_id", "amount_total", "currency", "payment_date", "pyrus_url"],
            period_start=datetime.datetime(2026, 7, 1, tzinfo=datetime.UTC),
            period_end=datetime.datetime(2026, 8, 1, tzinfo=datetime.UTC),
            limit=200,
        ),
    )
    blob = render_xlsx(dataset)
    wb = openpyxl.load_workbook(_io.BytesIO(blob))

    assert "Провенанс" in wb.sheetnames
    assert "Фильтры" in wb.sheetnames
    ws = wb[wb.sheetnames[0]]
    assert ws.freeze_panes == "A2"
    assert ws.auto_filter.ref is not None

    meta = {row[0]: row[1] for row in wb["Провенанс"].iter_rows(values_only=True) if row and row[0]}
    assert meta.get("scope") == "PYRUS_ONLY"
    assert meta.get("generated_at")

    if dataset["rows"]:
        headers = [c.value for c in ws[1]]
        amount_idx = headers.index("amount_total") + 1
        sample = ws.cell(row=2, column=amount_idx).value
        assert sample is None or isinstance(sample, int | float), (
            "деньги записаны текстом — в Excel не просуммировать"
        )
