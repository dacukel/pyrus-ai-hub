"""Этап G5C, раздел 17: role policy engine — default deny."""

import pytest

from app.services.canonical.roles import AccessDenied, check_access, is_valid_role, require_access


def test_valid_role_recognized() -> None:
    assert is_valid_role("finance") is True
    assert is_valid_role("not_a_role") is False
    assert is_valid_role(None) is False


def test_sensitive_capability_denied_without_role() -> None:
    assert check_access(None, "financial_detail") is False


def test_sensitive_capability_denied_for_unauthorized_role() -> None:
    assert check_access("viewer", "financial_detail") is False


def test_sensitive_capability_allowed_for_authorized_role() -> None:
    assert check_access("finance", "financial_detail") is True
    assert check_access("owner", "financial_detail") is True


def test_unprotected_capability_open_to_any_authenticated_caller() -> None:
    assert check_access(None, "not_a_tracked_capability") is True


def test_require_access_raises_on_denial() -> None:
    with pytest.raises(AccessDenied):
        require_access(None, "lineage")


def test_require_access_passes_silently_when_allowed() -> None:
    require_access("auditor", "lineage")  # не должно вызывать исключение
