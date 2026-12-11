from collections.abc import Iterable
from functools import lru_cache
from typing import Any, Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.exceptions import OpenAIConfigurationError, PyrusConfigurationError

AppEnv = Literal["development", "test", "production"]

# Раздел 4 Этапа G3 (найдено при диагностике зависшего sync): repr() объекта
# Settings по умолчанию печатает ВСЕ поля как есть, включая секреты — и
# попадает в traceback locals при необработанном исключении (rich выводит
# repr всех переменных в кадре стека). __repr_args__ ниже маскирует их для
# ЛЮБОГО будущего repr()/str()/traceback, не трогая сами значения полей —
# код, который реально ИСПОЛЬЗУЕТ settings.openai_api_key и т.п., не меняется.
_SENSITIVE_SETTINGS_FIELDS = frozenset(
    {
        "session_secret",
        "integration_api_key",
        "mcp_internal_token",
        "database_url",
        "redis_url",
        "pyrus_security_key",
        "openai_api_key",
        "openai_proxy_url",
        "raw_payload_encryption_key",
        "raw_payload_encryption_previous_keys",
        "document_encryption_key",
        "document_encryption_previous_keys",
        "auth_token_encryption_key",
        "auth_token_encryption_previous_keys",
        "mcp_v2_internal_token",
    }
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    def __repr_args__(self) -> Iterable[tuple[str | None, Any]]:
        for name, value in super().__repr_args__():
            if name in _SENSITIVE_SETTINGS_FIELDS and value:
                yield name, "***MASKED***"
            else:
                yield name, value

    app_env: AppEnv = "development"
    app_timezone: str = "Europe/Moscow"
    app_base_url: str = "http://127.0.0.1:8080"

    session_secret: str = "replace_me"
    integration_api_key: str = "replace_me"
    # Отдельный secret для MCP-сервера (не переиспользует другие ключи —
    # см. app/integrations/mcp/security.py и раздел 25 мастер-промпта Этапа F).
    mcp_internal_token: str = "replace_me"
    # "0.0.0.0" здесь безопасен: это bind ВНУТРИ контейнера, наружу порт публикуется
    # только как 127.0.0.1:8090 хоста (docker-compose ports) — LAN/интернет не видят его.
    mcp_server_host: str = "0.0.0.0"
    mcp_server_port: int = Field(default=8090, ge=1, le=65535)
    mcp_search_rate_limit_per_minute: int = Field(default=30, ge=1)
    mcp_fetch_rate_limit_per_minute: int = Field(default=60, ge=1)
    mcp_analytics_rate_limit_per_minute: int = Field(default=20, ge=1)
    mcp_search_default_limit: int = Field(default=20, ge=1, le=50)
    mcp_search_max_limit: int = Field(default=50, ge=1, le=50)

    database_url: str = "postgresql+psycopg://pyrus_ai:replace_me@postgres:5432/pyrus_ai"
    redis_url: str = "redis://redis:6379/0"

    pyrus_auth_url: str = "https://accounts.pyrus.com/api/v4/auth"
    pyrus_login: str = ""
    pyrus_security_key: str = ""

    openai_api_key: str = ""
    # Optional HTTP proxy used only for OpenAI traffic.  Pyrus traffic remains
    # direct; this is useful on networks where api.openai.com is reachable
    # only through a local Xray/VLESS proxy.
    openai_proxy_url: str = ""
    openai_bulk_model: str = ""
    openai_escalation_model: str = ""
    openai_embedding_model: str = ""
    openai_store: bool = False
    openai_request_timeout_seconds: int = Field(default=60, ge=1)
    openai_daily_budget_usd: float = Field(default=0.0, ge=0)
    openai_max_task_cost_usd: float = Field(default=0.0, ge=0)
    analysis_confidence_threshold: float = Field(default=0.70, ge=0, le=1)
    run_live_openai_tests: bool = False

    # Ориентировочная стоимость за 1M токенов (USD). 0 = "не задано / не оценивать".
    # Источник: агрегаторы (не первоисточник openai.com напрямую — см.
    # проверяйте совместимость с вашей версией Pyrus API перед включением.
    # Используется только как estimate для маршрутизации бюджета, не для биллинга.
    openai_bulk_input_price_per_1m_usd: float = Field(default=0.20, ge=0)
    openai_bulk_output_price_per_1m_usd: float = Field(default=1.20, ge=0)
    openai_escalation_input_price_per_1m_usd: float = Field(default=2.0, ge=0)
    openai_escalation_output_price_per_1m_usd: float = Field(default=12.0, ge=0)

    read_only_mode: bool = True
    enable_writeback: bool = False
    enable_attachments: bool = False
    enable_batch: bool = False
    enable_embeddings: bool = False
    enable_gpt_action: bool = False
    enable_mcp: bool = False
    enable_webhook: bool = False

    # --- Web UI / API ---
    # Secure cookie flag не хардкодится: LAN HTTP (development) -> false,
    # публичный HTTPS (production) -> true.
    session_cookie_secure: bool = Field(default=False)
    session_ttl_hours: int = Field(default=12, ge=1, le=168)
    login_max_attempts: int = Field(default=5, ge=1)
    login_lockout_seconds: int = Field(default=900, ge=1)
    rate_limit_search_per_minute: int = Field(default=60, ge=1)
    rate_limit_integration_per_minute: int = Field(default=60, ge=1)
    rate_limit_export_per_minute: int = Field(default=10, ge=1)
    rate_limit_login_per_minute: int = Field(default=10, ge=1)
    export_max_rows: int = Field(default=5000, ge=1)
    # Формат ссылки на оригинальную задачу в Pyrus. Не подтверждён живыми
    # данными на Этапе D/E (fixtures не содержат прямой ссылки на задачу) —
    # пусто по умолчанию, UI обязан показывать "не настроено", а не
    # придумывать URL. Пример подтверждённого формата (если будет уточнён):
    # "https://pyrus.com/t#id{pyrus_task_id}"
    pyrus_task_url_template: str = ""

    @model_validator(mode="after")
    def _forbid_insecure_cookie_in_production(self) -> "Settings":
        if self.app_env == "production" and not self.session_cookie_secure:
            raise ValueError(
                "SESSION_COOKIE_SECURE=false запрещён в production окружении "
                "(Secure cookie обязателен на HTTPS)."
            )
        return self

    store_raw_pyrus_payload: bool = False
    raw_payload_encryption_key: str = ""
    raw_payload_encryption_key_version: int = 1
    # JSON {"<version>": "<base64 key>"} — старые версии ключа для расшифровки
    # данных после ротации (см. app/services/crypto.py).
    raw_payload_encryption_previous_keys: str = ""

    # --- Документный контур: отдельный ключ от raw_payload_encryption_key. ---
    document_encryption_key: str = ""
    document_encryption_key_version: int = 1
    document_encryption_previous_keys: str = ""

    # --- Owner-only OAuth: отдельный ключ от raw/document/MCP секретов. ---
    auth_token_encryption_key: str = ""
    auth_token_encryption_key_version: int = 1
    auth_token_encryption_previous_keys: str = ""
    # Раздел 3: назначение owner только по явно заданному email, не по домену.
    # Формат: comma-separated список email. Пусто по умолчанию — значит НИ
    # ОДИН вход не получит роль owner, пока владелец не задаст значение на VM.
    oidc_owner_emails: str = ""
    # Раздел 13: отдельный сервис mcp_v2, по умолчанию выключен и не
    # публикуется — даже если контейнер поднят (docker-compose profile),
    # сам процесс отказывается слушать порт без явного включения.
    enable_mcp_v2: bool = False
    mcp_v2_server_host: str = "0.0.0.0"
    mcp_v2_server_port: int = Field(default=8092, ge=1, le=65535)
    mcp_v2_internal_token: str = "replace_me"
    # Этап G6.7, раздел 3: "oauth" (только Auth0, прежнее поведение) |
    # "api_key" (только integration_api_keys, Auth0 НЕ проверяется вовсе —
    # обходит DCR/PKCE/harpoon OAuth discovery, заблокировавшие создание
    # нового ChatGPT-коннектора) | "hybrid" (сначала api_key по префиксу,
    # иначе Auth0). OAuth-код НЕ удалён — оставлен для возможного возврата.
    mcp_v2_auth_mode: str = "oauth"  # "oauth" | "api_key" | "hybrid"
    # Этап G6.7, раздел 4: pepper для HMAC-хэша integration_api_keys —
    # ОТДЕЛЬНЫЙ secret от session_secret/mcp_v2_internal_token (компрометация
    # одного не должна давать возможность подделать хэши другого).
    api_key_hash_pepper: str = "replace_me"

    # --- Этап G6.2: Auth0 как Authorization Server для MCP v2 (раздел 7
    # мастер-промпта). auth_provider="none" (по умолчанию) — Auth0
    # НЕ настроен, verify_oauth_access_token остаётся честным default-deny
    # (см. app/services/auth/auth0_validator.py). Значения НЕ хардкодятся —
    # владелец задаёт их на VM после создания Auth0 tenant/API.
    auth_provider: str = "none"  # "none" | "auth0"
    auth0_domain: str = ""
    auth0_issuer: str = ""
    auth0_audience: str = ""  # = canonical MCP v2 resource URI (раздел 6)
    auth0_jwks_url: str = ""
    auth0_required_scopes: str = ""  # comma-separated
    auth0_resource_uri: str = ""  # альтернативное имя той же сущности, что audience — раздел 6/7
    auth0_clock_skew_seconds: int = Field(default=60, ge=0, le=600)
    # Раздел 9: access token с кастомным API audience НЕ содержит
    # email/email_verified/hd по умолчанию (это claims ID-токена/userinfo,
    # не access token) — требуется Auth0 Post-Login Action,
    # api.accessToken.setCustomClaim(namespace + "/claims/...", ...), см.
    # docs/AUTH0_OWNER_SETUP_RU.md. Namespace должен быть URI, которым
    # владеет владелец — НЕ хардкодим, задаётся на VM.
    auth0_claim_namespace: str = ""
    # Раздел 9: доп. защита через hosted domain — НЕ единственная проверка,
    # точный email allowlist (oidc_owner_emails) остаётся обязательным.
    oidc_allowed_domains: str = ""  # comma-separated, пусто = проверка домена не применяется

    @model_validator(mode="after")
    def _require_auth0_config_when_mcp_v2_enabled_in_production(self) -> "Settings":
        """Раздел 6/7 мастер-промпта G6.2: AUTH0_AUDIENCE/AUTH0_RESOURCE_URI
        обязателен для production, если MCP v2 реально включается с
        auth_provider=auth0 — не даёт случайно поднять production MCP v2 с
        отсутствующим canonical resource identifier."""
        if self.app_env == "production" and self.enable_mcp_v2 and self.auth_provider == "auth0":
            resource = self.auth0_audience or self.auth0_resource_uri
            if not resource:
                raise ValueError(
                    "AUTH0_AUDIENCE или AUTH0_RESOURCE_URI обязателен в production, "
                    "когда ENABLE_MCP_V2=true и AUTH_PROVIDER=auth0."
                )
            if not (self.auth0_domain and self.auth0_issuer):
                raise ValueError(
                    "AUTH0_DOMAIN и AUTH0_ISSUER обязательны в production при AUTH_PROVIDER=auth0."
                )
        return self

    # Каталог на VM (отдельный от Git/Postgres JSONB/публичного static) —
    # владелец root/service-user, права 700 на каталог / 600 на файлы.
    document_storage_dir: str = "/var/lib/pyrus-ai-hub/documents"
    document_max_size_mb: int = Field(default=100, ge=1)
    # Продолжение Этапа G4, раздел 5: рассчитано от фактического свободного
    # места VM на момент аудита (240GB свободно из 292GB) — резерв
    # max(25% свободного, 50GB) = 60GB, квота документов заведомо меньше
    # оставшихся ~180GB, чтобы не конкурировать с ростом Postgres/логов.
    document_storage_quota_gb: int = Field(default=100, ge=1)
    document_quarantine_quota_gb: int = Field(default=10, ge=1)
    # Раздел 5: живая проверка df -h перед КАЖДОЙ волной (не полагается
    # только на квоту выше — квота может быть настроена неверно/устаревше).
    document_min_free_space_gb: int = Field(default=60, ge=1)
    document_download_concurrency: int = Field(default=2, ge=1)
    document_extraction_concurrency: int = Field(default=2, ge=1)
    document_ocr_concurrency: int = Field(default=1, ge=1)
    document_scan_concurrency: int = Field(default=2, ge=1)
    # GATE D: живой инцидент — зависший tesseract (OCR) держал весь backlog
    # 8+ минут, найдено и исправлено отдельным timeout в ocr_image(). Та же
    # категория риска существует для pdf/docx/xlsx/pptx-парсеров (чистый
    # Python, без встроенного timeout) — этот таймаут оборачивает ВСЮ
    # _extract_and_persist(), не только OCR-подстадию (см.
    # app/services/documents/pipeline.py::_stage_timeout).
    document_extraction_timeout_seconds: int = Field(default=300, ge=1)

    # GATE E.4C, раздел 9: временное хранилище выгрузок (XLSX/CSV), которые
    # владелец скачивает по одноразовой подписанной ссылке. Отдельный
    # каталог от documents: у него другой срок жизни (минуты, не годы) и
    # другой владелец данных — файл собран Hub, а не получен из Pyrus.
    artifact_storage_dir: str = "/var/lib/pyrus-ai-hub/artifacts"
    # TTL в пределах, заданных разделом 9 (10–30 минут). Значение по
    # умолчанию ближе к нижней границе: ссылка нужна на одно скачивание.
    artifact_ttl_minutes: int = Field(default=15, ge=10, le=30)
    artifact_max_size_mb: int = Field(default=50, ge=1)
    # GATE E.4C.3, раздел 12: ПУБЛИЧНЫЙ адрес, по которому владелец
    # открывает ссылку из внешней сети. Отдельная настройка, а НЕ
    # app_base_url may be internal and must never be copied into an external
    # secure_download_url.
    public_artifact_base_url: str = ""
    ocr_enabled: bool = False
    malware_scan_required: bool = True
    clamd_host: str = "clamav"
    clamd_port: int = Field(default=3310, ge=1, le=65535)

    form_page_size: int = Field(default=1000, ge=1, le=20000)
    sync_overlap_seconds: int = Field(default=600, ge=0)
    sync_safety_lag_seconds: int = Field(default=60, ge=0)
    poll_interval_seconds: int = Field(default=300, ge=1)

    pyrus_request_timeout_seconds: int = Field(default=30, ge=1)
    pyrus_max_concurrency: int = Field(default=4, ge=1)
    openai_max_concurrency: int = Field(default=4, ge=1)

    log_level: str = "INFO"
    log_include_task_content: bool = False

    run_live_tests: bool = False

    @model_validator(mode="after")
    def _forbid_task_content_logging_in_production(self) -> "Settings":
        if self.app_env == "production" and self.log_include_task_content:
            raise ValueError(
                "LOG_INCLUDE_TASK_CONTENT=true запрещён в production окружении"
            )
        return self

    @property
    def is_pyrus_configured(self) -> bool:
        return bool(self.pyrus_login and self.pyrus_security_key)

    @property
    def is_openai_configured(self) -> bool:
        return bool(self.openai_api_key)

    def require_pyrus_credentials(self) -> None:
        if not self.is_pyrus_configured:
            raise PyrusConfigurationError(
                "PYRUS_LOGIN и PYRUS_SECURITY_KEY не заданы. "
                "Заполните их в .env перед использованием интеграции Pyrus."
            )

    def require_openai_credentials(self) -> None:
        if not self.is_openai_configured:
            raise OpenAIConfigurationError(
                "OPENAI_API_KEY не задан. "
                "Заполните его в .env перед использованием интеграции OpenAI."
            )

    def pyrus_task_url(self, pyrus_task_id: int) -> str | None:
        """None означает "не настроено" — UI не должен показывать нерабочую ссылку."""
        if not self.pyrus_task_url_template:
            return None
        return self.pyrus_task_url_template.format(pyrus_task_id=pyrus_task_id)


@lru_cache
def get_settings() -> Settings:
    return Settings()
