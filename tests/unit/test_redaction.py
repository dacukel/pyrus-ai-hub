from app.services.redaction import RedactionService, scan_for_leaks


def test_email_is_redacted() -> None:
    r = RedactionService()
    assert r.redact("Пишите на user@example.test по любым вопросам") == (
        "Пишите на [EMAIL_1] по любым вопросам"
    )
    assert r.report() == {"email": 1}


def test_ru_phone_is_redacted() -> None:
    r = RedactionService()
    assert r.redact("Звоните +7 (999) 123-45-67") == "Звоните [PHONE_1]"


def test_ru_phone_with_8_prefix_is_redacted() -> None:
    r = RedactionService()
    result = r.redact("Тел: 89991234567")
    assert "[PHONE_1]" in result
    assert "8999" not in result


def test_international_phone_is_redacted() -> None:
    r = RedactionService()
    result = r.redact("Contact +1 415 555 0132 for support")
    assert "[PHONE_1]" in result


def test_bank_card_is_redacted() -> None:
    r = RedactionService()
    result = r.redact("Карта 4276 1234 5678 9012 заблокирована")
    assert "[CARD_1]" in result
    assert "4276" not in result


def test_snils_is_redacted() -> None:
    r = RedactionService()
    result = r.redact("СНИЛС: 123-456-789 00")
    assert "[SNILS_1]" in result


def test_passport_pattern_is_redacted() -> None:
    r = RedactionService()
    result = r.redact("Паспорт 45 12 345678 выдан")
    assert "[PASSPORT_RU_1]" in result


def test_bank_account_is_redacted() -> None:
    r = RedactionService()
    result = r.redact("Счёт 40817810000000000001 для перевода")
    assert "[BANK_ACCOUNT_1]" in result


def test_bearer_token_is_redacted() -> None:
    r = RedactionService()
    result = r.redact("Header: Bearer sk-abcdEFGH12345678ijkl")
    assert "Bearer" not in result or "[BEARER_TOKEN_1]" in result
    assert "abcdEFGH12345678ijkl" not in result


def test_authorization_header_is_redacted() -> None:
    r = RedactionService()
    result = r.redact("Authorization: Bearer xyz7000000001abcdef")
    assert "[AUTHORIZATION_HEADER_1]" in result


def test_jwt_is_redacted() -> None:
    r = RedactionService()
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dQw4w9WgXcQ_abc123"
    result = r.redact(f"token={jwt}")
    assert jwt not in result


def test_private_key_block_is_redacted() -> None:
    r = RedactionService()
    key_block = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIBOgIBAAJBAK...\n"
        "-----END RSA PRIVATE KEY-----"
    )
    result = r.redact(f"See key:\n{key_block}\nThanks")
    assert "BEGIN RSA PRIVATE KEY" not in result
    assert "[PRIVATE_KEY_1]" in result


def test_password_like_field_is_redacted() -> None:
    r = RedactionService()
    result = r.redact("password: hunter2secret")
    assert "hunter2secret" not in result
    assert "[PASSWORD_1]" in result


def test_cookie_is_redacted() -> None:
    r = RedactionService()
    result = r.redact("Cookie: session_id=abc123def456; other=1")
    assert "[COOKIE_1]" in result


def test_url_with_secret_query_param_is_redacted() -> None:
    r = RedactionService()
    result = r.redact("See https://example.com/reset?token=abcDEF123456 for details")
    assert "abcDEF123456" not in result
    assert "[URL_SECRET_1]" in result


def test_api_key_pattern_is_redacted() -> None:
    r = RedactionService()
    result = r.redact("api_key: 7000000001abcdef7000000001abcdef")
    assert "[API_KEY_1]" in result


def test_same_value_gets_same_alias_within_task() -> None:
    r = RedactionService()
    text1 = r.redact("Контакт: user@example.test")
    text2 = r.redact("Повторно указан user@example.test в задаче")
    assert text1 is not None and text2 is not None
    assert "[EMAIL_1]" in text1
    assert "[EMAIL_1]" in text2
    assert r.report() == {"email": 1}


def test_different_values_get_different_aliases() -> None:
    r = RedactionService()
    text = r.redact("Контакты: user@example.test и ivan@example.ru")
    assert text is not None
    assert "[EMAIL_1]" in text
    assert "[EMAIL_2]" in text
    assert r.report() == {"email": 2}


def test_redact_none_and_empty_string_are_noop() -> None:
    r = RedactionService()
    assert r.redact(None) is None
    assert r.redact("") == ""
    assert r.report() == {}


def test_redact_text_without_pii_is_unchanged() -> None:
    r = RedactionService()
    text = "VPN не подключается второй день, сроки горят"
    assert r.redact(text) == text


def test_scan_for_leaks_detects_email_in_nested_structure() -> None:
    payload = {"fields": {"a": "ok"}, "comments": [{"text": "contact user@example.test"}]}
    findings = scan_for_leaks(payload)
    assert findings.get("email") == 1


def test_scan_for_leaks_empty_when_clean() -> None:
    payload = {"fields": {"Проблема": "[EMAIL_1] не может войти"}, "comments": []}
    assert scan_for_leaks(payload) == {}


def test_scan_for_leaks_does_not_flag_own_structural_comment_id() -> None:
    """Регрессия: реальный 10-значный pyrus comment_id случайно совпадал
    с паттерном passport_ru — живой тест Этапа D дал ложный
    blocked_by_redaction на служебном ID, а не на контенте."""
    payload = {
        "task_id": 95647949,
        "comments": [{"comment_id": "7000000001", "text": "Всё решилось"}],
    }
    assert scan_for_leaks(payload) == {}


def test_scan_for_leaks_still_detects_passport_pattern_in_actual_text() -> None:
    payload = {"fields": {"Проблема": "Паспорт 45 12 345678 утерян"}}
    assert scan_for_leaks(payload) == {"passport_ru": 1}
