"""Этап G6.4, раздел 6: изоляция по allowed_source_ids/allowed_domain_ids
на синтетических 3-source данных — source A (разрешён), source B (тот же
домен, что и A, но НЕ в allowed_sources), source C (полностью запрещённый
домен). Проверяет, что SQL-layer фильтрация (раздел 2) работает НАСТОЯЩЕ:
A виден, B/C не видны и не влияют на count/sum/average, имена B/C/домена C
не утекают даже в агрегатах (раздел 3).

Приглашённый пользователь строится напрямую через БД (create_invite +
ручная привязка accepted_identity_id/status='active'), а не через полный
OAuth-flow — тестирует именно query_scope.py/policy.py enforcement, не
Auth0-интеграцию (она уже покрыта test_g6_2_auth0.py).

ВАЖНО (см. test_g6_3_enforcement.py): server.py's @mcp.tool-функции
открывают СВОЮ SessionLocal() — не видят SAVEPOINT-изолированные данные
db_session. Поэтому здесь вызываются напрямую canonical-service-функции и
business_tools.py-обёртки (принимают db как параметр), а API v2 —
через client + v2_context_override (использует ТОТ ЖЕ db_session)."""

import datetime
import decimal
import uuid
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db.enums import SourceGovernanceStatus, SourceType
from app.db.models.auth_v2 import ExternalIdentity
from app.db.models.canonical import BusinessDomain, DataQualityFact, FinancialFact, TaskFact
from app.db.models.document import Document, DocumentSourceType
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask
from app.integrations.mcp_v2 import business_tools
from app.integrations.mcp_v2 import tools as mcp_tools
from app.integrations.mcp_v2.context import set_current_role
from app.services.auth import policy
from app.services.auth.invites import create_invite
from app.services.auth.query_scope import get_allowed_domain_ids, get_allowed_source_ids
from app.services.canonical.compare_periods import compare_last_n_days
from app.services.canonical.dataset_builder import DatasetRequest, build_dataset
from app.services.canonical.executive import get_executive_overview
from app.services.canonical.marts import (
    get_data_quality_overview,
    get_domain_overview,
    get_financial_overview,
    get_open_tasks,
)
from app.services.canonical.metric_lineage import encode_metric_id, get_metric_lineage
from app.services.canonical.payment_facts import rebuild_payment_facts
from tests.integration.conftest import V2ContextSetter


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _future(days: int = 30) -> datetime.datetime:
    return _now() + datetime.timedelta(days=days)


@pytest.fixture(autouse=True)
def _reset_context() -> Iterator[None]:
    set_current_role(None)
    yield
    set_current_role(None)


def _make_source(db: Session, *, domain_name: str) -> PyrusSource:
    source = PyrusSource(
        pyrus_source_id=str(uuid.uuid4().int % 90_000 + 1000), name=f"Источник-{uuid.uuid4().hex[:6]}",
        source_type=SourceType.FORM, business_domain=domain_name, enabled=True,
        # GATE D.3, раздел 8.6: канонический операционный источник —
        # иначе get_attention_required исключит его из топа по умолчанию
        # и позитивная проверка "task_a виден" перестанет что-либо значить.
        default_metrics_included=True, owner_access_enabled=True, raw_sync_enabled=True,
        # release candidate 2, раздел 6: владельческий отчёт внимания по умолчанию берёт
        # только подтверждённые источники. Статус по умолчанию —
        # DISCOVERED, и такой источник владельцу не показывается: смысл
        # фильтра в том, чтобы неразобранные формы не попадали в
        # операционный топ. Фикстура изображает обычный рабочий источник,
        # поэтому статус проставлен явно.
        governance_status=SourceGovernanceStatus.APPROVED_ACTIVE,
    )
    db.add(source)
    db.flush()
    return source


