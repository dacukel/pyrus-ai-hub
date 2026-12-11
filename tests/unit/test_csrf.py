from app.web.csrf import ANONYMOUS_BINDING, generate_csrf_token, verify_csrf_token


def test_valid_token_verifies() -> None:
    token = generate_csrf_token("secret-1", ANONYMOUS_BINDING)
    assert verify_csrf_token("secret-1", ANONYMOUS_BINDING, token) is True


def test_token_for_different_binding_is_rejected() -> None:
    token = generate_csrf_token("secret-1", "session-a")
    assert verify_csrf_token("secret-1", "session-b", token) is False


def test_token_signed_with_different_secret_is_rejected() -> None:
    token = generate_csrf_token("secret-1", ANONYMOUS_BINDING)
    assert verify_csrf_token("secret-2", ANONYMOUS_BINDING, token) is False


def test_missing_token_is_rejected() -> None:
    assert verify_csrf_token("secret-1", ANONYMOUS_BINDING, None) is False
    assert verify_csrf_token("secret-1", ANONYMOUS_BINDING, "") is False


def test_garbage_token_is_rejected() -> None:
    assert verify_csrf_token("secret-1", ANONYMOUS_BINDING, "not-a-real-token") is False
