"""Этап G5C, раздел 21: минимальная admin-консоль — страницы требуют
аутентификацию, рендерятся без ошибок, CSRF-защищённые формы работают."""

import re
import uuid

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db.enums import SourceType
from app.db.models.canonical import CatalogFieldMapping
from app.db.models.source import PyrusSource


def test_executive_page_requires_auth(client: TestClient) -> None:
    response = client.get("/executive", follow_redirects=False)
    assert response.status_code == 303


def test_executive_page_renders_for_authed_user(authed_client: TestClient) -> None:
    response = authed_client.get("/executive")
    assert response.status_code == 200
    assert "Управленческая сводка" in response.text
    assert "не по всей компании" in response.text


def test_mappings_review_page_renders(authed_client: TestClient) -> None:
    response = authed_client.get("/mappings/review")
    assert response.status_code == 200
    assert "catalog field mappings" in response.text.lower()


def test_counterparties_page_renders(authed_client: TestClient) -> None:
    response = authed_client.get("/counterparties")
    assert response.status_code == 200


def test_counterparties_review_page_renders(authed_client: TestClient) -> None:
    response = authed_client.get("/counterparties/review")
    assert response.status_code == 200


def test_data_quality_page_renders(authed_client: TestClient) -> None:
    response = authed_client.get("/data-quality")
    assert response.status_code == 200


def test_lineage_page_renders_for_missing_fact(authed_client: TestClient) -> None:
    response = authed_client.get("/lineage/financial_fact/7000000001")
    assert response.status_code == 200
    assert "не найден" in response.text


def test_mapping_review_post_without_csrf_is_rejected(authed_client: TestClient) -> None:
    response = authed_client.post(
        "/mappings/review/1/approve", data={"column": 0, "csrf_token": "invalid"}, follow_redirects=False
    )
    assert response.status_code == 303  # редиректит обратно, не применяя изменение


def test_counterparties_review_post_requires_csrf(authed_client: TestClient) -> None:
    response = authed_client.post(
        "/counterparties/review/1/resolve",
        data={"resolution": "exact", "csrf_token": "invalid"},
        follow_redirects=False,
    )
    assert response.status_code == 303


def test_mappings_review_shows_csrf_token(authed_client: TestClient, db_session: Session) -> None:
    source = PyrusSource(
        pyrus_source_id=str(uuid.uuid4().int % 90_000 + 1000), name="Web QA Test",
        source_type=SourceType.FORM, business_domain="Тест", enabled=True,
    )
    db_session.add(source)
    db_session.flush()
    db_session.add(
        CatalogFieldMapping(
            source_id=source.id, pyrus_field_id=1, canonical_entity="legal_entity",
            headers=["A", "B"], sample_values=["x", "y"], review_status="pending_review", occurrences=1,
        )
    )
    db_session.commit()

    response = authed_client.get("/mappings/review")
    assert re.search(r'name="csrf_token" value="[^"]+"', response.text)