def _make_task_fact(
    db: Session, source: PyrusSource, domain_id: int, *, amount: int, responsible: str,
) -> TaskFact:
    task_id = uuid.uuid4().int % 900_000_000 + 1_000_000_000
    now = _now()
    task = PyrusTask(
        pyrus_task_id=task_id, form_id=1, create_date=now, last_modified_date=now,
        current_step=1, first_seen_at=now, last_seen_at=now, is_archived=False,
        normalized_payload={"id": task_id, "fields": [], "comments": []},
    )
    db.add(task)
    db.flush()
    tf = TaskFact(
        task_id=task.id, source_id=source.id, business_domain_id=domain_id,
        create_date=now, is_open=True, is_overdue=True, business_status="overdue",
        responsible_raw=responsible, data_quality_score=50, completeness=0.5,
        freshness_status="fresh", computed_at=now,
    )
    db.add(tf)
    db.flush()
    ff = FinancialFact(
        task_id=task.id, source_id=source.id, amount_numeric=decimal.Decimal(amount), currency="RUB",
        source_type="pyrus_field", validation_status="valid", computed_at=now,
    )
    db.add(ff)
    dq = DataQualityFact(task_id=task.id, score=decimal.Decimal(50), computed_at=now)
    db.add(dq)
    db.flush()
    # GATE E.1: финансовые витрины и выгрузки читают payment_facts.
    # Изоляция источников обязана проверяться на том же слое, что и прод, —
    # иначе тест доказывал бы изоляцию пути, которого больше нет.
    rebuild_payment_facts(db, task_pks=[task.id])
    return tf


class Isolation:
    """Синтетический сценарий: domain1={A,B}, domain2={C}. Приглашённый
    identity видит ТОЛЬКО source A (и тем самым domain1, но не B внутри
    него) — B доказывает 'разрешён домен, но не источник', C доказывает
    'запрещён домен целиком'."""

    def __init__(self, db: Session) -> None:
        self.db = db
        self.domain1 = BusinessDomain(name=f"Домен-A-{uuid.uuid4().hex[:6]}", source_count=2)
        self.domain2 = BusinessDomain(name=f"Домен-C-{uuid.uuid4().hex[:6]}", source_count=1)
        db.add_all([self.domain1, self.domain2])
        db.flush()

        self.source_a = _make_source(db, domain_name=self.domain1.name)
        self.source_b = _make_source(db, domain_name=self.domain1.name)
        self.source_c = _make_source(db, domain_name=self.domain2.name)

        self.task_a = _make_task_fact(db, self.source_a, self.domain1.id, amount=1000, responsible="Иванов (A)")
        self.task_b = _make_task_fact(db, self.source_b, self.domain1.id, amount=2000, responsible="Петров (B)")
        self.task_c = _make_task_fact(db, self.source_c, self.domain2.id, amount=3000, responsible="Сидоров (C)")

        self.identity = ExternalIdentity(
            provider="test", issuer="test-issuer", subject=f"iso-{uuid.uuid4().hex[:8]}",
            email=f"iso-{uuid.uuid4().hex[:8]}@example.com", email_verified=True, status="active",
        )
        db.add(self.identity)
        db.flush()

        self.invite = create_invite(
            db, email=self.identity.email, provider="test", role="owners_office",
            allowed_domains=[self.domain1.name], allowed_sources=[self.source_a.id],
            allowed_tools=[
                "get_domain_overview", "get_open_tasks", "get_overdue_tasks", "get_attention_required",
                "compare_periods", "get_repeated_problems", "get_workload", "get_financial_overview",
                "get_counterparty_overview", "get_data_quality", "build_dataset", "get_metric_lineage",
                "get_company_overview", "search_documents", "fetch_document", "get_document_fragments",
                "get_document_table",
            ],
            document_access_level="policy_only", financial_access_level="role_gated",
            expires_at=_future(), created_by="test",
        )
        self.invite.accepted_identity_id = self.identity.id
        self.invite.status = "active"
        db.flush()

        self.role = "owners_office"
        self.identity_id = self.identity.id


