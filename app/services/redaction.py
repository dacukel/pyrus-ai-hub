"""Локальное (без LLM) обнаружение и маскирование PII/секретов перед отправкой в OpenAI.

Правило проекта: OpenAI никогда не получает `normalized_payload` напрямую —
только результат allowlist + redaction. syntheticизация консистентна внутри
одной задачи (создавайте новый `RedactionService()` на каждую задачу).
"""

import re
from collections import defaultdict
from collections.abc import Callable
from re import Pattern
from typing import Any

# Порядок важен: более специфичные/длинные паттерны — раньше более общих,
# чтобы избежать частичных пересечений (например, JWT внутри Bearer-токена).
_PATTERNS: list[tuple[str, Pattern[str]]] = [
    (
        "private_key",
        re.compile(
            r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |)PRIVATE KEY-----"
            r"[\s\S]+?-----END (?:RSA |EC |OPENSSH |DSA |)PRIVATE KEY-----"
        ),
    ),
    (
        "authorization_header",
        re.compile(r"(?i)\bAuthorization\s*:\s*\S.*"),
    ),
    (
        "bearer_token",
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-_.=]{8,}"),
    ),
    (
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b"),
    ),
    (
        "cookie",
        re.compile(r"(?i)\b(?:cookie|set-cookie)\s*:\s*\S.*"),
    ),
    (
        "url_secret",
        re.compile(
            r"(?i)https?://\S*[?&](?:token|key|api[_-]?key|secret|access_token|auth)=[^\s&]+"
        ),
    ),
    (
        "api_key",
        re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"),
    ),
    (
        "api_key",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    ),
    (
        "api_key",
        re.compile(
            r"(?i)\b(?:api[_-]?key|secret[_-]?key)\b\s*[:=]\s*['\"]?[A-Za-z0-9\-_.]{16,}['\"]?"
        ),
    ),
    (
        "password",
        re.compile(r"(?i)\b(?:password|пароль|pwd)\b\s*[:=]\s*\S+"),
    ),
    # GATE E.4D.1C.3A, раздел 7: живые формулировки, которых прежний
    # паттерн не ловил. В переписке разделителем чаще служит тире или
    # слово «это», а не двоеточие: «Временный пароль — Qw3rty» уходило
    # владельцу открытым текстом.
    (
        "password",
        re.compile(
            r"(?i)\b(?:временн\w*|одноразов\w*|первичн\w*|temporary|temp|initial)\s+"
            r"(?:парол\w*|password)\b\s*(?:[:=]|—|–|-|это)?\s*\S{4,}"
        ),
    ),
    (
        "password",
        re.compile(r"(?i)\b(?:парол\w*|password)\b\s*(?:—|–|это)\s*\S{4,}"),
    ),
    # Строка подключения: пароль стоит между логином и хостом.
    (
        "connection_string",
        re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s:/@]+:[^\s@]{4,}@[^\s]+"),
    ),
    (
        "client_secret",
        re.compile(
            r"(?i)\b(?:client[_\s-]?secret|секрет\s+клиента)\b\s*[:=—–-]?\s*\S{6,}"
        ),
    ),
    (
        "security_key",
        re.compile(
            r"(?i)\b(?:security[_\s-]?key|секретн\w*\s+ключ|ключ\s+безопасност\w*)\b"
            r"\s*[:=—–-]?\s*\S{6,}"
        ),
    ),
    (
        "access_token",
        re.compile(
            r"(?i)\b(?:access[_\s-]?token|refresh[_\s-]?token|session[_\s-]?token|"
            r"токен\s+(?:доступа|обновлени\w*))\b\s*[:=—–-]?\s*\S{6,}"
        ),
    ),
    (
        "email",
        re.compile(r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}\b"),
    ),
    (
        "snils",
        re.compile(r"\b\d{3}-\d{3}-\d{3}[ \-]?\d{2}\b"),
    ),
    (
        "card",
        re.compile(r"\b\d{4}[ \-]?\d{4}[ \-]?\d{4}[ \-]?\d{1,4}\b"),
    ),
    (
        "bank_account",
        re.compile(r"\b\d{20}\b"),
    ),
    (
        "passport_ru",
        re.compile(r"\b\d{2}\s?\d{2}\s?\d{6}\b"),
    ),
    (
        "phone",
        re.compile(r"(?:\+7|8)[\s\-]?\(?\d{3}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}\b"),
    ),
    (
        "phone",
        re.compile(r"\+\d{1,3}[\s\-]?\(?\d{2,4}\)?(?:[\s\-]?\d{2,4}){2,4}\b"),
    ),
]


