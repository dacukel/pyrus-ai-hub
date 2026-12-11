"""Повторное открытие GATE B: вновь обнаруженные формы должны быть
пригодны к работе сразу.

Смена Pyrus API identity подняла видимость со 106 форм до 141. Прежняя
логика обнаружения создавала источник со всеми четырьмя флагами в False,
из-за чего 38 новых форм не синхронизировались бы и не были бы видны
владельцу — при формально «созданных» источниках.
"""

import datetime
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.enums import SourceType
from app.db.models.source import PyrusSource
from app.services.discovery import _upsert_source


def _upsert(db: Session, pyrus_id: str, name: str) -> bool:
    return _upsert_source(
        db,
        source_type=SourceType.FORM,
        pyrus_source_id=pyrus_id,
        name=name,
        payload={"id": int(pyrus_id), "fields": []},
        now=datetime.datetime.now(tz=datetime.UTC),
    )


def test_new_source_is_raw_synced_and_owner_visible(db_session: Session) -> None:
    pyrus_id = str(uuid.uuid4().int % 900_000 + 500_000)
    assert _upsert(db_session, pyrus_id, "Новая форма") is True
    db_session.flush()

    src = db_session.execute(
        select(PyrusSource).where(PyrusSource.pyrus_source_id == pyrus_id)
    ).scalar_one()
    assert src.raw_sync_enabled is True
    assert src.owner_access_enabled is True
    assert src.ai_analysis_enabled is True


def test_new_source_is_not_added_to_default_metrics(db_session: Session) -> None:
    """Попадание в KPI решается по фактической активности, а не фактом
    обнаружения — иначе тестовые и архивные формы сразу исказят метрики."""
    pyrus_id = str(uuid.uuid4().int % 900_000 + 500_000)
    _upsert(db_session, pyrus_id, "Тест Заявка")
    db_session.flush()

    src = db_session.execute(
        select(PyrusSource).where(PyrusSource.pyrus_source_id == pyrus_id)
    ).scalar_one()
    assert src.default_metrics_included is False


def test_rediscovery_does_not_overwrite_owner_decisions(db_session: Session) -> None:
    """Повторный discovery не должен затирать осознанные решения владельца
    по уже существующему источнику."""
    pyrus_id = str(uuid.uuid4().int % 900_000 + 500_000)
    _upsert(db_session, pyrus_id, "Форма")
    db_session.flush()
    src = db_session.execute(
        select(PyrusSource).where(PyrusSource.pyrus_source_id == pyrus_id)
    ).scalar_one()
    src.default_metrics_included = True
    src.owner_access_enabled = False
    db_session.flush()

    assert _upsert(db_session, pyrus_id, "Форма переименована") is False
    db_session.flush()
    db_session.refresh(src)
    assert src.default_metrics_included is True
    assert src.owner_access_enabled is False