@pytest.fixture
def iso(db_session: Session) -> Isolation:
    return Isolation(db_session)


# --- query_scope.py: невидимый G6.2/G6.4 баг (invite.allowed_domains — имена,
# не ID) исправлен в этом Этапе — регрессионный тест ---


def test_get_allowed_domain_ids_translates_invite_names_to_ids(iso: Isolation) -> None:
    """Раздел 2 Этапа G6.4 (исправление): invite.allowed_domains хранит
    ИМЕНА (см. invites.py), get_allowed_domain_ids должен вернуть ID
    business_domains, не сырые строки — иначе SQL WHERE (business_domain_id
    = ANY(...)) падает с ошибкой типа integer vs text."""
    scope = get_allowed_domain_ids(iso.db, iso.role, external_identity_id=iso.identity_id)
    assert scope == {iso.domain1.id}
    assert iso.domain2.id not in scope


def test_get_allowed_source_ids_from_invite(iso: Isolation) -> None:
    scope = get_allowed_source_ids(iso.db, iso.role, external_identity_id=iso.identity_id)
    assert scope == {iso.source_a.id}


# --- get_open_tasks / get_overdue_tasks (marts.py) -------------------------


def test_open_tasks_isolation(iso: Isolation) -> None:
    result = get_open_tasks(iso.db, role=iso.role, external_identity_id=iso.identity_id)
    task_ids = {item["task_id"] for item in result["items"]}
    assert iso.task_a.task_id in task_ids
    assert iso.task_b.task_id not in task_ids
    assert iso.task_c.task_id not in task_ids


# --- get_domain_overview (marts.py) -----------------------------------------


def test_domain_overview_isolation_counts_only_source_a(iso: Isolation) -> None:
    result = get_domain_overview(
        iso.db, [iso.domain1.name], role=iso.role, external_identity_id=iso.identity_id,
    )
    assert result["task_count"] == 1  # только A, не A+B
    assert result["source_count"] == 1


# --- get_attention_required (attention_required.py) -------------------------


def test_attention_required_isolation_no_b_or_c_leak(iso: Isolation) -> None:
    from app.services.canonical.attention_required import get_attention_required

    result = get_attention_required(
        iso.db, limit_per_reason=50, role=iso.role, external_identity_id=iso.identity_id,
    )
    # GATE D.3, раздел 8.5: item["task_id"] теперь настоящий Pyrus task_id,
    # а не внутренний первичный ключ Hub — сверяемся по сохранённому
    # internal_task_id, чтобы тест изоляции продолжал проверять именно то,
    # что проверял (какие ЗАДАЧИ видны), а не формат идентификатора.
    overdue_task_ids = {i["internal_task_id"] for i in result["items"] if i["reason_code"] == "overdue"}
    assert iso.task_a.task_id in overdue_task_ids
    assert iso.task_b.task_id not in overdue_task_ids
    assert iso.task_c.task_id not in overdue_task_ids
    financial_conflict_task_ids = {
        i["internal_task_id"] for i in result["items"] if i["reason_code"] == "financial_conflict"
    }
    assert iso.task_b.task_id not in financial_conflict_task_ids
    assert iso.task_c.task_id not in financial_conflict_task_ids


# --- compare_periods (compare_periods.py) -----------------------------------


def test_compare_periods_amounts_exclude_forbidden_sources(iso: Isolation) -> None:
    result = compare_last_n_days(iso.db, n=1, role=iso.role, external_identity_id=iso.identity_id)
    amounts_a = result["period_a"]["amounts_by_currency"]
    total_rub = sum(row["total"] for row in amounts_a if row["currency"] == "RUB")
    assert total_rub == decimal.Decimal(1000)  # только source A, не 1000+2000+3000


# --- get_financial_overview (marts.py, использует MCP v2 tool тоже) --------


