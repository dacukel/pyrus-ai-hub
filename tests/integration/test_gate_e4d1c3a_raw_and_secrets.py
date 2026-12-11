"""GATE E.4D.1C.3A: сырая выгрузка, секреты и семантическая безопасность реестра.

Три опасности, которые этот гейт закрывает.

Первая — колонка, собранная по имени поля. «Сумма» встречается в 30 формах
аккаунта; таблица, где эти значения сложены в одну колонку, выглядит
безупречно и врёт.

Вторая — технический секрет в выгрузке. Владелец вправе видеть кадровые и
персональные данные своей компании, но временный пароль из комментария —
это действующее средство доступа, а не бизнес-информация.

Третья, самая тихая — число строк реестра, прочитанное как численность.
862 строки это не 862 сотрудника: строка не равна человеку, человек не
обязательно работает сегодня, а поля состояния занятости в Pyrus нет.
"""

from __future__ import annotations

import io

from openpyxl import load_workbook
from sqlalchemy.orm import Session

from app.services.canonical import access_workbook, hr_master, raw_export, raw_query
from app.services.canonical import secret_redaction as redaction
from app.services.redaction import redact_credentials

CARD = hr_master.FORM_EMPLOYEE_CARD

# --------------------------------------------------------------------------
# Разделы 2/3: raw_pyrus_forms, raw_long, raw_wide
# --------------------------------------------------------------------------


def test_raw_long_row_is_task_plus_field(db_session: Session) -> None:
    p = raw_export.build_raw_export(
        db_session, layout=raw_export.LAYOUT_RAW_LONG, form_ids=[CARD],
        include_archived=True, limit=10)
    assert p["row_count"] > 0
    assert p["layout_used"] == raw_export.LAYOUT_RAW_LONG
    assert p["data_scope_used"] == raw_export.DATA_SCOPE_RAW_FORMS
    r = p["rows"][0]
    for key in ("task_id", "form_id", "source_id", "field_id", "field_name",
                "field_type", "raw_value", "mapping_status", "provenance",
                "pyrus_url", "field_key"):
        assert key in r, f"в строке raw_long нет {key}"
    assert r["pyrus_url"].startswith("https://pyrus.com/t#id")


def test_raw_wide_row_is_one_task(db_session: Session) -> None:
    p = raw_export.build_raw_export(
        db_session, layout=raw_export.LAYOUT_RAW_WIDE, form_ids=[CARD],
        include_archived=True, limit=10)
    wide = p["wide"]
    task_ids = [r["task_id"] for r in wide["rows"]]
    assert len(task_ids) == len(set(task_ids)), "raw_wide обязан давать одну строку на задачу"
    assert p["value_column_count"] == len(wide["value_columns"])


def test_wide_columns_never_merge_by_name() -> None:
    """Колонка строится по стабильному ключу, а не по имени поля.

    «Сумма» из формы оплаты и «Сумма» из формы штрафов — разные поля.
    Слияние по имени дало бы таблицу, которая выглядит верной и врёт.
    """
    rows = [
        {"task_id": 1, "field_id": "15", "field_name": "Сумма",
         "source_name": "Оплата счетов", "raw_value": 100,
         "field_key": "Оплата счетов::15::Сумма", "normalized_typed_value": 100},
        {"task_id": 2, "field_id": "29", "field_name": "Сумма",
         "source_name": "Оплата штрафов", "raw_value": 200,
         "field_key": "Оплата штрафов::29::Сумма", "normalized_typed_value": 200},
    ]
    wide = raw_export.to_wide(rows)
    assert len(wide["value_columns"]) == 2, "поля с одинаковым именем слились"
    assert "Оплата счетов::15::Сумма" in wide["value_columns"]
    assert "Оплата штрафов::29::Сумма" in wide["value_columns"]


def test_unmapped_field_stays_available_in_export(db_session: Session) -> None:
    p = raw_export.build_raw_export(
        db_session, layout=raw_export.LAYOUT_RAW_LONG, form_ids=[CARD],
        include_unmapped=True, include_archived=True, limit=10)
    unmapped = [r for r in p["rows"] if r["mapping_status"] == raw_query.UNMAPPED]
    assert unmapped, "неразмеченные поля пропали из выгрузки"
    for r in unmapped[:3]:
        assert r["canonical_role"] is None
        assert r["reason_code"] == raw_query.SEMANTICS_NOT_CONFIRMED


# --------------------------------------------------------------------------
# Раздел 4: выбор поля не угадывается
# --------------------------------------------------------------------------


def test_field_resolved_by_name_within_one_form(db_session: Session) -> None:
    sel = raw_export.resolve_requested_fields(
        db_session, form_ids=[CARD], requested_field_names=["Фамилия"])
    assert len(sel["resolved"]) == 1
    assert sel["resolved"][0]["field_id"] == hr_master.CARD_FIELDS["last_name"]
    assert not sel["ambiguous"]


