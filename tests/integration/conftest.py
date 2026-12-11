import subprocess
import uuid
from collections.abc import Callable, Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.dependencies import db_session_dependency
from app.core.config import get_settings
from app.core.security import hash_password
from app.db.models.user import User
from app.db.session import engine
from app.main import app
from app.services.auth import policy
from app.web.sessions import SESSION_COOKIE_NAME, create_session


@pytest.fixture(scope="session", autouse=True)
def _apply_migrations() -> None:
    """Применяет все Alembic-миграции один раз перед интеграционными тестами."""
    result = subprocess.run(
        ["alembic", "upgrade", "head"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.fixture
def db_session() -> Generator[Session, None, None]:
    """Изолированная сессия на один тест: SAVEPOINT + откат внешней транзакции.

    Официальный паттерн SQLAlchemy ("Joining a Session into an External
    Transaction") — приложенческий код (например, execute_run()) свободно
    вызывает db.commit()/db.rollback(), это фиксирует только вложенный
    SAVEPOINT. Откат внешней транзакции в конце теста отменяет ВСЕ изменения,
    включая уже "закоммиченные" изнутри теста. dev/production данные не
    затрагиваются, повторные прогоны pytest не накапливают тестовые строки.
    """
    connection = engine.connect()
    trans = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        yield session
    finally:
        session.close()
        trans.rollback()
        connection.close()


@pytest.fixture
def test_user(db_session: Session) -> User:
    user = User(
        username=f"test_user_{uuid.uuid4().hex[:12]}",
        password_hash=hash_password("Test_Password_123!"),
        is_active=True,
        is_admin=True,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


@pytest.fixture
def client(db_session: Session) -> Generator[TestClient, None, None]:
    """TestClient, у которого db_session_dependency подменена на изолированную
    SAVEPOINT-сессию — веб-запросы в тестах не затрагивают dev/production БД."""
    app.dependency_overrides[db_session_dependency] = lambda: db_session
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        del app.dependency_overrides[db_session_dependency]


def make_v2_context(
    db: Session,
    *,
    role: str | None = "owner",
    allowed_domains: policy.Scope | None = None,
    allowed_sources: policy.Scope | None = None,
    allowed_tools: policy.Scope | None = None,
    document_access_level: str = "policy_only",
    financial_access_level: str = "role_gated",
) -> policy.AuthorizationContext:
    """Этап G6.4, раздел 1: единственный разрешённый способ подставить
    identity в тестах API v2 — APP_ENV=test dependency override
    (production запрещает X-Role/synthetic identity целиком). role=None
    возвращает ANONYMOUS_CONTEXT (нет identity -> 401 у get_v2_context).
    Создаёт РЕАЛЬНУЮ (SAVEPOINT-изолированную, откатится в конце теста)
    ExternalIdentity строку — access_decisions.external_identity_id имеет
    FK на external_identities, синтетический id без реальной строки
    нарушил бы constraint при audit-записи."""
    if role is None:
        return policy.ANONYMOUS_CONTEXT

    from app.db.models.auth_v2 import ExternalIdentity

    identity = ExternalIdentity(
        provider="test", issuer="test-issuer", subject=f"test-subject-{role}-{uuid.uuid4().hex[:8]}",
        email=f"{role}-test@example.com", email_verified=True, status="active",
    )
    db.add(identity)
    db.flush()

    ALL = policy.ALL
    return policy.AuthorizationContext(
        identity_id=identity.id, issuer=identity.issuer, subject=identity.subject,
        verified_email=identity.email, role=role, invite_id=None,
        allowed_domains=ALL if allowed_domains is None else allowed_domains,
        allowed_sources=ALL if allowed_sources is None else allowed_sources,
        allowed_tools=ALL if allowed_tools is None else allowed_tools,
        document_access_level=document_access_level, financial_access_level=financial_access_level,
    )


V2ContextSetter = Callable[[policy.AuthorizationContext], None]


@pytest.fixture
def v2_context_override(db_session: Session) -> Generator[V2ContextSetter, None, None]:
    """Возвращает set_ctx(ctx) — подставляет AuthorizationContext в
    app.dependency_overrides[get_v2_context] на время теста; откатывается
    автоматически. Использование: set_ctx(make_v2_context(db_session, role="finance"))."""
    from app.api.routes.v2_business import get_v2_context

    def _set(ctx: policy.AuthorizationContext) -> None:
        app.dependency_overrides[get_v2_context] = lambda: ctx

    yield _set
    app.dependency_overrides.pop(get_v2_context, None)


@pytest.fixture
def v2_owner_client(
    client: TestClient, v2_context_override: V2ContextSetter, db_session: Session
) -> TestClient:
    """Готовый TestClient с уже подставленным owner AuthorizationContext
    (ALL scope) — для тестов, которым не важна конкретная роль/scope."""
    v2_context_override(make_v2_context(db_session, role="owner"))
    return client


@pytest.fixture
def authed_client(client: TestClient, db_session: Session, test_user: User) -> TestClient:
    """client с уже установленной валидной cookie-сессией test_user."""
    raw_token, _session_row = create_session(
        db_session, test_user, get_settings(), ip_address="127.0.0.1", user_agent="pytest"
    )
    client.cookies.set(SESSION_COOKIE_NAME, raw_token)
    return client
