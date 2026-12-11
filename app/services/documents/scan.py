"""Этап G4, раздел 8: проверка на вредоносный код перед CLEAN.

ClamAV выбран как отдельный resource-limited контейнер (НЕ встроенный демон
в api/worker) — на VM всего 4 CPU / 5.8GB RAM (1.4GB реально свободно,
остальное занято Postgres/Redis/api/worker/beat/mcp), постоянный clamd с
базой сигнатур обычно требует 1-3GB+ резидентно. Раздел 8 прямо предусматривает
этот путь: "если ClamAV слишком тяжёл для постоянного демона — используй
отдельный scanner container, ограничь RAM/CPU" — см. mem_limit/cpus у
сервиса `clamav` в docker-compose.yml.

Если сканер недоступен (контейнер не поднят, сеть недоступна, timeout) —
статус SCAN_UNAVAILABLE, файл НИКОГДА не считается безопасным и не участвует
в extraction/search/Web UI download/ChatGPT (раздел 8 — явное требование, не
допускает "тихого" fallback на CLEAN).
"""

import io

import clamd

from app.core.config import Settings, get_settings
from app.db.enums import DocumentScanStatus

_CONNECT_TIMEOUT_SECONDS = 5


class ScanResult:
    def __init__(self, status: DocumentScanStatus, detail: str | None = None) -> None:
        self.status = status
        self.detail = detail


def _client(settings: Settings) -> clamd.ClamdNetworkSocket:
    return clamd.ClamdNetworkSocket(
        host=settings.clamd_host, port=settings.clamd_port, timeout=_CONNECT_TIMEOUT_SECONDS
    )


def clamav_available(settings: Settings | None = None) -> bool:
    settings = settings or get_settings()
    try:
        return _client(settings).ping() == "PONG"
    except (OSError, clamd.ConnectionError, TimeoutError):
        return False


def scan_bytes(data: bytes, settings: Settings | None = None) -> ScanResult:
    settings = settings or get_settings()
    try:
        client = _client(settings)
        response = client.instream(io.BytesIO(data))
    except (OSError, clamd.ConnectionError, TimeoutError) as exc:
        return ScanResult(DocumentScanStatus.SCAN_UNAVAILABLE, detail=str(exc))
    # clamd.instream() -> {"stream": ("OK", None)} или {"stream": ("FOUND", "<signature>")}
    outcome = response.get("stream") if isinstance(response, dict) else None
    if not outcome:
        return ScanResult(DocumentScanStatus.SCAN_UNAVAILABLE, detail="Пустой ответ ClamAV")
    verdict, signature = outcome
    if verdict == "OK":
        return ScanResult(DocumentScanStatus.CLEAN)
    if verdict == "FOUND":
        return ScanResult(DocumentScanStatus.INFECTED, detail=signature)
    return ScanResult(DocumentScanStatus.SCAN_UNAVAILABLE, detail=f"Неожиданный ответ ClamAV: {verdict}")