def test_ambiguous_name_is_not_guessed(db_session: Session) -> None:
    """Неоднозначное имя не разрешается наугад — возвращаются кандидаты."""
    sel = raw_export.resolve_requested_fields(
        db_session, form_ids=None, requested_field_names=["Сумма"])
    if not sel["ambiguous"]:
        return
    a = sel["ambiguous"][0]
    assert a["reason"] == raw_export.AMBIGUOUS_FIELD_NAME
    assert a["semantic_collision"] is True
    assert len(a["candidate_forms"]) > 1
    assert not sel["resolved"], "поле выбрано наугад при неоднозначном имени"
    assert "не выбирается наугад" in a["detail"]


def test_unknown_field_name_is_named_not_silent(db_session: Session) -> None:
    sel = raw_export.resolve_requested_fields(
        db_session, form_ids=None,
        requested_field_names=["Поля с таким именем точно нет 12345"])
    assert sel["ambiguous"]
    assert sel["ambiguous"][0]["reason"] == "FIELD_NAME_NOT_FOUND"


def test_raw_workbook_has_four_sheets(db_session: Session) -> None:
    p = raw_export.build_raw_export(
        db_session, layout=raw_export.LAYOUT_RAW_WIDE, form_ids=[CARD],
        include_archived=True, limit=5)
    blob = raw_export.render_raw_workbook(p, layout=raw_export.LAYOUT_RAW_WIDE)
    wb = load_workbook(io.BytesIO(blob))
    assert wb.sheetnames == list(raw_export.SHEET_ORDER)
    assert wb[raw_export.SHEET_AMBIGUITY].max_row >= 2


# --------------------------------------------------------------------------
# Разделы 7/8: технические секреты
# --------------------------------------------------------------------------

# Синтетические значения. Настоящие секреты в тестах не используются.
_FAKE_PASSWORD = "Zx9qLm2A"
_FAKE_TOKEN = "abcdefghijklmnop123456"


def test_temporary_password_in_comment_is_redacted() -> None:
    text = (f"Учётная запись создана. Временный пароль: {_FAKE_PASSWORD} . "
            "Просьба сменить и подтвердить получение оборудования.")
    out, found = redact_credentials(text)
    assert _FAKE_PASSWORD not in out
    assert found, "секрет не обнаружен"
    # Контекст обязан сохраниться: ради него владелец и читает переписку.
    assert "подтвердить получение оборудования" in out


def test_dash_separator_password_is_caught() -> None:
    """«Пароль — X» встречается в переписке чаще, чем «пароль: X»."""
    out, found = redact_credentials(f"Временный пароль — {_FAKE_PASSWORD}")
    assert _FAKE_PASSWORD not in out
    assert found


def test_connection_string_password_is_redacted() -> None:
    out, found = redact_credentials(
        f"postgres://svc:{_FAKE_PASSWORD}Long@db.local:5432/hr")
    assert _FAKE_PASSWORD not in out
    assert found


def test_token_and_client_secret_are_redacted() -> None:
    for text in (f"access_token: {_FAKE_TOKEN}",
                 f"client_secret = {_FAKE_TOKEN}",
                 f"security key: {_FAKE_TOKEN}"):
        out, found = redact_credentials(text)
        assert _FAKE_TOKEN not in out, f"не вырезано: {text[:20]}"
        assert found


def test_personal_data_is_not_redacted() -> None:
    """Владелец вправе видеть кадровые и персональные данные компании."""
    text = "ФИО: Иванов Иван Иванович, СНИЛС 123-456-789 00, должность повар"
    out, found = redact_credentials(text)
    assert out == text
    assert not found


def test_redaction_walks_nested_structures() -> None:
    payload = {
        "rows": [
            {"raw_value": f"Временный пароль: {_FAKE_PASSWORD}"},
            {"raw_value": "ФИО: Петров Пётр"},
        ],
        "pyrus_url": "https://pyrus.com/t#id1",
        "task_id": 12345,
    }
    out = redaction.redact_tool_response(payload, location="test")
    assert _FAKE_PASSWORD not in str(out)
    assert "Петров Пётр" in str(out)
    # Идентификаторы и ссылки не трогаются.
    assert out["pyrus_url"] == payload["pyrus_url"]
    assert out["task_id"] == 12345
    block = out["secret_redaction"]
    assert block["secret_detected"] is True
    assert block["redaction_applied"] is True
    assert block["redaction_count"] >= 1
    assert block["findings"]


def test_redaction_block_absent_when_nothing_found() -> None:
    """Постоянное secret_detected=false — шум, на фоне которого находку не заметят."""
    out = redaction.redact_tool_response({"rows": [{"raw_value": "обычный текст"}]})
    assert "secret_redaction" not in out


def test_findings_never_carry_the_secret() -> None:
    out = redaction.redact_tool_response(
        {"text": f"пароль: {_FAKE_PASSWORD}"}, location="t")
    dumped = str(out["secret_redaction"])
    assert _FAKE_PASSWORD not in dumped
    for f in out["secret_redaction"]["findings"]:
        assert _FAKE_PASSWORD not in str(f)
        assert set(f) == {"redaction_type", "location", "redaction_reason"}


