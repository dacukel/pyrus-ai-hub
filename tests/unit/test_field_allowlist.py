import pytest

from app.services.field_allowlist import FieldAllowlistNotFoundError, get_form_allowlist


def test_unconfigured_form_is_blocked_by_default() -> None:
    with pytest.raises(FieldAllowlistNotFoundError):
        get_form_allowlist(100000)


def test_none_form_id_is_blocked() -> None:
    with pytest.raises(FieldAllowlistNotFoundError):
        get_form_allowlist(None)
