"""GATE E.4C.2: сохранность содержимого артефакта и контракт скачивания.

Живой дефект, от которого написаны тесты: export_dataset выполняется в
контейнере mcp_v2, у которого НЕ БЫЛО общего тома, а отдаёт файл
контейнер api. Метаданные лежат в общей БД — поэтому токен резолвился, а
содержимого не было, и владелец по рабочей ссылке получал
{"error":"ARTIFACT_CONTENT_MISSING"}.
"""

from __future__ import annotations

import hashlib

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.artifacts import delivery


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery, "_storage_dir", lambda: tmp_path)
    return tmp_path


def _make(db: Session, content: bytes = b"PK\x03\x04artifact", **kw):
    return delivery.create_artifact(
        db, content=content, file_name="financial.xlsx",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        owner_identity="9e2cd2903190", owner_key_id=66, purpose="financial_export",
        **kw,
    )


# --- раздел 4: атомарная запись и проверка ---------------------------------


def test_content_is_readable_immediately_after_issue(db_session: Session, storage) -> None:
    """Ссылка не выдаётся, пока файл не записан и не прочитан обратно."""
    issued = _make(db_session)
    db_session.flush()
    row, content = delivery.resolve_for_download(db_session, issued.token)
    assert content == b"PK\x03\x04artifact"
    assert row.status == delivery.STATUS_READY
    assert row.sha256 == hashlib.sha256(b"PK\x03\x04artifact").hexdigest()
    assert row.ready_at is not None


def test_no_temp_files_left_behind(db_session: Session, storage) -> None:
    """Временный файл переименован, а не оставлен рядом."""
    _make(db_session)
    db_session.flush()
    leftovers = [p.name for p in storage.iterdir() if p.name.startswith(".")]
    assert leftovers == [], f"остались временные файлы: {leftovers}"


def test_persistence_failure_raises_and_issues_no_link(
    db_session: Session, storage, monkeypatch
) -> None:
    """Если запись не удалась — ссылки быть не должно (раздел 4)."""

    def _boom(*args, **kwargs):
        raise OSError("диск недоступен")

    monkeypatch.setattr(delivery.os, "replace", _boom)
    with pytest.raises(delivery.ArtifactPersistenceError):
        _make(db_session)


# --- раздел 6: содержимое проверяется до расходования ссылки ---------------


def test_missing_content_does_not_consume_download(db_session: Session, storage) -> None:
    """Главный регресс: пропавшее содержимое не сжигает одноразовую ссылку."""
    issued = _make(db_session)
    db_session.flush()
    (storage / f"{issued.artifact_id}.bin").unlink()

    with pytest.raises(delivery.ArtifactAccessError) as exc:
        delivery.resolve_for_download(db_session, issued.token)
    assert exc.value.code == "ARTIFACT_CONTENT_MISSING"

    row = db_session.execute(
        text(
            "SELECT download_count, status, reason_code FROM artifact_downloads "
            "WHERE artifact_id = :a"
        ),
        {"a": issued.artifact_id},
    ).mappings().one()
    assert row["download_count"] == 0, "неудачная попытка израсходовала ссылку"
    assert row["status"] == delivery.STATUS_MISSING
    assert row["reason_code"] == "ARTIFACT_CONTENT_MISSING"


def test_corrupt_content_is_detected(db_session: Session, storage) -> None:
    """Подменённое содержимое отличается от пропавшего — и по коду тоже."""
    issued = _make(db_session)
    db_session.flush()
    (storage / f"{issued.artifact_id}.bin").write_bytes(b"podmena")

    with pytest.raises(delivery.ArtifactAccessError) as exc:
        delivery.resolve_for_download(db_session, issued.token)
    assert exc.value.code == "ARTIFACT_CONTENT_CORRUPT"


def test_download_does_not_delete_content(db_session: Session, storage) -> None:
    """Раздел 7: файл переживает скачивание — его удаляет только уборщик.

    Раньше содержимое стиралось сразу после первого запроса, а первым
    запросом мог оказаться предпросмотр ссылки, а не клик владельца.
    """
    issued = _make(db_session)
    db_session.flush()
    row, _ = delivery.resolve_for_download(db_session, issued.token)
    delivery.mark_downloaded(db_session, row)
    db_session.flush()

    assert (storage / f"{issued.artifact_id}.bin").exists(), "файл удалён при скачивании"
    assert row.status == delivery.STATUS_DOWNLOADED
    assert row.download_count == 1


def test_second_download_denied_but_file_kept(db_session: Session, storage) -> None:
    issued = _make(db_session)
    db_session.flush()
    row, _ = delivery.resolve_for_download(db_session, issued.token)
    delivery.mark_downloaded(db_session, row)
    db_session.flush()

    with pytest.raises(delivery.ArtifactAccessError) as exc:
        delivery.resolve_for_download(db_session, issued.token)
    assert exc.value.code == "ARTIFACT_ALREADY_DOWNLOADED"
    assert (storage / f"{issued.artifact_id}.bin").exists()


# --- раздел 14: уборка и сверка --------------------------------------------


def test_cleanup_keeps_ready_before_expiry(db_session: Session, storage) -> None:
    issued = _make(db_session)
    db_session.flush()
    delivery.purge_expired(db_session)
    assert (storage / f"{issued.artifact_id}.bin").exists(), "уборщик снёс живой артефакт"


