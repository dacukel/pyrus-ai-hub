import datetime
import re

import pytest
import redis
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models.user import User
from app.web.sessions import SESSION_COOKIE_NAME, get_active_session


@pytest.fixture(autouse=True)
def _reset_login_rate_limit_key() -> None:
    """TestClient всегда шлёт запросы с одного синтетического IP — без сброса
    ключа тесты этого файла мешали бы друг другу через реальный Redis
    (limit=10/минуту общий на все тесты одного прогона)."""
    client = redis.Redis.from_url(get_settings().redis_url, socket_connect_timeout=3)
    try:
        client.delete("ratelimit:login_ip:testclient")
        yield
        client.delete("ratelimit:login_ip:testclient")
    finally:
        client.close()


def _extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match is not None, "csrf_token не найден на странице логина"
    return match.group(1)


def test_dashboard_requires_authentication_and_redirects_to_login(client: TestClient) -> None:
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_login_success_sets_httponly_cookie_and_redirects(
    client: TestClient, test_user: User
) -> None:
    login_page = client.get("/login")
    csrf_token = _extract_csrf(login_page.text)

    response = client.post(
        "/login",
        data={
            "username": test_user.username,
            "password": "Test_Password_123!",
            "csrf_token": csrf_token,
            "next": "/",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    set_cookie = response.headers.get("set-cookie", "")
    assert SESSION_COOKIE_NAME in set_cookie
    assert "HttpOnly" in set_cookie
    assert "samesite=lax" in set_cookie.lower()


def test_login_failure_wrong_password_shows_error(client: TestClient, test_user: User) -> None:
    login_page = client.get("/login")
    csrf_token = _extract_csrf(login_page.text)

    response = client.post(
        "/login",
        data={
            "username": test_user.username,
            "password": "wrong-password",
            "csrf_token": csrf_token,
            "next": "/",
        },
    )
    assert response.status_code == 400
    assert "Неверный логин или пароль" in response.text


def test_login_with_invalid_csrf_token_is_rejected(client: TestClient, test_user: User) -> None:
    response = client.post(
        "/login",
        data={
            "username": test_user.username,
            "password": "Test_Password_123!",
            "csrf_token": "forged-token",
            "next": "/",
        },
    )
    assert response.status_code == 400
    assert "устарела" in response.text.lower()


def test_login_rate_limited_after_many_attempts_from_same_ip(
    client: TestClient, test_user: User
) -> None:
    for _ in range(15):
        login_page = client.get("/login")
        csrf_token = _extract_csrf(login_page.text)
        response = client.post(
            "/login",
            data={
                "username": test_user.username,
                "password": "wrong-password",
                "csrf_token": csrf_token,
                "next": "/",
            },
        )
    assert response.status_code == 400
    assert "слишком много попыток" in response.text.lower() or "заблокирована" in response.text.lower()


def test_logout_invalidates_session(authed_client: TestClient, db_session: Session) -> None:
    raw_token = authed_client.cookies.get(SESSION_COOKIE_NAME)
    assert get_active_session(db_session, raw_token) is not None

    response = authed_client.post("/logout", follow_redirects=False)
    assert response.status_code == 303

    assert get_active_session(db_session, raw_token) is None


def test_logged_out_session_cannot_access_dashboard(
    authed_client: TestClient, db_session: Session
) -> None:
    authed_client.post("/logout")
    response = authed_client.get("/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_expired_session_is_rejected(
    authed_client: TestClient, db_session: Session, test_user: User
) -> None:
    from app.db.models.websession import UserSession

    raw_token = authed_client.cookies.get(SESSION_COOKIE_NAME)
    session_row = get_active_session(db_session, raw_token)
    assert session_row is not None
    db_session.query(UserSession).filter(UserSession.id == session_row.id).update(
        {"expires_at": datetime.datetime.now(tz=datetime.UTC) - datetime.timedelta(hours=1)}
    )
    db_session.commit()

    response = authed_client.get("/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_authenticated_user_can_reach_dashboard(authed_client: TestClient) -> None:
    response = authed_client.get("/")
    assert response.status_code == 200
    assert "Главная" in response.text
