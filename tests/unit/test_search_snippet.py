from app.services.search_query import _SNIPPET_START, _SNIPPET_STOP, _render_snippet


def test_render_snippet_escapes_html_special_chars() -> None:
    raw = f"{_SNIPPET_START}деньги{_SNIPPET_STOP} & <b>жирный</b> \"кавычки\""
    result = str(_render_snippet(raw))
    assert "<mark>деньги</mark>" in result
    assert "&amp;" in result
    assert "&lt;b&gt;" in result
    assert "<b>" not in result
    assert "&quot;" in result or "&#34;" in result


def test_render_snippet_returns_none_for_empty_input() -> None:
    assert _render_snippet(None) is None
    assert _render_snippet("") is None


def test_render_snippet_converts_our_markers_to_mark_tags() -> None:
    raw = f"before {_SNIPPET_START}match{_SNIPPET_STOP} after"
    result = str(_render_snippet(raw))
    assert result == "before <mark>match</mark> after"