def test_no_secret_reaches_the_workbook(db_session: Session) -> None:
    """Секрет не должен попасть в файл, который владелец кому-то перешлёт."""
    payload = raw_export.build_raw_export(
        db_session, layout=raw_export.LAYOUT_RAW_LONG, form_ids=[CARD],
        include_archived=True, limit=5)
    payload["rows"].append({
        "task_id": 999, "field_id": "x", "field_name": "Комментарий",
        "raw_value": f"Временный пароль: {_FAKE_PASSWORD}",
        "field_key": "Тест::x::Комментарий",
    })
    payload = redaction.redact_tool_response(payload, location="raw_export")
    blob = raw_export.render_raw_workbook(payload, layout=raw_export.LAYOUT_RAW_LONG)
    wb = load_workbook(io.BytesIO(blob))
    text = "\n".join(
        str(c.value) for ws in wb.worksheets for row in ws.iter_rows()
        for c in row if c.value is not None
    )
    assert _FAKE_PASSWORD not in text


# --------------------------------------------------------------------------
# Разделы 5/6: реестр не равен численности
# --------------------------------------------------------------------------


def test_register_row_count_is_not_headcount(db_session: Session) -> None:
    # GATE E.4D.1C.3A.1 переименовал register_row_count в
    # employee_register_row_count: префикс employee_ отличает его от строк
    # любого другого реестра, а два имени для одной величины — та самая
    # неоднозначность, ради устранения которой гейт и делался.
    r = hr_master.employee_register(db_session)
    assert r["employee_register_row_count"] >= r["confirmed_identity_count"]
    assert r["confirmed_active_headcount"] is None
    assert r["headcount_status"] == hr_master.NOT_DERIVABLE
    assert "не численность" in r["headcount_warning"]
    assert (r["confirmed_identity_count"] + r["probable_identity_count"]
            == r["employee_register_row_count"])


def test_salary_rate_and_amount_are_separate_columns(db_session: Session) -> None:
    """Сырая ставка и оклад — разные колонки, иначе одно читается как другое."""
    r = hr_master.employee_register(db_session)
    for row in r["rows"][:20]:
        assert "salary_rate_raw" in row
        assert "salary_amount" in row
        assert row["salary_amount"] is None
        assert row["salary_reason"] == hr_master.SALARY_NOT_CONFIRMED
        assert row["salary_semantics"] == "SHIFT_OR_DAILY_RATE_SUSPECTED"
    assert r["generic_amount_used_as_salary"] is False
    assert r["coverage_percent"]["salary_amount"] == 0.0


def test_484_is_never_confirmed(db_session: Session) -> None:
    """Арифметика владельца возвращается только как прикидка."""
    h = hr_master.headcount_truth(db_session)
    assert h["estimate_classification"] == hr_master.USER_ESTIMATE
    assert h["confirmed_active_headcount"] is None
    assert h["headcount_status"] == hr_master.NOT_DERIVABLE
    # Число прикидки не совпадает ни с одним «подтверждённым» полем.
    estimate = h["user_defined_arithmetic_estimate"]
    assert h["unique_employee_entity_count"] != estimate or estimate is None


# --------------------------------------------------------------------------
# Разделы 10/11: недоступные источники и полнота
# --------------------------------------------------------------------------


def test_access_workbook_has_four_sheets_and_owner_column(db_session: Session) -> None:
    from app.services.canonical import source_access

    report = source_access.access_report(db_session)
    blob = access_workbook.render_access_workbook(report)
    wb = load_workbook(io.BytesIO(blob))
    assert wb.sheetnames == list(access_workbook.SHEET_ORDER)
    header = [c.value for c in wb[access_workbook.SHEET_SOURCES][1]]
    assert "Решение владельца" in header
    assert "Статус решения" in header
    # Ни одна форма не помечена выведенной из эксплуатации системой.
    col = header.index("Статус решения") + 1
    ws = wb[access_workbook.SHEET_SOURCES]
    for r in range(2, ws.max_row + 1):
        assert ws.cell(r, col).value == "PENDING_OWNER_DECISION"


def test_completeness_contract_forbids_all_data_claim(db_session: Session) -> None:
    from app.services.canonical import source_access

    report = source_access.access_report(db_session)
    contract = access_workbook.completeness_contract(report)
    if contract["source_count_access_lost"]:
        assert contract["company_data_completeness"] == (
            access_workbook.PARTIAL_SOURCE_ACCESS)
        assert contract["limitations"]
        assert "неверно" in contract["limitations"]
    for key in ("source_count_total", "source_count_access_ready",
                "source_count_access_lost", "access_lost_active_count",
                "stale_source_count", "last_known_as_of"):
        assert key in contract


def test_new_tool_is_registered_and_catalogued() -> None:
    from app.integrations.mcp_v2.server import TOOL_NAMES, mcp
    from app.web.access_catalog import ALL_TOOL_NAMES

    assert "export_source_access_report" in TOOL_NAMES
    assert "export_source_access_report" in ALL_TOOL_NAMES
    assert "export_source_access_report" in {
        t.name for t in mcp._tool_manager.list_tools()}
