"""GATE D.3, раздел 8: подтверждённые владельцем баги диагностических и
операционных инструментов.

8.1 owner_access_source_count возвращался как 51 — это область метрик по
    умолчанию, а не то, что доступно владельцу (owner_access_enabled=true
    стоит у всех 107 источников).
8.2 authentication_type не возвращался вообще.
8.3 счётчик инструментов не различал бэкенд и закэшированный снапшот
    ChatGPT-коннектора.
8.5 get_attention_required отдавал ВНУТРЕННИЙ pyrus_tasks.id вместо
    настоящего task_id Pyrus, без заголовка и без ссылки.
8.6 в операционный топ попадали источники «НЕ ИСПОЛЬЗОВАТЬ»/архив/дубли.
"""

import datetime
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.enums import SourceGovernanceStatus, SourceType
from app.db.models.canonical import TaskFact
from app.db.models.search_document import TaskSearchDocument
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask
from app.integrations.mcp_v2 import catalog_tools
from app.services.auth import policy
from app.services.canonical.attention_required import get_attention_required

_OWNER_FULL_CTX = policy.AuthorizationContext(
    identity_id=None, issuer="api_key", subject="owner", verified_email=None,
    role="owner_full", invite_id=None,
    allowed_domains=policy.ALL, allowed_sources=policy.ALL, allowed_tools=policy.ALL,
    document_access_level="full", financial_access_level="full",
    allow_restricted=True, allow_highly_restricted=True,
)


def _make_source(
    db: Session, *, name: str, default_metrics: bool, owner_access: bool = True
) -> PyrusSource:
    source = PyrusSource(
        pyrus_source_id=str(uuid.uuid4().int % 900_000 + 1000),
        name=name,
        source_type=SourceType.FORM,
        enabled=True,
        governance_status=SourceGovernanceStatus.APPROVED_ACTIVE,
        raw_sync_enabled=True,
        owner_access_enabled=owner_access,
        default_metrics_included=default_metrics,
        ai_analysis_enabled=True,
    )
    db.add(source)
    db.flush()
    return source


def _make_overdue_task(db: Session, source: PyrusSource, *, title: str) -> PyrusTask:
    """db_session оборачивает РЕАЛЬНУЮ dev-БД в SAVEPOINT, где уже есть
    тысячи настоящих просроченных задач, а _overdue_items сортирует по
    due_date ASC. Ставим заведомо самый старый срок, иначе фикстура
    гарантированно не попадёт в первые limit_per_reason строк — тот же
    класс ловушки, что уже ловился в этой сессии на нескольких тестах."""
    now = datetime.datetime.now(tz=datetime.UTC)
    ancient_due = datetime.datetime(1990, 1, 1, tzinfo=datetime.UTC)
    pyrus_task_id = uuid.uuid4().int % 900_000_000 + 1_000_000_000
    task = PyrusTask(
        pyrus_task_id=pyrus_task_id, form_id=1, create_date=now, last_modified_date=now,
        current_step=1, first_seen_at=now, last_seen_at=now, is_archived=False,
        normalized_payload={"id": pyrus_task_id, "fields": [], "comments": []},
    )
    db.add(task)
    db.flush()
    db.add(
        TaskFact(
            task_id=task.id, source_id=source.id, create_date=now,
            due_date=ancient_due,
            is_open=True, is_overdue=True, business_status="open",
            pyrus_is_archived=False, data_quality_score=50, completeness=0.5,
            freshness_status="fresh", computed_at=now,
        )
    )
    db.add(
        TaskSearchDocument(
            task_id=task.id, pyrus_task_id=pyrus_task_id, primary_source_id=source.id,
            title=title, text_content=title, last_modified_date=now, indexed_at=now,
        )
    )
    db.flush()
    return task


def test_connection_info_separates_owner_access_from_default_metrics(db_session: Session) -> None:
    """8.1: два РАЗНЫХ вопроса — что доступно владельцу и что входит в KPI
    по умолчанию — раньше отвечались одним числом."""
    _make_source(db_session, name=f"Каноническая {uuid.uuid4().hex[:6]}", default_metrics=True)
    _make_source(db_session, name=f"Архивная {uuid.uuid4().hex[:6]}", default_metrics=False)

    info = catalog_tools.get_connection_info_tool(db_session, _OWNER_FULL_CTX, total_tool_count=27)

    assert info["owner_access_source_count"] >= info["default_metrics_source_count"]
    assert (
        info["excluded_from_default_metrics_count"]
        == info["owner_access_source_count"] - info["default_metrics_source_count"]
    )
    assert info["raw_sync_source_count"] >= 1
    assert "source_count_note" in info


def test_connection_info_reports_authentication_type_and_tool_counts(db_session: Session) -> None:
    """8.2/8.3: тип аутентификации отсутствовал; счётчик инструментов не
    различал бэкенд и снапшот коннектора."""
    info = catalog_tools.get_connection_info_tool(db_session, _OWNER_FULL_CTX, total_tool_count=27)

    assert info["authentication_type"] == "api_key"
    assert info["role"] == "owner_full"
    assert info["backend_tool_count"] == 27
    # Сервер не может знать, что закэшировал коннектор — честный null,
    # а не догадка.
    assert info["connector_snapshot_tool_count"] is None


