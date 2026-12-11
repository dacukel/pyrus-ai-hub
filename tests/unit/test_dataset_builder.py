"""Этап G5, раздел 19: dataset builder — whitelist-only, formula injection
protection. Чистые unit-тесты (без БД) для валидации/санитайзинга."""

import pytest

from app.services.canonical.dataset_builder import (
    DATASET_SCHEMAS,
    DatasetBuilderError,
    DatasetFilter,
    DatasetRequest,
    _escape_formula_injection,
    _validate_field,
    render_csv,
)


def test_unknown_field_rejected() -> None:
    schema = DATASET_SCHEMAS["tasks"]
    with pytest.raises(DatasetBuilderError):
        _validate_field(schema, "'; DROP TABLE task_facts; --")


def test_unknown_domain_rejected_at_validate() -> None:
    with pytest.raises(DatasetBuilderError):
        _validate_field({"fields": {}}, "anything")


def test_formula_injection_escaped_for_equals() -> None:
    assert _escape_formula_injection("=SUM(A1:A10)") == "'=SUM(A1:A10)"


def test_formula_injection_escaped_for_plus_minus_at() -> None:
    assert _escape_formula_injection("+cmd").startswith("'")
    assert _escape_formula_injection("-cmd").startswith("'")
    assert _escape_formula_injection("@cmd").startswith("'")


def test_formula_injection_not_escaped_for_safe_text() -> None:
    assert _escape_formula_injection("ООО Ромашка") == "ООО Ромашка"


def test_render_csv_escapes_formula_in_actual_row() -> None:
    dataset = {"rows": [{"name": "=cmd|'/C calc'!A1", "amount": 100}]}
    csv_text = render_csv(dataset)
    assert "\r\n=cmd" not in csv_text and "\n=cmd" not in csv_text
    assert "'=cmd" in csv_text


def test_render_csv_empty_rows_returns_empty_string() -> None:
    assert render_csv({"rows": []}) == ""


def test_dataset_request_defaults() -> None:
    req = DatasetRequest(domain="tasks", fields=["task_id"])
    assert req.limit == 100
    assert req.format == "json"
    assert req.filters == []


def test_dataset_filter_is_simple_dataclass() -> None:
    f = DatasetFilter(field="business_status", operator="eq", value="open")
    assert f.field == "business_status"
