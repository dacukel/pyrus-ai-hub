"""Этап G4, раздел 8: живая проверка карантина через реальный ClamAV
(отдельный контейнер, см. docker-compose.yml). Используется стандартная
тестовая строка EICAR (не настоящий вредоносный код, распознаётся ВСЕМИ
антивирусами как эталонный тест — https://www.eicar.org/) — подтверждает,
что INFECTED реально детектируется, а не просто что код импортируется.

Пропускается, если контейнер clamav недоступен в текущем окружении (не
завязано на RUN_LIVE_TESTS — это внутренний сервис проекта, не платный
внешний API)."""

import pytest

from app.core.config import get_settings
from app.db.enums import DocumentScanStatus
from app.services.documents import scan

settings = get_settings()

pytestmark = pytest.mark.skipif(
    not scan.clamav_available(settings), reason="Контейнер clamav недоступен в этом окружении"
)

_EICAR = (
    rb"X5O!P%@AP[4\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
)


def test_scan_detects_eicar_as_infected() -> None:
    result = scan.scan_bytes(_EICAR, settings)
    assert result.status == DocumentScanStatus.INFECTED
    assert result.detail is not None


def test_scan_clean_bytes_reports_clean() -> None:
    result = scan.scan_bytes(b"just a plain harmless text file\n", settings)
    assert result.status == DocumentScanStatus.CLEAN