def test_connection_info_authentication_type_oauth_for_non_api_key() -> None:
    oauth_ctx = policy.AuthorizationContext(
        identity_id=1, issuer="https://example.auth0.com/", subject="sub", verified_email=None,
        role="owner_full", invite_id=None,
        allowed_domains=policy.ALL, allowed_sources=policy.ALL, allowed_tools=policy.ALL,
        document_access_level="full", financial_access_level="full",
    )
    assert catalog_tools._authentication_type(oauth_ctx) == "oauth"


def test_attention_required_returns_real_pyrus_task_id_title_and_url(db_session: Session) -> None:
    """8.5: наружу отдавался внутренний первичный ключ Hub — по нему нельзя
    ни открыть задачу, ни вызвать другой инструмент."""
    source = _make_source(db_session, name=f"Каноническая {uuid.uuid4().hex[:6]}", default_metrics=True)
    task = _make_overdue_task(db_session, source, title="Просроченная задача-фикстура")

    result = get_attention_required(db_session, limit_per_reason=200)
    item = next((i for i in result["items"] if i.get("pyrus_task_id") == task.pyrus_task_id), None)

    assert item is not None, "просроченная задача канонического источника должна попасть в топ"
    assert item["task_id"] == task.pyrus_task_id
    assert item["task_id"] != task.id, "не внутренний первичный ключ"
    assert item["title"] == "Просроченная задача-фикстура"
    assert item["pyrus_url"] == f"https://pyrus.com/t#id{task.pyrus_task_id}"


def test_attention_required_excludes_non_canonical_sources_by_default(db_session: Session) -> None:
    """8.6: «НЕ ИСПОЛЬЗОВАТЬ»/архивные формы вытесняли реальные сигналы из
    операционного топа. Данные не удаляются — владелец получает их явным
    include_non_canonical=True."""
    legacy = _make_source(
        db_session, name=f"НЕ ИСПОЛЬЗОВАТЬ Заявка {uuid.uuid4().hex[:6]}", default_metrics=False
    )
    legacy_task = _make_overdue_task(db_session, legacy, title="Задача мёртвой формы")

    default_result = get_attention_required(db_session, limit_per_reason=200)
    default_ids = {i.get("pyrus_task_id") for i in default_result["items"]}
    assert legacy_task.pyrus_task_id not in default_ids
    assert default_result["scope"] == "canonical_current_sources"

    owner_result = get_attention_required(
        db_session, limit_per_reason=200, include_non_canonical=True
    )
    owner_ids = {i.get("pyrus_task_id") for i in owner_result["items"]}
    assert legacy_task.pyrus_task_id in owner_ids
    assert owner_result["scope"] == "all_authorized_sources"


def test_attention_required_does_not_invent_ids_for_non_task_signals(db_session: Session) -> None:
    """stalled_synchronization относится к источнику, а не к задаче — для
    таких сигналов идентификатор задачи должен быть честным None, а не
    подставленным значением."""
    result = get_attention_required(db_session, limit_per_reason=200)
    for item in result["items"]:
        if item["reason_code"] == "stalled_synchronization":
            assert item["pyrus_task_id"] is None
            assert item["pyrus_url"] is None


def test_source_flags_are_queryable_for_diagnostics(db_session: Session) -> None:
    """Страховка от регресса счётчиков: owner_access и default_metrics —
    независимые колонки, а не производные друг от друга."""
    owner_only = _make_source(
        db_session, name=f"Только владельцу {uuid.uuid4().hex[:6]}", default_metrics=False
    )
    row = db_session.execute(
        select(PyrusSource).where(PyrusSource.id == owner_only.id)
    ).scalar_one()
    assert row.owner_access_enabled is True
    assert row.default_metrics_included is False


def test_canonical_backfill_can_be_scoped_to_specific_sources(db_session: Session) -> None:
    """GATE D.3: после расширения маппинга (валюта / номер ПП / дата
    платежа) нужно пересчитать ТОЛЬКО финансовые источники. Безусловный
    прогон затронул бы ~44 тыс. задач на VM, который сегодня уже пережил
    host-level OOM, убивший антивирус и остановивший документный контур на
    3.3 часа."""
    from app.services.canonical.backfill import backfill_canonical_batch

    wanted = _make_source(db_session, name=f"Финансовый {uuid.uuid4().hex[:6]}", default_metrics=True)
    other = _make_source(db_session, name=f"Прочий {uuid.uuid4().hex[:6]}", default_metrics=True)
    wanted_task = _make_overdue_task(db_session, wanted, title="Задача финансового источника")
    other_task = _make_overdue_task(db_session, other, title="Задача другого источника")

    from app.db.models.task import PyrusTaskSource

    db_session.add(PyrusTaskSource(task_id=wanted_task.id, source_id=wanted.id))
    db_session.add(PyrusTaskSource(task_id=other_task.id, source_id=other.id))
    db_session.flush()

    result = backfill_canonical_batch(
        db_session, after_task_id=min(wanted_task.id, other_task.id) - 1,
        batch_size=50, source_ids=[wanted.id],
    )
    assert result.tasks_scanned >= 1
    # Задача другого источника не должна попасть в выборку вовсе.
    assert result.tasks_scanned <= 1