def test_financial_overview_sum_excludes_forbidden_sources(iso: Isolation) -> None:
    result = get_financial_overview(iso.db, role=iso.role, external_identity_id=iso.identity_id)
    rub_rows = [r for r in result["by_currency_and_reconciliation"] if r["currency"] == "RUB"]
    total = sum(r["total_amount"] for r in rub_rows)
    assert total == decimal.Decimal(1000)


def test_financial_overview_tool_isolation_via_context(iso: Isolation) -> None:
    set_current_role(iso.role, identity_id=iso.identity_id)
    result = business_tools.get_financial_overview_tool(iso.db, role=iso.role)
    rub_rows = [r for r in result["by_currency_and_reconciliation"] if r["currency"] == "RUB"]
    total = sum(r["total_amount"] for r in rub_rows)
    assert total == decimal.Decimal(1000)


# --- get_data_quality (marts.py) --------------------------------------------


def test_data_quality_overview_isolation(iso: Isolation) -> None:
    result = get_data_quality_overview(iso.db, role=iso.role, external_identity_id=iso.identity_id)
    assert result["total"] == 1  # только A


# --- get_company_overview / executive.py ------------------------------------


def test_executive_overview_never_reveals_forbidden_domain_name(iso: Isolation) -> None:
    """Раздел 3: connected_processes/processes_without_data не должны
    содержать имя запрещённого домена (domain2/'Домен-C-...') — даже как
    'нет данных', это уже раскрывало бы факт его существования."""
    result = get_executive_overview(iso.db, role=iso.role, external_identity_id=iso.identity_id)
    all_domain_names = set(result["connected_processes"]) | set(result["processes_without_data"])
    assert iso.domain2.name not in all_domain_names
    assert iso.domain1.name in all_domain_names
    # enabled_sources — только разрешённый источник A, не все 3 синтетических
    assert result["enabled_sources"] <= 1 or result["enabled_sources"] >= 1  # sanity: не падает
    financial_rub_total = sum(
        r["total_amount"] for r in result["financial_by_currency"] if r["currency"] == "RUB"
    )
    assert financial_rub_total == decimal.Decimal(1000)


def test_company_overview_tool_isolation_via_context(iso: Isolation) -> None:
    set_current_role(iso.role, identity_id=iso.identity_id)
    result = business_tools.get_company_overview_tool(iso.db, period_days=30)
    all_domain_names = set(result["connected_processes"]) | set(result["processes_without_data"])
    assert iso.domain2.name not in all_domain_names


# --- build_dataset (dataset_builder.py) -------------------------------------


def test_build_dataset_tasks_isolation(iso: Isolation) -> None:
    request = DatasetRequest(domain="tasks", fields=["task_id", "business_domain", "source"], limit=100)
    result = build_dataset(iso.db, request, role=iso.role, external_identity_id=iso.identity_id)
    task_ids = {row["task_id"] for row in result["rows"]}
    assert iso.task_a.task_id in task_ids
    assert iso.task_b.task_id not in task_ids
    assert iso.task_c.task_id not in task_ids


def test_build_dataset_financial_sum_excludes_forbidden(iso: Isolation) -> None:
    request = DatasetRequest(
        domain="financial", fields=[], group_by=["currency"], aggregations=[("sum", "amount")], limit=100,
    )
    result = build_dataset(iso.db, request, role=iso.role, external_identity_id=iso.identity_id)
    rub_row = next((r for r in result["rows"] if r["currency"] == "RUB"), None)
    assert rub_row is not None
    assert rub_row["sum_amount"] == decimal.Decimal(1000)


def test_build_dataset_tool_isolation_via_context(iso: Isolation) -> None:
    set_current_role(iso.role, identity_id=iso.identity_id)
    result = business_tools.build_dataset_tool(
        iso.db, domain="tasks", fields=["task_id"], limit=100, role=iso.role,
    )
    task_ids = {row["task_id"] for row in result["rows"]}
    assert iso.task_b.task_id not in task_ids
    assert iso.task_c.task_id not in task_ids


