import csv
import io

import openpyxl

from app.web.export import build_csv, build_json, build_xlsx, sanitize_cell


def test_sanitize_cell_escapes_formula_trigger_chars() -> None:
    assert sanitize_cell("=SUM(A1:A9)") == "'=SUM(A1:A9)"
    assert sanitize_cell("+1+1") == "'+1+1"
    assert sanitize_cell("-1-1") == "'-1-1"
    assert sanitize_cell("@cmd") == "'@cmd"


def test_sanitize_cell_leaves_safe_values_untouched() -> None:
    assert sanitize_cell("обычный текст") == "обычный текст"
    assert sanitize_cell(42) == 42
    assert sanitize_cell(None) is None
    assert sanitize_cell(True) is True


def test_csv_export_neutralizes_formula_injection() -> None:
    rows = [{"task_id": 1, "summary": "=cmd|' /C calc'!A0"}]
    body = build_csv(rows)
    text = body.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    row = next(reader)
    assert row["summary"].startswith("'=")


def test_xlsx_export_neutralizes_formula_injection() -> None:
    rows = [{"task_id": 1, "summary": "=1+1"}]
    body = build_xlsx(rows)
    workbook = openpyxl.load_workbook(io.BytesIO(body))
    sheet = workbook.active
    header = [cell.value for cell in next(sheet.iter_rows(min_row=1, max_row=1))]
    summary_col = header.index("summary")
    data_row = list(sheet.iter_rows(min_row=2, max_row=2, values_only=True))[0]
    assert data_row[summary_col] == "'=1+1"


def test_json_export_neutralizes_formula_injection() -> None:
    import json

    rows = [{"task_id": 1, "summary": "=malicious"}]
    body = build_json(rows)
    data = json.loads(body)
    assert data[0]["summary"] == "'=malicious"


def test_csv_export_does_not_include_unlisted_fields() -> None:
    rows = [{"task_id": 1, "summary": "x", "secret_field": "should-not-appear"}]
    body = build_csv(rows).decode("utf-8-sig")
    assert "secret_field" not in body
    assert "should-not-appear" not in body
