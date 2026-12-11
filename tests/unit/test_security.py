from app.core.security import generate_secret, hash_password, redact_mapping, verify_password


def test_hash_and_verify_password_roundtrip() -> None:
    password = "Sup3rSecret!"
    hashed = hash_password(password)
    assert hashed != password
    assert verify_password(password, hashed) is True
    assert verify_password("wrong-password", hashed) is False


def test_generate_secret_is_random_and_reasonably_long() -> None:
    first = generate_secret()
    second = generate_secret()
    assert first != second
    assert len(first) > 20


def test_redact_mapping_masks_sensitive_keys_recursively() -> None:
    data = {
        "username": "ivan",
        "password": "hunter2",
        "Authorization": "Bearer abc123",
        "nested": {"security_key": "xyz", "note": "ok"},
    }
    redacted = redact_mapping(data)
    assert redacted["username"] == "ivan"
    assert redacted["password"] == "[REDACTED]"
    assert redacted["Authorization"] == "[REDACTED]"
    assert redacted["nested"]["security_key"] == "[REDACTED]"
    assert redacted["nested"]["note"] == "ok"