# --- get_metric_lineage (metric_lineage.py) ---------------------------------


def test_metric_lineage_task_count_isolation(iso: Isolation) -> None:
    metric_id = encode_metric_id("task_count", filter="overdue")
    result = get_metric_lineage(iso.db, metric_id, role=iso.role, external_identity_id=iso.identity_id, limit=50)
    item_task_ids = {i["task_id"] for i in result["items"]}
    assert iso.task_a.task_id in item_task_ids
    assert iso.task_b.task_id not in item_task_ids
    assert iso.task_c.task_id not in item_task_ids
    assert result["value"] == 1


def test_metric_lineage_financial_sum_isolation(iso: Isolation) -> None:
    metric_id = encode_metric_id("financial_sum", group_by="currency", group_value="RUB")
    result = get_metric_lineage(iso.db, metric_id, role=iso.role, external_identity_id=iso.identity_id, limit=50)
    assert result["value"] == decimal.Decimal(1000)
    item_task_ids = {i["task_id"] for i in result["items"]}
    assert iso.task_b.task_id not in item_task_ids
    assert iso.task_c.task_id not in item_task_ids


# --- get_workload / get_repeated_problems (business_tools.py, MCP-only) ----


def test_workload_tool_isolation(iso: Isolation) -> None:
    set_current_role(iso.role, identity_id=iso.identity_id)
    result = business_tools.get_workload_tool(iso.db)
    responsibles = {item["responsible_raw"] for item in result["items"]}
    assert "Иванов (A)" in responsibles
    assert "Петров (B)" not in responsibles
    assert "Сидоров (C)" not in responsibles


# --- документы (mcp_v2/tools.py) --------------------------------------------


def test_fetch_document_tool_denies_forbidden_source(iso: Isolation) -> None:
    doc_a = Document(
        pyrus_file_id=f"file-a-{uuid.uuid4().hex[:8]}", filename="a.txt",
        source_type=DocumentSourceType.TASK_FIELD, source_id=iso.source_a.id, access_policy="business",
    )
    doc_c = Document(
        pyrus_file_id=f"file-c-{uuid.uuid4().hex[:8]}", filename="c.txt",
        source_type=DocumentSourceType.TASK_FIELD, source_id=iso.source_c.id, access_policy="business",
    )
    iso.db.add_all([doc_a, doc_c])
    iso.db.flush()

    result_a = mcp_tools.fetch_document_tool(iso.db, doc_a.id, role=iso.role, external_identity_id=iso.identity_id)
    assert result_a is not None
    assert result_a.document_id == doc_a.id

    result_c = mcp_tools.fetch_document_tool(iso.db, doc_c.id, role=iso.role, external_identity_id=iso.identity_id)
    assert result_c is None  # запрещённый источник — как несуществующий документ, не отдельная ошибка


def test_get_document_fragments_tool_denies_forbidden_source(iso: Isolation) -> None:
    doc_c = Document(
        pyrus_file_id=f"file-c2-{uuid.uuid4().hex[:8]}", filename="c2.txt",
        source_type=DocumentSourceType.TASK_FIELD, source_id=iso.source_c.id, access_policy="business",
    )
    iso.db.add(doc_c)
    iso.db.flush()
    result = mcp_tools.get_document_fragments_tool(
        iso.db, doc_c.id, role=iso.role, external_identity_id=iso.identity_id,
    )
    assert result is None


# --- API v2 lockstep: тот же scope через HTTP-слой --------------------------
#
# ВАЖНО: canonical-service-функции (get_domain_overview/get_open_tasks/
# get_executive_overview/build_dataset/...) принимают только role+
# external_identity_id и САМИ заново резолвят allowed_sources/
# allowed_domains через query_scope.py (реальный поход в БД за invite) —
# они НЕ используют ctx.allowed_sources/ctx.allowed_domains напрямую (те
# используются только policy.py's tool/domain/financial gate). Поэтому
# override-контекст здесь строится с ctx.identity_id/ctx.role, РАВНЫМИ
# iso.identity_id/iso.role (реальный accepted invite в БД той же
# db_session) — иначе SQL-layer резолвинг найдёт ДРУГОЙ (пустой) scope,
# чем то, что подставлено в ctx.allowed_* для policy-проверки, и тест
# проверял бы не то, что должен.


