"""Продолжение Этапа G4, раздел 21: seed ролевых политик — идемпотентно,
не назначает политики документам."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.document import DocumentAccessPolicy
from app.services.documents.access_policies import DEFAULT_POLICIES, seed_default_access_policies


def test_seed_creates_all_default_policies(db_session: Session) -> None:
    # БД в тестах общая (SAVEPOINT-изоляция) — реальный seed уже мог быть
    # выполнен живьём ранее, поэтому не требуем created==len(...) (может
    # быть 0 created + N updated при повторном запуске) — проверяем, что
    # ВСЕ политики в итоге существуют, что и есть реальный инвариант.
    result = seed_default_access_policies(db_session)
    assert result["created"] + result["updated"] == len(DEFAULT_POLICIES)
    count = db_session.execute(select(DocumentAccessPolicy)).scalars().all()
    names = {p.name for p in count}
    assert {spec.name for spec in DEFAULT_POLICIES} <= names


def test_seed_is_idempotent(db_session: Session) -> None:
    seed_default_access_policies(db_session)
    result2 = seed_default_access_policies(db_session)
    assert result2["created"] == 0
    assert result2["updated"] == len(DEFAULT_POLICIES)


def test_owner_policy_includes_admin_role(db_session: Session) -> None:
    seed_default_access_policies(db_session)
    policy = db_session.execute(
        select(DocumentAccessPolicy).where(DocumentAccessPolicy.name == "owner_full")
    ).scalar_one()
    assert "admin" in policy.roles
    assert "owner" in policy.roles
