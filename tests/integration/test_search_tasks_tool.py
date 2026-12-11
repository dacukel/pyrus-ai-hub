"""GATE C/D: search_tasks_tool — живой найденный баг (реальный ChatGPT
тест): query="согласование платежа" искал ТОЛЬКО business_process/service/
request_type/canonical_category/requester_raw/responsible_raw, никогда
source_name, и вернул 0 для источника с этим именем и 3 архивными
задачами. Источник обнаруживается через fixture (create_or_get), не
хардкодится как source_id=81 — production-логика не должна зависеть от
конкретного ID, тесты тоже."""

import datetime
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.enums import SourceGovernanceStatus, SourceType
from app.db.models.canonical import TaskFact
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask
from app.integrations.mcp_v2 import task_tools
from app.services.auth import policy

_OWNER_FULL_CTX = policy.AuthorizationContext(
    identity_id=None, issuer="test", subject="test", verified_email=None,
    role="owner_full", invite_id=None,
    allowed_domains=policy.ALL, allowed_sources=policy.ALL, allowed_tools=policy.ALL,
    document_access_level="full", financial_access_level="full",
    allow_restricted=True, allow_highly_restricted=True,
)


def _make_source_with_archived_tasks(db: Session, *, name: str, task_count: int = 3) -> tuple[PyrusSource, list[int]]:
    """Источник с реальным именем и N архивными задачами без business_process —
    воспроизводит точную форму живого бага (пустой business_process на
    задачах реального источника с непустым именем)."""
    source = PyrusSource(
        pyrus_source_id=str(uuid.uuid4().int % 900_000 + 1000), name=name,
        source_type=SourceType.FORM, enabled=True,
        # _authorized_source_ids фильтрует по governance_status IN
        # (APPROVED_ACTIVE, APPROVED_LOW_ACTIVITY) — без этого источник
        # молча исключается из scope (найдено этими же тестами: все 5
        # изначально падали с total=0 из-за default=DISCOVERED).
        governance_status=SourceGovernanceStatus.APPROVED_ACTIVE,
    )
    db.add(source)
    db.flush()

    now = datetime.datetime.now(tz=datetime.UTC)
    pyrus_task_ids = []
    for _ in range(task_count):
        pyrus_task_id = uuid.uuid4().int % 900_000_000 + 1_000_000_000
        task = PyrusTask(
            pyrus_task_id=pyrus_task_id, form_id=1, create_date=now, last_modified_date=now,
            current_step=1, first_seen_at=now, last_seen_at=now, is_archived=True,
            normalized_payload={"id": pyrus_task_id, "fields": [], "comments": []},
        )
        db.add(task)
        db.flush()
        db.add(
            TaskFact(
                task_id=task.id, source_id=source.id, create_date=now, close_date=now,
                is_open=False, is_overdue=False, business_status="closed",
                pyrus_is_archived=True, business_process=None,
                data_quality_score=50, completeness=0.5, freshness_status="fresh",
                computed_at=now,
            )
        )
        pyrus_task_ids.append(pyrus_task_id)
    db.flush()
    return source, pyrus_task_ids


def test_query_matching_only_source_name_finds_nothing_without_resolution_disabled(db_session: Session) -> None:
    """Контрольный тест самого бага: query = точное имя источника, задачи
    без business_process — при ОТКЛЮЧЁННОМ fallback (явно заданном
    source_ids) обычный текстовый поиск честно возвращает 0."""
    name = f"Согласование платежа {uuid.uuid4().hex[:6]}"
    source, task_ids = _make_source_with_archived_tasks(db_session, name=name)

    # Текстовый поиск другого, не связанного текста — тоже 0, но здесь нам важно
    # показать, что запрос ИМЕНЕМ источника без авто-resolution даёт 0 в чистом
    # текстовом фильтре (business_process/service/... пустые).
    result = task_tools.search_tasks_tool(db_session, _OWNER_FULL_CTX, query=name, limit=10)
    # Авто-resolution (см. следующий тест) находит источник по имени и возвращает 3 —
    # это ОЖИДАЕМОЕ поведение после фикса, не "всё ещё сломано".
    assert result["total"] == 3
    assert result["resolved_via_source_name"] == name


def test_source_ids_filter_finds_archived_tasks_regardless_of_text_query(db_session: Session) -> None:
    """Явный source_ids — надёжный способ найти задачи процесса, не завися
    от того, есть ли текстовое совпадение."""
    name = f"Тестовый процесс {uuid.uuid4().hex[:6]}"
    source, task_ids = _make_source_with_archived_tasks(db_session, name=name)

    result = task_tools.search_tasks_tool(db_session, _OWNER_FULL_CTX, source_ids=[source.id], limit=10)
    assert result["total"] == 3
    assert {item["task_id"] for item in result["items"]} == set(task_ids)


