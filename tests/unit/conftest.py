"""Synthetic tenant fixtures for unit tests.

The shipped product configuration intentionally has no tenant field allowlist.
Payload-builder tests need a small in-memory allowlist so they remain useful
without putting a customer's form IDs or field catalog in the repository.
"""

import pytest


@pytest.fixture(autouse=True)
def synthetic_payload_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import payload_builder

    monkeypatch.setattr(
        payload_builder,
        "get_form_allowlist",
        lambda _form_id: {
            "allowed_form_fields": [
                {"id": 1, "name": "Проблема"},
                {"id": 2, "name": "Описание проблемы"},
                {"id": 4, "name": "Тип"},
                {"id": 6, "name": "Автор", "transform": "role_only"},
            ],
            "include_comments": True,
            "comment_event_types_included": ["comment"],
        },
    )