def test_cleanup_removes_expired_and_is_idempotent(db_session: Session, storage) -> None:
    issued = _make(db_session)
    db_session.flush()
    db_session.execute(
        text(
            "UPDATE artifact_downloads SET expires_at = now() - interval '1 hour' "
            "WHERE artifact_id = :a"
        ),
        {"a": issued.artifact_id},
    )
    db_session.expire_all()
    first = delivery.purge_expired(db_session)
    db_session.flush()
    assert first["content_removed"] >= 1
    assert not (storage / f"{issued.artifact_id}.bin").exists()

    second = delivery.purge_expired(db_session)
    assert second["content_removed"] == 0, "повторный прогон не идемпотентен"


def test_reconcile_finds_metadata_without_content(db_session: Session, storage) -> None:
    """Сверка обязана назвать ровно ту асимметрию, что была в инциденте."""
    issued = _make(db_session)
    db_session.flush()
    (storage / f"{issued.artifact_id}.bin").unlink()

    result = delivery.reconcile_storage(db_session)
    assert issued.artifact_id in result["metadata_without_content"]


def test_reconcile_finds_orphan_files(db_session: Session, storage) -> None:
    (storage / "orphan_file.bin").write_bytes(b"x")
    result = delivery.reconcile_storage(db_session)
    assert "orphan_file.bin" in result["orphan_files"]


# --- раздел 5: статус как предусловие --------------------------------------


def test_link_denied_for_non_ready_status(db_session: Session, storage) -> None:
    issued = _make(db_session)
    db_session.flush()
    db_session.execute(
        text("UPDATE artifact_downloads SET status = 'CREATING' WHERE artifact_id = :a"),
        {"a": issued.artifact_id},
    )
    db_session.expire_all()
    with pytest.raises(delivery.ArtifactAccessError) as exc:
        delivery.resolve_for_download(db_session, issued.token)
    assert "NOT_READY" in exc.value.code


def test_artifact_carries_query_fingerprints(db_session: Session, storage) -> None:
    """Артефакт сопоставим с реестром без разбора details_json."""
    issued = _make(
        db_session,
        details={
            "query_hash": "befb32eb437631b5",
            "task_ids_hash": "3b5cf818dd8dac0c",
            "row_count": 18,
        },
    )
    db_session.flush()
    row = db_session.execute(
        text(
            "SELECT query_hash, task_ids_hash FROM artifact_downloads "
            "WHERE artifact_id = :a"
        ),
        {"a": issued.artifact_id},
    ).mappings().one()
    assert row["query_hash"] == "befb32eb437631b5"
    assert row["task_ids_hash"] == "3b5cf818dd8dac0c"


# --- раздел 3: общий том между контейнерами --------------------------------


def test_every_writer_and_reader_shares_artifact_volume() -> None:
    """Все контейнеры, которые пишут или читают артефакты, — на одном томе.

    Корень инцидента: export_dataset исполняется в mcp_v2, а отдаёт файл
    api. У mcp_v2 тома не было вовсе, поэтому XLSX оставался в эфемерном
    слое контейнера. Проверяется сам compose-файл: это единственное место,
    где ошибку видно до деплоя.
    """
    import pathlib
    import re

    compose = pathlib.Path(__file__).resolve().parents[2] / "docker-compose.yml"
    if not compose.exists():
        # Внутри образа compose-файла нет (он не копируется в Dockerfile), и
        # это правильно. Тот же инвариант проверяется на ХОСТЕ смоук-тестом
        # «том артефактов общий у писателя и читателя» — там он к тому же
        # сверяет фактические mounts запущенных контейнеров, а не текст.
        pytest.skip("docker-compose.yml недоступен внутри контейнера — см. smoke_test.sh")
    text_content = compose.read_text(encoding="utf-8")

    required = {"api", "mcp_v2", "worker", "worker_finance", "beat"}
    missing = []
    for service in sorted(required):
        match = re.search(
            rf"^  {service}:\n(.*?)(?=^  \w+:|\Z)", text_content, flags=re.M | re.S
        )
        assert match, f"сервис {service} не найден в docker-compose.yml"
        if "artifact_storage:/var/lib/pyrus-ai-hub/artifacts" not in match.group(1):
            missing.append(service)

    assert not missing, f"нет общего тома артефактов у: {missing}"


# --- найдено попутно: preflight блокировал конвейер накопительным счётчиком --


def test_preflight_counts_only_recent_stalled_runs(db_session: Session) -> None:
    """Старые зависшие прогоны не должны блокировать конвейер навсегда.

    Живой инцидент: условие считало ВСЕ строки STALLED за историю. Они не
    удаляются, поэтому счётчик только рос — и после четвёртой записи
    (25, 26, 27 августа плюс одна свежая) документный бэклог оказался
    заблокирован постоянно: document_backlog_blocked_by_preflight.
    Зависший прогон трёхдневной давности ничего не сообщает о текущем
    состоянии sync.
    """
    import datetime as _dt

    from app.db.enums import SyncStatus
    from app.db.models.sync import SyncRun
    from app.services.documents.preflight import STALLED_LOOKBACK_HOURS, run_preflight_check

    source_id = db_session.execute(
        text("SELECT id FROM pyrus_sources ORDER BY id LIMIT 1")
    ).scalar_one()
    now = _dt.datetime.now(_dt.UTC)
    old = now - _dt.timedelta(hours=STALLED_LOOKBACK_HOURS + 48)
    for _ in range(6):
        db_session.add(
            SyncRun(source_id=source_id, status=SyncStatus.STALLED, sync_type="full",
                    started_at=old)
        )
    db_session.flush()

    result = run_preflight_check(db_session)
    stale_blockers = [b for b in result.blockers if "STALLED" in b]
    assert not stale_blockers, (
        f"старые зависшие прогоны заблокировали конвейер: {stale_blockers}"
    )
