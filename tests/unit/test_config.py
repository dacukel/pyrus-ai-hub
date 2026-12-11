import pytest

from app.core.config import Settings
from app.core.exceptions import OpenAIConfigurationError, PyrusConfigurationError


def test_defaults_are_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    # ENABLE_MCP=true в реальном .env этого окружения (Этап F, сознательно
    # включён) — убираем именно эту переменную окружения процесса, чтобы
    # проверить безопасное значение ПО УМОЛЧАНИЮ класса, а не текущий деплой.
    monkeypatch.delenv("ENABLE_MCP", raising=False)
    settings = Settings(_env_file=None)
    assert settings.read_only_mode is True
    assert settings.enable_writeback is False
    assert settings.enable_batch is False
    assert settings.enable_embeddings is False
    assert settings.enable_webhook is False
    assert settings.enable_gpt_action is False
    assert settings.enable_mcp is False


def test_pyrus_not_configured_without_credentials() -> None:
    settings = Settings(_env_file=None, pyrus_login="", pyrus_security_key="")
    assert settings.is_pyrus_configured is False
    with pytest.raises(PyrusConfigurationError):
        settings.require_pyrus_credentials()


def test_pyrus_configured_with_credentials() -> None:
    settings = Settings(
        _env_file=None, pyrus_login="bot@example.com", pyrus_security_key="secret"
    )
    assert settings.is_pyrus_configured is True
    settings.require_pyrus_credentials()


def test_pyrus_task_url_none_when_template_not_configured() -> None:
    """"Не настроено" -> None, не нерабочая ссылка — раздел G4/25 ("не
    выдумывай отсутствующие значения")."""
    settings = Settings(_env_file=None, pyrus_task_url_template="")
    assert settings.pyrus_task_url(7000000001) is None


def test_pyrus_task_url_formats_configured_template() -> None:
    """GATE D: шаблон https://pyrus.com/t#id{pyrus_task_id} — live-проверен
    на 30 реальных задачах через авторизованную браузерную сессию Pyrus
    (2026-08-26), все 30 открыли верную карточку без единой ошибки."""
    settings = Settings(
        _env_file=None, pyrus_task_url_template="https://pyrus.com/t#id{pyrus_task_id}"
    )
    assert settings.pyrus_task_url(7000000001) == "https://pyrus.com/t#id7000000001"


def test_openai_not_configured_without_key() -> None:
    settings = Settings(_env_file=None, openai_api_key="")
    assert settings.is_openai_configured is False
    with pytest.raises(OpenAIConfigurationError):
        settings.require_openai_credentials()


def test_production_forbids_task_content_logging() -> None:
    with pytest.raises(ValueError, match="LOG_INCLUDE_TASK_CONTENT"):
        Settings(
            _env_file=None,
            app_env="production",
            log_include_task_content=True,
            session_cookie_secure=True,
        )


def test_production_forbids_insecure_session_cookie() -> None:
    with pytest.raises(ValueError, match="SESSION_COOKIE_SECURE"):
        Settings(_env_file=None, app_env="production", session_cookie_secure=False)


def test_production_allows_secure_session_cookie() -> None:
    settings = Settings(_env_file=None, app_env="production", session_cookie_secure=True)
    assert settings.session_cookie_secure is True


# --- Этап G3, раздел 4: repr()/str() не должны раскрывать секреты -----------
# Найдено при диагностике зависшего sync: необработанное исключение внутри
# execute_run() породило rich-traceback, который напечатал repr(Settings(...))
# как значение локальной переменной кадра стека — включая реальные (хоть и
# обрезанные rich'ем) фрагменты session_secret/integration_api_key/
# mcp_internal_token/pyrus_security_key/openai_api_key/
# raw_payload_encryption_key/database_url. __repr_args__ должен маскировать
# эти поля в ЛЮБОМ repr()/str()/traceback.


_SECRET_FIELD_VALUES = {
    "session_secret": "sess-secret-value-12345",
    "integration_api_key": "integration-key-value-12345",
    "mcp_internal_token": "mcp-token-value-12345",
    "database_url": "postgresql+psycopg://pyrus_ai:realpassword@postgres:5432/pyrus_ai",
    "pyrus_security_key": "pyrus-key-value-12345",
    "openai_api_key": "openai-test-placeholder",
    "openai_proxy_url": "http://proxy-user:proxy-password@host.docker.internal:10809",
    "raw_payload_encryption_key": "base64keyvalue12345",
}


def _settings_with_secrets() -> Settings:
    return Settings(_env_file=None, **_SECRET_FIELD_VALUES)  # type: ignore[arg-type]


def test_repr_masks_all_known_sensitive_fields() -> None:
    settings = _settings_with_secrets()
    rendered = repr(settings)
    for field_name, secret_value in _SECRET_FIELD_VALUES.items():
        assert secret_value not in rendered, f"{field_name} leaked into repr()"
    assert "***MASKED***" in rendered


def test_str_masks_all_known_sensitive_fields() -> None:
    settings = _settings_with_secrets()
    rendered = str(settings)
    for field_name, secret_value in _SECRET_FIELD_VALUES.items():
        assert secret_value not in rendered, f"{field_name} leaked into str()"


def test_repr_does_not_mask_non_sensitive_fields() -> None:
    settings = Settings(_env_file=None, app_env="production", session_cookie_secure=True)
    rendered = repr(settings)
    assert "app_env='production'" in rendered


def test_repr_masks_empty_secret_as_falsy_not_as_masked_marker() -> None:
    # Пустая строка (не настроено) не должна отображаться как "***MASKED***"
    # (это выглядело бы как настоящий секрет) — остаётся видимой пустой строкой.
    settings = Settings(_env_file=None, openai_api_key="")
    rendered = repr(settings)
    assert "openai_api_key=''" in rendered


def test_rich_traceback_locals_do_not_leak_secrets() -> None:
    """Раздел G3B: точное воспроизведение реального инцидента — необработанное
    исключение с settings в локальных переменных кадра стека печаталось через
    rich (используется typer по умолчанию), который рендерит repr() каждой
    локальной переменной. Без __repr_args__ это раскрывало усечённые, но
    реальные фрагменты секретов. Здесь — тот же путь рендеринга, что и в
    реальном traceback, без необходимости живого Redis/CLI/exec."""
    from io import StringIO

    from rich.console import Console
    from rich.traceback import Traceback

    settings = _settings_with_secrets()

    def _raise() -> None:
        raise RuntimeError("regression probe")

    try:
        _raise()
    except RuntimeError:
        import sys

        exc_type, exc_value, exc_tb = sys.exc_info()
        assert exc_type is not None and exc_value is not None and exc_tb is not None
        tb = Traceback.from_exception(exc_type, exc_value, exc_tb, show_locals=True)

    buffer = StringIO()
    console = Console(file=buffer, width=200, force_terminal=False)
    console.print(tb)
    rendered = buffer.getvalue()

    assert settings is not None  # держит объект живым в кадре стека для рендеринга выше
    for field_name, secret_value in _SECRET_FIELD_VALUES.items():
        assert secret_value not in rendered, f"{field_name} leaked into rich traceback"
