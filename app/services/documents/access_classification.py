"""GATE D, раздел 4: автоматическая модель access_policy — Document.access_policy
был NULL у всех документов (раздел 25 Этапа G4H: намеренный safe-by-default
дизайн, ждал "осознанного решения владельца через будущий Web UI" — тот Web
UI так и не был построен, поле оставалось NULL бессрочно, эффект — 0
документов видно ни в одном MCP-инструменте, включая owner_full).

Классификация полностью детерминирована (имя файла + MIME), без LLM — та
же дисциплина, что app/services/analysis/field_allowlist_generator.py:
- business: обычный бизнес-документ, видим owner_full (и другим ролям —
  через штатный role/source scope, эта классификация его не отменяет).
- secret_excluded: имя/MIME указывает на credential/key/secret/executable —
  НЕ видим НИКОМУ, включая owner_full (раздел 4: "не открывать API keys/
  пароли/OAuth tokens/private keys/malware").

Malware — ОТДЕЛЬНЫЙ гейт (download_status/scan_status из ClamAV), не
секретность имени; секретность имени тоже проверяется отдельно, оба гейта
нужны одновременно (см. app/integrations/mcp_v2/tools.py::_document_allowed)."""

import re

ACCESS_POLICY_BUSINESS = "business"
ACCESS_POLICY_SECRET_EXCLUDED = "secret_excluded"

# Живой найденный баг: plain substring matching на "секрет"/"secret" ловил
# "Секретарь"/"Secretary" (реальная должность, домен "Секретариат" уже
# существует в этой системе) как ложное срабатывание. Negative lookahead
# исключает именно эти легитимные словоформы, не ослабляя обнаружение
# настоящих secret/пароль-файлов.
_SECRET_FILENAME_RE = re.compile(
    r"password|парол|credential|секрет(?!ар)|secret(?!ary)"
    r"|id_rsa|id_dsa|id_ecdsa|id_ed25519"
    r"|\.pem\b|\.key\b|\.pfx\b|\.p12\b|\.env\b"
    r"|api[_-]?key|access[_-]?token"
    r"|private[_-]?key"
)

_EXECUTABLE_EXTENSIONS = (
    ".exe", ".dll", ".bat", ".cmd", ".sh", ".ps1", ".vbs", ".vbe",
    ".scr", ".msi", ".jar", ".com", ".pif", ".application", ".gadget",
)


def classify_document_access_policy(filename: str | None, mime_type: str | None) -> str:
    lowered_name = (filename or "").lower()
    if _SECRET_FILENAME_RE.search(lowered_name):
        return ACCESS_POLICY_SECRET_EXCLUDED
    if any(lowered_name.endswith(ext) for ext in _EXECUTABLE_EXTENSIONS):
        return ACCESS_POLICY_SECRET_EXCLUDED
    lowered_mime = (mime_type or "").lower()
    if lowered_mime in ("application/x-msdownload", "application/x-executable", "application/x-sh"):
        return ACCESS_POLICY_SECRET_EXCLUDED
    return ACCESS_POLICY_BUSINESS