class RedactionService:
    """Одна задача = один экземпляр. Консистентная syntheticизация внутри задачи."""

    def __init__(self) -> None:
        self._aliases: dict[str, str] = {}
        self._counts: dict[str, int] = defaultdict(int)
        self._category_counters: dict[str, int] = defaultdict(int)

    def redact(self, text: str | None) -> str | None:
        if not text:
            return text
        result = text
        for category, pattern in _PATTERNS:
            result = pattern.sub(self._replacer(category), result)
        return result

    def _replacer(self, category: str) -> Callable[[re.Match[str]], str]:
        def _replace(match: re.Match[str]) -> str:
            return self._alias_for(category, match.group(0))

        return _replace

    def _alias_for(self, category: str, raw_value: str) -> str:
        key = f"{category}:{raw_value}"
        if key not in self._aliases:
            self._category_counters[category] += 1
            self._aliases[key] = f"[{category.upper()}_{self._category_counters[category]}]"
            self._counts[category] += 1
        return self._aliases[key]

    def report(self) -> dict[str, int]:
        return dict(self._counts)


# Ключи, чьи строковые значения — наши СОБСТВЕННЫЕ структурные идентификаторы
# (выставляются кодом payload_builder, не Pyrus-пользователем), а не контент.
# Pyrus comment_id — 10-значное число и по чистой случайности совпадает с
# паттерном passport_ru; сканировать его как потенциальный "паспорт" — ложное
# срабатывание, найденное живым тестом Этапа D (см. docs/DATA_SAFETY.md).
_STRUCTURAL_ID_KEYS = frozenset({"task_id", "comment_id"})


# GATE D.3, раздел 12: owner_full ОБЯЗАН видеть бизнес-данные, включая
# персональные и кадровые (паспорт, СНИЛС, ИНН, телефоны, реквизиты) —
# скрывать их от владельца компании неправильно. Но он НИКОГДА не должен
# получать учётные данные: пароли, токены, ключи, cookie, .env. Эти две
# категории смешаны в _PATTERNS выше (он служит другой цели — подготовке
# payload для OpenAI, где режется всё подряд). Здесь выделяем ТОЛЬКО
# credential-подмножество; PII сознательно НЕ включён.
_CREDENTIAL_CATEGORIES = frozenset(
    {
        "private_key",
        "authorization_header",
        "bearer_token",
        "jwt",
        "cookie",
        "url_secret",
        "api_key",
        "password",
        "connection_string",
        "client_secret",
        "security_key",
        "access_token",
    }
)
_CREDENTIAL_PATTERNS: list[tuple[str, Pattern[str]]] = [
    (category, pattern) for category, pattern in _PATTERNS if category in _CREDENTIAL_CATEGORIES
]


def redact_credentials(text: str | None) -> tuple[str | None, list[str]]:
    """Маскирует ТОЛЬКО учётные данные, оставляя бизнес- и персональные
    данные нетронутыми (раздел 12). Возвращает (текст, найденные_категории);
    пустой список категорий означает, что текст не изменялся.

    Живой пример из мастер-промпта: задача 7000000001 содержит комментарий с
    учётными данными — пароль должен быть замаскирован и помечен, а
    остальная кадровая информация в той же задаче остаётся доступной."""
    if not text:
        return text, []
    found: list[str] = []
    redacted = text
    for category, pattern in _CREDENTIAL_PATTERNS:
        if pattern.search(redacted):
            if category not in found:
                found.append(category)
            redacted = pattern.sub(f"[СКРЫТО: {category}]", redacted)
    return redacted, found


def scan_for_leaks(payload: Any) -> dict[str, int]:
    """Рекурсивно сканирует ФИНАЛЬНЫЙ payload (после redaction) на предмет утечек.

    Используется как defense-in-depth перед отправкой в OpenAI — если что-то
    найдено, запрос должен быть заблокирован (status=blocked_by_redaction),
    а не отправлен "на всякий случай". Собственные структурные ID
    (см. _STRUCTURAL_ID_KEYS) не сканируются — это не пользовательский контент.
    """
    findings: dict[str, int] = defaultdict(int)

    def _scan_text(text: str) -> None:
        for category, pattern in _PATTERNS:
            matches = pattern.findall(text)
            if matches:
                findings[category] += len(matches)

    def _walk(value: Any, parent_key: str | None) -> None:
        if isinstance(value, str):
            if parent_key in _STRUCTURAL_ID_KEYS:
                return
            _scan_text(value)
        elif isinstance(value, dict):
            for key, v in value.items():
                _walk(v, key)
        elif isinstance(value, list):
            for item in value:
                _walk(item, parent_key)

    _walk(payload, None)
    return dict(findings)
