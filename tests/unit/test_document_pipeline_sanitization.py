from app.services.documents.pipeline import _sanitize_text, _sanitize_value


def test_sanitize_text_removes_postgres_nul_but_preserves_layout() -> None:
    assert _sanitize_text("до\x00после\nновая строка") == "допосле\nновая строка"


def test_sanitize_value_preserves_non_text_parser_values() -> None:
    assert _sanitize_value(123) == 123
    assert _sanitize_value(None) is None
