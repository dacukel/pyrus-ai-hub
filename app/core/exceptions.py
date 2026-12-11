class AppError(Exception):
    """Базовый класс ошибок приложения Pyrus AI Hub."""


class ConfigurationError(AppError):
    """Некорректная или неполная конфигурация."""


class PyrusConfigurationError(ConfigurationError):
    """Не заданы учётные данные, необходимые для обращения к Pyrus API."""


class OpenAIConfigurationError(ConfigurationError):
    """Не заданы учётные данные, необходимые для обращения к OpenAI API."""


class PyrusAuthenticationError(AppError):
    """Ошибка авторизации в Pyrus API (401)."""


class PyrusAccessDeniedError(AppError):
    """Доступ запрещён Pyrus API (403)."""


class PyrusRateLimitError(AppError):
    """Превышен лимит запросов Pyrus API (429)."""


class PyrusNotFoundError(AppError):
    """Запрошенный объект Pyrus не найден (404)."""


class PyrusValidationError(AppError):
    """Некорректные параметры запроса к Pyrus API (400/422)."""


class PyrusTemporaryError(AppError):
    """Временная ошибка Pyrus API (5xx, timeout, разрыв соединения)."""


class UnsupportedPyrusBackupFormatError(AppError):
    """Формат файла Pyrus Sync Backup не распознан или не поддерживается."""