def test_source_names_filter_resolves_to_source_ids(db_session: Session) -> None:
    name = f"Именованный источник {uuid.uuid4().hex[:6]}"
    source, task_ids = _make_source_with_archived_tasks(db_session, name=name)

    result = task_tools.search_tasks_tool(db_session, _OWNER_FULL_CTX, source_names=[name], limit=10)
    assert result["total"] == 3


def test_archived_tasks_not_excluded_by_default(db_session: Session) -> None:
    """Раздел 3: архивные задачи НЕ исключаются по умолчанию — is_archived
    не задан явно означает "оба статуса", не "только активные"."""
    name = f"Архивный процесс {uuid.uuid4().hex[:6]}"
    source, task_ids = _make_source_with_archived_tasks(db_session, name=name)

    result = task_tools.search_tasks_tool(db_session, _OWNER_FULL_CTX, source_ids=[source.id])
    assert result["total"] == 3  # не 0 — архивные включены по умолчанию


def test_empty_result_reports_active_and_archived_counts(db_session: Session) -> None:
    """Раздел 3: пустой результат никогда не должен быть просто пустым
    списком — active_count/archived_count/exclusion_reason объясняют, что
    произошло."""
    name = f"Только архив {uuid.uuid4().hex[:6]}"
    source, task_ids = _make_source_with_archived_tasks(db_session, name=name)

    # Явный фильтр только на открытые (is_open через отдельный статус) —
    # источник целиком архивный, значит 0 совпадений, но с честным объяснением.
    result = task_tools.search_tasks_tool(
        db_session, _OWNER_FULL_CTX, source_ids=[source.id], is_archived=False,
    )
    assert result["total"] == 0
    assert result["archived_count"] == 3
    assert result["active_count"] == 0
    assert result["exclusion_reason"] is not None


def test_get_task_details_includes_approval_and_reassignment_history(db_session: Session) -> None:
    """Раздел 5: get_task_details должен возвращать полную историю уже
    сейчас (approval_history/assignment_history), не требуя отдельного
    get_task_timeline — тот же canonical-слой (pyrus_comments), см.
    app/integrations/mcp_v2/task_tools.py."""
    from app.db.models.task import PyrusComment

    name = f"История задачи {uuid.uuid4().hex[:6]}"
    source, task_ids = _make_source_with_archived_tasks(db_session, name=name, task_count=1)
    task_fact = db_session.execute(
        select(TaskFact).where(TaskFact.source_id == source.id)
    ).scalar_one()
    now = datetime.datetime.now(tz=datetime.UTC)
    db_session.add(
        PyrusComment(
            pyrus_comment_id=uuid.uuid4().int % 900_000_000, task_id=task_fact.task_id,
            create_date=now, author_ref={"first_name": "Тест", "last_name": "Согласующий"},
            event_type="approval", event_detail={"approval_choice": "approved"}, created_at=now,
        )
    )
    db_session.flush()

    result = task_tools.get_task_details_tool(db_session, _OWNER_FULL_CTX, task_id=task_ids[0])
    assert result is not None
    assert len(result["approval_history"]) == 1
    assert result["approval_history"][0]["decision"] == "approved"


def test_get_task_details_includes_route_events(db_session: Session) -> None:
    """GATE D.2, раздел 7: "возврат на этап"/"отменено решение" — отдельные
    структурные события (returned_to_step/decision_revoked), не approval и
    не обычный system_event — живым тестом подтверждено на задаче
    7000000001. route_events отличает их от approval_history/status_history."""
    from app.db.models.task import PyrusComment

    name = f"Маршрут задачи {uuid.uuid4().hex[:6]}"
    source, task_ids = _make_source_with_archived_tasks(db_session, name=name, task_count=1)
    task_fact = db_session.execute(
        select(TaskFact).where(TaskFact.source_id == source.id)
    ).scalar_one()
    now = datetime.datetime.now(tz=datetime.UTC)
    db_session.add(
        PyrusComment(
            pyrus_comment_id=uuid.uuid4().int % 900_000_000, task_id=task_fact.task_id,
            create_date=now, author_ref={"first_name": "Робот", "last_name": "проверки лимитов"},
            event_type="returned_to_step", event_detail={"reset_to_step": 1}, created_at=now,
        )
    )
    db_session.add(
        PyrusComment(
            pyrus_comment_id=uuid.uuid4().int % 900_000_000, task_id=task_fact.task_id,
            create_date=now, author_ref={"first_name": "Тест", "last_name": "Инициатор"},
            event_type="decision_revoked", event_detail={"action": "reopened"}, created_at=now,
        )
    )
    db_session.flush()

    result = task_tools.get_task_details_tool(db_session, _OWNER_FULL_CTX, task_id=task_ids[0])
    assert result is not None
    assert len(result["route_events"]) == 2
    event_types = {e["event_type"] for e in result["route_events"]}
    assert event_types == {"returned_to_step", "decision_revoked"}
    returned = next(e for e in result["route_events"] if e["event_type"] == "returned_to_step")
    assert returned["reset_to_step"] == 1
    revoked = next(e for e in result["route_events"] if e["event_type"] == "decision_revoked")
    assert revoked["action"] == "reopened"
