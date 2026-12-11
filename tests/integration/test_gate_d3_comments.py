"""GATE D.3, разделы 12/20: тексты комментариев в get_task_details.

Раньше наружу отдавался только comment_count — сам разговор по задаче был
недоступен, хотя текст уже хранился в pyrus_comments.

Раздел 12 задаёт границу, которую легко перепутать: владелец ОБЯЗАН
видеть персональные и кадровые данные (паспорт, СНИЛС, телефоны — это
бизнес-данные компании), но НИКОГДА не должен получать учётные данные
(пароли, токены, ключи). Живой пример из мастер-промпта — задача
7000000001, где в комментариях есть и кадровые документы, и пароль.
"""

import datetime
import uuid

from sqlalchemy.orm import Session

from app.db.enums import SourceGovernanceStatus, SourceType
from app.db.models.canonical import TaskFact
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusComment, PyrusTask
from app.integrations.mcp_v2 import task_tools
from app.services.auth import policy
from app.services.redaction import redact_credentials

_OWNER_FULL_CTX = policy.AuthorizationContext(
    identity_id=None, issuer="api_key", subject="owner", verified_email=None,
    role="owner_full", invite_id=None,
    allowed_domains=policy.ALL, allowed_sources=policy.ALL, allowed_tools=policy.ALL,
    document_access_level="full", financial_access_level="full",
    allow_restricted=True, allow_highly_restricted=True,
)


def _make_task_with_comments(db: Session, comments: list[dict]) -> PyrusTask:
    source = PyrusSource(
        pyrus_source_id=str(uuid.uuid4().int % 900_000 + 1000),
        name=f"Источник комментариев {uuid.uuid4().hex[:6]}",
        source_type=SourceType.FORM, enabled=True,
        governance_status=SourceGovernanceStatus.APPROVED_ACTIVE,
        raw_sync_enabled=True, owner_access_enabled=True,
        default_metrics_included=True, ai_analysis_enabled=True,
    )
    db.add(source)
    db.flush()

    now = datetime.datetime.now(tz=datetime.UTC)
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
            is_open=True, is_overdue=False, business_status="open",
            pyrus_is_archived=False, data_quality_score=50, completeness=0.5,
            freshness_status="fresh", computed_at=now,
        )
    )
    for offset, spec in enumerate(comments):
        db.add(
            PyrusComment(
                pyrus_comment_id=uuid.uuid4().int % 900_000_000,
                task_id=task.id,
                create_date=now + datetime.timedelta(seconds=offset),
                author_ref=spec.get("author_ref", {"first_name": "Иван", "last_name": "Петров", "type": "user"}),
                event_type=spec.get("event_type", "comment"),
                text_redacted=spec.get("text"),
                event_detail=spec.get("event_detail"),
                created_at=now,
            )
        )
    db.flush()
    return task


def test_redact_credentials_masks_password_but_keeps_personal_data() -> None:
    """Раздел 12: ровно та граница, которую нельзя перепутать."""
    text = (
        "Пароль: Qw3rty!2026 для входа. "
        "СНИЛС 123-456-789 01, паспорт 45 12 345678, телефон +7 999 123-45-67."
    )
    redacted, categories = redact_credentials(text)

    assert "password" in categories
    assert "Qw3rty!2026" not in redacted
    # Кадровые данные владельцу НЕ режутся — это бизнес-данные компании.
    assert "123-456-789 01" in redacted
    assert "45 12 345678" in redacted
    assert "+7 999 123-45-67" in redacted


def test_redact_credentials_masks_tokens_and_keys() -> None:
    text = "Authorization: Bearer abcdef7000000001xyz\nAPI_KEY=sk-abcdefghijklmnop123456"
    redacted, categories = redact_credentials(text)
    assert categories, "учётные данные должны быть обнаружены"
    assert "sk-abcdefghijklmnop123456" not in redacted


def test_redact_credentials_leaves_clean_text_untouched() -> None:
    text = "Счёт оплачен 01.07.2025, сумма 1000 руб."
    redacted, categories = redact_credentials(text)
    assert categories == []
    assert redacted == text


def test_get_task_details_returns_comment_text(db_session: Session) -> None:
    """Раздел 20: не только comment_count."""
    task = _make_task_with_comments(
        db_session,
        [
            {"text": "Прошу согласовать оплату по счёту 1."},
            {"event_type": "approval", "event_detail": {"approval_choice": "approved"}},
        ],
    )

    result = task_tools.get_task_details_tool(db_session, _OWNER_FULL_CTX, task_id=task.pyrus_task_id)

    assert result is not None
    comments = result["comments"]
    assert len(comments) == 2
    first = comments[0]
    assert first["text"] == "Прошу согласовать оплату по счёту 1."
    assert first["text_availability"] == "plaintext"
    assert first["secret_detected"] is False
    assert first["author"]["name"] == "Иван Петров"
    assert first["author_type"] == "user"
    assert first["provenance"] == "pyrus_comments"

    approval = comments[1]
    assert approval["event_type"] == "approval"
    assert approval["approval_choice"] == "approved"


def test_get_task_details_redacts_credentials_in_comments(db_session: Session) -> None:
    """Раздел 12: пароль в комментарии маскируется и помечается, остальная
    кадровая информация задачи остаётся доступной."""
    task = _make_task_with_comments(
        db_session,
        [{"text": "Учётка создана. Пароль: SuperSecret123! СНИЛС 111-222-333 44"}],
    )

    result = task_tools.get_task_details_tool(db_session, _OWNER_FULL_CTX, task_id=task.pyrus_task_id)

    assert result is not None
    comment = result["comments"][0]
    assert comment["secret_detected"] is True
    assert comment["redaction_applied"] is True
    assert "password" in comment["secret_categories"]
    assert "SuperSecret123!" not in comment["text"]
    # Кадровые данные не пострадали.
    assert "111-222-333 44" in comment["text"]


def test_comments_without_stored_text_are_marked_not_stored(db_session: Session) -> None:
    """Честный пробел: для confidential-источников текст сознательно не
    сохранялся при синхронизации — это видно в ответе, а не выглядит как
    пустой комментарий."""
    task = _make_task_with_comments(db_session, [{"text": None, "event_type": "comment"}])

    result = task_tools.get_task_details_tool(db_session, _OWNER_FULL_CTX, task_id=task.pyrus_task_id)

    assert result is not None
    comment = result["comments"][0]
    assert comment["text"] is None
    assert comment["text_availability"] == "not_stored"


def test_comments_are_ordered_chronologically(db_session: Session) -> None:
    task = _make_task_with_comments(
        db_session,
        [{"text": "первый"}, {"text": "второй"}, {"text": "третий"}],
    )
    result = task_tools.get_task_details_tool(db_session, _OWNER_FULL_CTX, task_id=task.pyrus_task_id)
    assert result is not None
    assert [c["text"] for c in result["comments"]] == ["первый", "второй", "третий"]