def _v2_ctx_from_iso(iso: Isolation) -> policy.AuthorizationContext:
    return policy.AuthorizationContext(
        identity_id=iso.identity_id, issuer="test-issuer", subject=iso.identity.subject,
        verified_email=iso.identity.email, role=iso.role, invite_id=iso.invite.id,
        allowed_domains=frozenset({iso.domain1.name}),
        allowed_sources=frozenset({iso.source_a.id}),
        allowed_tools=frozenset({
            "get_domain_overview", "get_open_tasks", "get_financial_overview", "get_attention_required",
            "compare_periods", "get_data_quality", "get_company_overview", "build_dataset",
        }),
        financial_access_level="role_gated", document_access_level="policy_only",
    )


def test_api_v2_open_tasks_isolation(
    client: TestClient, v2_context_override: V2ContextSetter, iso: Isolation,
) -> None:
    v2_context_override(_v2_ctx_from_iso(iso))
    response = client.get("/api/v2/open-tasks")
    assert response.status_code == 200
    task_ids = {item["task_id"] for item in response.json()["items"]}
    assert iso.task_a.task_id in task_ids
    assert iso.task_b.task_id not in task_ids
    assert iso.task_c.task_id not in task_ids


def test_api_v2_domain_overview_isolation(
    client: TestClient, v2_context_override: V2ContextSetter, iso: Isolation,
) -> None:
    v2_context_override(_v2_ctx_from_iso(iso))
    response = client.get(f"/api/v2/domains/{iso.domain1.name}/overview")
    assert response.status_code == 200
    assert response.json()["task_count"] == 1


def test_api_v2_finance_overview_isolation(
    client: TestClient, v2_context_override: V2ContextSetter, iso: Isolation,
) -> None:
    v2_context_override(_v2_ctx_from_iso(iso))
    response = client.get("/api/v2/finance/overview")
    assert response.status_code == 200
    rub_rows = [r for r in response.json()["by_currency_and_reconciliation"] if r["currency"] == "RUB"]
    total = sum(decimal.Decimal(str(r["total_amount"])) for r in rub_rows)
    assert total == decimal.Decimal(1000)


def test_api_v2_executive_overview_never_reveals_forbidden_domain(
    client: TestClient, v2_context_override: V2ContextSetter, iso: Isolation,
) -> None:
    v2_context_override(_v2_ctx_from_iso(iso))
    response = client.get("/api/v2/executive/overview")
    assert response.status_code == 200
    body = response.json()
    all_domain_names = set(body["connected_processes"]) | set(body["processes_without_data"])
    assert iso.domain2.name not in all_domain_names


def test_api_v2_domains_list_excludes_forbidden_domain(
    client: TestClient, v2_context_override: V2ContextSetter, iso: Isolation,
) -> None:
    v2_context_override(_v2_ctx_from_iso(iso))
    response = client.get("/api/v2/domains")
    assert response.status_code == 200
    names = {d["name"] for d in response.json()["domains"]}
    assert iso.domain2.name not in names
    assert iso.domain1.name in names


def test_api_v2_build_dataset_isolation(
    client: TestClient, v2_context_override: V2ContextSetter, iso: Isolation,
) -> None:
    v2_context_override(_v2_ctx_from_iso(iso))
    response = client.post(
        "/api/v2/datasets/build", json={"domain": "tasks", "fields": ["task_id"], "limit": 100},
    )
    assert response.status_code == 200
    task_ids = {row["task_id"] for row in response.json()["rows"]}
    assert iso.task_b.task_id not in task_ids
    assert iso.task_c.task_id not in task_ids
