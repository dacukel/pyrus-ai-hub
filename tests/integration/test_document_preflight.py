"""Продолжение Этапа G4, раздел 4: pre-flight — блокирует волну при
недостатке диска/ключа/ClamAV, отчёт не содержит имён файлов."""

import base64
import os
from pathlib import Path

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.services.documents.preflight import run_preflight_check


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    base: dict[str, object] = {
        "_env_file": None,
        "pyrus_auth_url": "https://accounts.pyrus.test/api/v4/auth",
        "pyrus_login": "bot@example.com",
        "pyrus_security_key": "secret",
        "document_encryption_key": base64.b64encode(os.urandom(32)).decode(),
        "document_storage_dir": str(tmp_path / "documents"),
        "document_storage_quota_gb": 100,
        "document_quarantine_quota_gb": 10,
        "document_min_free_space_gb": 1,
        "clamd_host": "clamav",
        "malware_scan_required": True,
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def test_preflight_blocks_without_encryption_key(db_session: Session, tmp_path: Path) -> None:
    settings = _settings(tmp_path, document_encryption_key="")
    report = run_preflight_check(db_session, settings)
    assert report.ok is False
    assert any("encryption_key" in b for b in report.blockers)


def test_preflight_blocks_on_unrealistic_min_free_space(db_session: Session, tmp_path: Path) -> None:
    settings = _settings(tmp_path, document_min_free_space_gb=10_000_000)
    report = run_preflight_check(db_session, settings)
    assert report.ok is False
    assert any("свободного места" in b for b in report.blockers)


def test_preflight_ok_with_realistic_settings(db_session: Session, tmp_path: Path) -> None:
    settings = _settings(tmp_path, document_min_free_space_gb=1)
    report = run_preflight_check(db_session, settings)
    # clamav может быть недоступен в изолированном тестовом окружении —
    # проверяем ТОЛЬКО то, что диск/ключ не блокируют (сами по себе).
    assert not any("свободного места" in b or "encryption_key" in b for b in report.blockers)


def test_preflight_report_has_no_filenames_field(db_session: Session, tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    report = run_preflight_check(db_session, settings)
    assert not hasattr(report, "filenames")
    assert not hasattr(report, "documents")
