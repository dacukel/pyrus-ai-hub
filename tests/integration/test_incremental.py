import datetime
import uuid

import pytest
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.enums import Completeness, SourceType, SyncStatus, SyncType
from app.db.models.source import PyrusSource
from app.db.models.sync import SyncRun, SyncWatermark
from app.services.sync.incremental import (
    compute_incremental_window,
    update_watermark_if_complete,
)


@pytest.fixture
def source(db_session: Session) -> PyrusSource:
    form_id = uuid.uuid4().int % 1_000_000
    s = PyrusSource(
        source_type=SourceType.FORM, pyrus_source_id=str(form_id), name="Watermark test", enabled=True
    )
    db_session.add(s)
    db_session.commit()
    db_session.refresh(s)
    return s


def _settings() -> Settings:
    return Settings(_env_file=None, sync_overlap_seconds=600, sync_safety_lag_seconds=60)


def test_window_without_watermark_has_no_start_bound(db_session: Session, source: PyrusSource) -> None:
    window_start, window_end = compute_incremental_window(source.id, db_session, _settings())
    assert window_start is None
    assert window_end < datetime.datetime.now(tz=datetime.UTC)


def test_window_with_watermark_applies_overlap(db_session: Session, source: PyrusSource) -> None:
    cutoff = datetime.datetime.now(tz=datetime.UTC) - datetime.timedelta(hours=1)
    db_session.add(
        SyncWatermark(
            source_id=source.id, last_successful_cutoff=cutoff, updated_at=cutoff
        )
    )
    db_session.commit()

    window_start, window_end = compute_incremental_window(source.id, db_session, _settings())
    assert window_start == cutoff - datetime.timedelta(seconds=600)
    assert window_end <= datetime.datetime.now(tz=datetime.UTC) - datetime.timedelta(seconds=60)


def _make_run(source_id: int, *, status: SyncStatus, completeness: Completeness) -> SyncRun:
    now = datetime.datetime.now(tz=datetime.UTC)
    return SyncRun(
        source_id=source_id,
        sync_type=SyncType.INCREMENTAL,
        window_start=now - datetime.timedelta(hours=1),
        window_end=now,
        status=status,
        completeness=completeness,
        started_at=now,
        finished_at=now,
    )


def test_watermark_updated_only_when_success_and_complete(
    db_session: Session, source: PyrusSource
) -> None:
    run = _make_run(source.id, status=SyncStatus.SUCCESS, completeness=Completeness.COMPLETE)
    db_session.add(run)
    db_session.commit()
    db_session.refresh(run)

    updated = update_watermark_if_complete(db_session, run)
    assert updated is True

    watermark = db_session.get(SyncWatermark, source.id)
    assert watermark is not None
    assert watermark.last_successful_cutoff == run.window_end


def test_watermark_not_updated_when_partial(db_session: Session, source: PyrusSource) -> None:
    run = _make_run(source.id, status=SyncStatus.SUCCESS, completeness=Completeness.PARTIAL)
    db_session.add(run)
    db_session.commit()
    db_session.refresh(run)

    updated = update_watermark_if_complete(db_session, run)
    assert updated is False
    assert db_session.get(SyncWatermark, source.id) is None


def test_watermark_not_updated_when_status_failed(db_session: Session, source: PyrusSource) -> None:
    run = _make_run(source.id, status=SyncStatus.FAILED, completeness=Completeness.UNKNOWN)
    db_session.add(run)
    db_session.commit()
    db_session.refresh(run)

    updated = update_watermark_if_complete(db_session, run)
    assert updated is False
