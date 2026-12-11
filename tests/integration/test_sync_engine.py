"""Интеграционные тесты движка синхронизации: реальная БД, Pyrus API замокан respx.

Сценарий пагинации соответствует реально подтверждённому live-тестом Этапа B
поведению: id=gt<cursor> инклюзивен, есть только tasks (без has_more).

pyrus_task_id уникален ГЛОБАЛЬНО (как в реальном Pyrus, не per-form), поэтому
каждый тест использует свой случайный базовый диапазон id — иначе коммиты
execute_run() внутри одного теста "загрязняли" бы БД для соседних тестов.
"""

import base64
import datetime
import os
import uuid

import httpx
import pytest
import respx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.enums import Completeness, Sensitivity, SourceType, SyncStatus
from app.db.models.audit import AuditLog
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusComment, PyrusTask, PyrusTaskSource, PyrusTaskVersion
from app.services import crypto
from app.services.sync.forms import UnsafeStorageError, create_historical_run, execute_run
from app.services.sync.pagination import PaginationNoProgressError

AUTH_URL = "https://accounts.pyrus.test/api/v4/auth"
API_URL = "https://api.pyrus.test"


def _settings(**overrides: object) -> Settings:
    # raw_payload_encryption_* явно обнуляются по умолчанию: Settings() иначе
    # читает реальные переменные окружения контейнера (docker env_file: .env)
    # и "пустой" тестовый объект незаметно унаследует боевой ключ шифрования.
    base: dict[str, object] = {
        "_env_file": None,
        "pyrus_auth_url": AUTH_URL,
        "pyrus_login": "bot@example.com",
        "pyrus_security_key": "secret",
        "pyrus_max_concurrency": 2,
        "raw_payload_encryption_key": "",
        "raw_payload_encryption_key_version": 1,
        "raw_payload_encryption_previous_keys": "",
        "store_raw_pyrus_payload": False,
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def _mock_auth() -> None:
    respx.post(AUTH_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "api_url": API_URL})
    )


def _unique_id_base() -> int:
    """Случайный базовый диапазон pyrus_task_id — избегаем коллизий между тестами."""
    return uuid.uuid4().int % 900_000_000 + 1_000_000_000


def _register_page(ids: list[int], modified: str = "2026-01-01T00:00:00Z") -> dict:
    return {
        "tasks": [
            {
                "id": i,
                "create_date": "2026-01-01T00:00:00Z",
                "last_modified_date": modified,
                "current_step": 1,
                "fields": [],
            }
            for i in ids
        ]
    }


def _task_detail(
    task_id: int, modified: str = "2026-01-01T00:00:00Z", extra: dict | None = None
) -> dict:
    task = {
        "id": task_id,
        "create_date": "2026-01-01T00:00:00Z",
        "last_modified_date": modified,
        "current_step": 1,
        "is_closed": False,
        "fields": [{"id": 1, "type": "text", "name": "Проблема", "value": f"task {task_id}"}],
        "comments": [
            {
                "id": task_id * 1000 + 1,
                "text": "Комментарий",
                "create_date": modified,
                "author": {"id": 1, "first_name": "A", "last_name": "B"},
            }
        ],
    }
    if extra:
        task.update(extra)
    return {"task": task}


@pytest.fixture
def pilot_source(db_session: Session) -> PyrusSource:
    form_id = uuid.uuid4().int % 1_000_000
    source = PyrusSource(
        source_type=SourceType.FORM,
        pyrus_source_id=str(form_id),
        name="Тестовая пилотная форма",
        enabled=True,
    )
    db_session.add(source)
    db_session.commit()
    db_session.refresh(source)
    return source


@pytest.fixture
def confidential_source(db_session: Session) -> PyrusSource:
    form_id = uuid.uuid4().int % 1_000_000
    source = PyrusSource(
        source_type=SourceType.FORM,
        pyrus_source_id=str(form_id),
        name="Тестовая confidential форма",
        enabled=True,
        sensitivity=Sensitivity.CONFIDENTIAL,
    )
    db_session.add(source)
    db_session.commit()
    db_session.refresh(source)
    return source


@pytest.fixture
def highly_restricted_source(db_session: Session) -> PyrusSource:
    form_id = uuid.uuid4().int % 1_000_000
    source = PyrusSource(
        source_type=SourceType.FORM,
        pyrus_source_id=str(form_id),
        name="Тестовая highly_restricted форма",
        enabled=True,
        sensitivity=Sensitivity.HIGHLY_RESTRICTED,
    )
    db_session.add(source)
    db_session.commit()
    db_session.refresh(source)
    return source


def _b64_key() -> str:
    return base64.b64encode(os.urandom(32)).decode()


# БД для тестов — общая (не пересоздаётся между тестами), а pyrus_task_id
# глобально уникален (как в реальном Pyrus). Поэтому все счётчики ниже
# намеренно скоупятся через membership конкретного source_id этого теста,
# а не считают таблицу целиком — иначе тесты были бы хрупкими к порядку запуска.


def _task_count(db: Session, source_id: int) -> int:
    return db.execute(
        select(func.count())
        .select_from(PyrusTaskSource)
        .where(PyrusTaskSource.source_id == source_id)
    ).scalar_one()


def _version_count(db: Session, source_id: int) -> int:
    return db.execute(
        select(func.count())
        .select_from(PyrusTaskVersion)
        .join(PyrusTaskSource, PyrusTaskSource.task_id == PyrusTaskVersion.task_id)
        .where(PyrusTaskSource.source_id == source_id)
    ).scalar_one()


def _comment_count(db: Session, source_id: int) -> int:
    return db.execute(
        select(func.count())
        .select_from(PyrusComment)
        .join(PyrusTaskSource, PyrusTaskSource.task_id == PyrusComment.task_id)
        .where(PyrusTaskSource.source_id == source_id)
    ).scalar_one()


def _membership_count(db: Session, source_id: int) -> int:
    return db.execute(
        select(func.count())
        .select_from(PyrusTaskSource)
        .where(PyrusTaskSource.source_id == source_id)
    ).scalar_one()


@respx.mock
async def test_historical_sync_creates_tasks_versions_membership(
    db_session: Session, pilot_source: PyrusSource
) -> None:
    _mock_auth()
    form_id = int(pilot_source.pyrus_source_id)
    b = _unique_id_base()
    i1, i2, i3, i4, i5 = b + 1, b + 2, b + 3, b + 4, b + 5

    # Страница 1: item_count=3, без курсора -> [i1,i2,i3] (полная страница).
    # Страница 2: id=gt(i3) -> [i3(дубль границы),i4,i5] (полная страница).
    # Страница 3: id=gt(i5) -> [i5(дубль границы)] (короткая -> естественный конец).
    respx.get(f"{API_URL}/forms/{form_id}/register").mock(
        side_effect=[
            httpx.Response(200, json=_register_page([i1, i2, i3])),
            httpx.Response(200, json=_register_page([i3, i4, i5])),
            httpx.Response(200, json=_register_page([i5])),
        ]
    )
    for task_id in (i1, i2, i3, i4, i5):
        respx.get(f"{API_URL}/tasks/{task_id}").mock(
            return_value=httpx.Response(200, json=_task_detail(task_id))
        )

    run = create_historical_run(
        db_session,
        pilot_source.id,
        window_start=None,
        window_end=None,
        page_size=3,
        include_archived=False,
    )
    result = await execute_run(db_session, run.id, settings=_settings(), actor="test")

    assert result.status == SyncStatus.SUCCESS
    assert result.completeness == Completeness.COMPLETE
    assert result.created_count == 5
    assert result.updated_count == 0
    assert result.error_count == 0

    assert _task_count(db_session, pilot_source.id) == 5
    assert _version_count(db_session, pilot_source.id) == 5
    assert _membership_count(db_session, pilot_source.id) == 5
    assert _comment_count(db_session, pilot_source.id) == 5


@respx.mock
async def test_idempotent_rerun_creates_no_duplicates(
    db_session: Session, pilot_source: PyrusSource
) -> None:
    _mock_auth()
    form_id = int(pilot_source.pyrus_source_id)
    b = _unique_id_base()
    i1, i2, i3, i4, i5 = b + 1, b + 2, b + 3, b + 4, b + 5

    def _register_mock() -> None:
        respx.get(f"{API_URL}/forms/{form_id}/register").mock(
            side_effect=[
                httpx.Response(200, json=_register_page([i1, i2, i3])),
                httpx.Response(200, json=_register_page([i3, i4, i5])),
                httpx.Response(200, json=_register_page([i5])),
            ]
        )

    _register_mock()
    task_route = respx.get(url__regex=rf"{API_URL}/tasks/\d+").mock(
        side_effect=lambda request: httpx.Response(
            200, json=_task_detail(int(request.url.path.rsplit("/", 1)[-1]))
        )
    )

    run1 = create_historical_run(
        db_session, pilot_source.id, window_start=None, window_end=None, page_size=3,
        include_archived=False,
    )
    await execute_run(db_session, run1.id, settings=_settings(), actor="test")
    assert task_route.call_count == 5

    _register_mock()  # новые side_effect для второго прогона тех же трёх страниц
    run2 = create_historical_run(
        db_session, pilot_source.id, window_start=None, window_end=None, page_size=3,
        include_archived=False,
    )
    result2 = await execute_run(db_session, run2.id, settings=_settings(), actor="test")

    assert result2.created_count == 0
    assert result2.updated_count == 0
    assert result2.skipped_count == 5
    # last_modified_date не изменился -> GET /tasks/{id} на втором прогоне не вызывался.
    assert task_route.call_count == 5

    assert _task_count(db_session, pilot_source.id) == 5
    assert _version_count(db_session, pilot_source.id) == 5
    assert _membership_count(db_session, pilot_source.id) == 5


@respx.mock
async def test_per_task_error_is_recorded_and_does_not_abort_run(
    db_session: Session, pilot_source: PyrusSource
) -> None:
    _mock_auth()
    form_id = int(pilot_source.pyrus_source_id)
    b = _unique_id_base()
    i1, i2 = b + 1, b + 2
    respx.get(f"{API_URL}/forms/{form_id}/register").mock(
        side_effect=[
            httpx.Response(200, json=_register_page([i1, i2])),
            httpx.Response(200, json=_register_page([])),
        ]
    )
    respx.get(f"{API_URL}/tasks/{i1}").mock(
        return_value=httpx.Response(200, json=_task_detail(i1))
    )
    respx.get(f"{API_URL}/tasks/{i2}").mock(return_value=httpx.Response(404, json={}))

    run = create_historical_run(
        db_session, pilot_source.id, window_start=None, window_end=None, page_size=2,
        include_archived=False,
    )
    result = await execute_run(db_session, run.id, settings=_settings(), actor="test")

    assert result.status == SyncStatus.SUCCESS
    assert result.completeness == Completeness.PARTIAL
    assert result.created_count == 1
    assert result.error_count == 1
    assert _task_count(db_session, pilot_source.id) == 1


@respx.mock
async def test_pagination_no_progress_marks_run_failed(
    db_session: Session, pilot_source: PyrusSource
) -> None:
    _mock_auth()
    form_id = int(pilot_source.pyrus_source_id)
    b = _unique_id_base()
    i1 = b + 1
    # Полная страница (item_count=1), но единственный id -- сама граница: аномалия.
    respx.get(f"{API_URL}/forms/{form_id}/register").mock(
        side_effect=[
            httpx.Response(200, json=_register_page([i1])),
            httpx.Response(200, json=_register_page([i1])),
        ]
    )
    respx.get(f"{API_URL}/tasks/{i1}").mock(
        return_value=httpx.Response(200, json=_task_detail(i1))
    )

    run = create_historical_run(
        db_session, pilot_source.id, window_start=None, window_end=None, page_size=1,
        include_archived=False,
    )
    with pytest.raises(PaginationNoProgressError):
        await execute_run(db_session, run.id, settings=_settings(), actor="test")

    db_session.refresh(run)
    assert run.status == SyncStatus.FAILED
    assert run.completeness == Completeness.UNKNOWN
    assert run.error is not None
    assert "pagination_no_progress" in run.error


@respx.mock
async def test_resume_continues_from_checkpoint_without_reprocessing(
    db_session: Session, pilot_source: PyrusSource
) -> None:
    _mock_auth()
    form_id = int(pilot_source.pyrus_source_id)
    b = _unique_id_base()
    i1, i2, i3, i4, i5 = b + 1, b + 2, b + 3, b + 4, b + 5

    task3_route = respx.get(f"{API_URL}/tasks/{i3}").mock(
        return_value=httpx.Response(200, json=_task_detail(i3))
    )
    respx.get(f"{API_URL}/tasks/{i1}").mock(
        return_value=httpx.Response(200, json=_task_detail(i1))
    )
    respx.get(f"{API_URL}/tasks/{i2}").mock(
        return_value=httpx.Response(200, json=_task_detail(i2))
    )
    respx.get(f"{API_URL}/forms/{form_id}/register").mock(
        return_value=httpx.Response(200, json=_register_page([i1, i2, i3]))
    )

    run = create_historical_run(
        db_session, pilot_source.id, window_start=None, window_end=None, page_size=3,
        include_archived=False, max_tasks=3,
    )
    # Первый прогон обрабатывает только страницу 1 (max_tasks=3) -> PARTIAL.
    first = await execute_run(db_session, run.id, settings=_settings(), actor="test")
    assert first.status == SyncStatus.PARTIAL
    assert first.cursor_last_id == str(i3)
    assert _task_count(db_session, pilot_source.id) == 3
    assert task3_route.call_count == 1

    # "Resume": снимаем ограничение и продолжаем тот же run_id с того же checkpoint.
    first.max_tasks = None
    db_session.commit()
    respx.get(f"{API_URL}/forms/{form_id}/register").mock(
        side_effect=[
            httpx.Response(200, json=_register_page([i3, i4, i5])),
            httpx.Response(200, json=_register_page([i5])),
        ]
    )
    respx.get(f"{API_URL}/tasks/{i4}").mock(
        return_value=httpx.Response(200, json=_task_detail(i4))
    )
    respx.get(f"{API_URL}/tasks/{i5}").mock(
        return_value=httpx.Response(200, json=_task_detail(i5))
    )

    second = await execute_run(db_session, run.id, settings=_settings(), actor="test")

    assert second.status == SyncStatus.SUCCESS
    assert second.completeness == Completeness.COMPLETE
    assert second.created_count == 5  # 3 из первого прогона + 2 новых
    # Задача i3 — инклюзивный дубль границы курсора, отфильтрована на уровне
    # пагинации ДО учёта created/updated/skipped (она не новая "бизнес-задача"
    # страницы, а артефакт курсора) — поэтому skipped_count не увеличивается.
    assert second.skipped_count == 0
    assert task3_route.call_count == 1  # GET /tasks/{i3} не вызывался повторно на resume
    assert _task_count(db_session, pilot_source.id) == 5


@respx.mock
async def test_changed_task_is_updated_and_gets_new_version(
    db_session: Session, pilot_source: PyrusSource
) -> None:
    """Сценарий инструкции Этапа C п.30: старая задача изменилась -> новая версия,
    старые данные не теряются, last_seen_at обновляется."""
    _mock_auth()
    form_id = int(pilot_source.pyrus_source_id)
    b = _unique_id_base()
    task_id = b + 1

    respx.get(f"{API_URL}/forms/{form_id}/register").mock(
        side_effect=[
            httpx.Response(
                200, json=_register_page([task_id], modified="2026-01-01T00:00:00Z")
            ),
            httpx.Response(200, json=_register_page([])),
        ]
    )
    respx.get(f"{API_URL}/tasks/{task_id}").mock(
        return_value=httpx.Response(
            200, json=_task_detail(task_id, modified="2026-01-01T00:00:00Z")
        )
    )

    run1 = create_historical_run(
        db_session, pilot_source.id, window_start=None, window_end=None, page_size=10,
        include_archived=False,
    )
    first = await execute_run(db_session, run1.id, settings=_settings(), actor="test")
    assert first.created_count == 1
    assert _version_count(db_session, pilot_source.id) == 1

    # Задача "изменилась": другой last_modified_date и другое содержимое поля.
    respx.get(f"{API_URL}/forms/{form_id}/register").mock(
        side_effect=[
            httpx.Response(
                200, json=_register_page([task_id], modified="2026-02-01T00:00:00Z")
            ),
            httpx.Response(200, json=_register_page([])),
        ]
    )
    respx.get(f"{API_URL}/tasks/{task_id}").mock(
        return_value=httpx.Response(
            200,
            json=_task_detail(
                task_id,
                modified="2026-02-01T00:00:00Z",
                extra={"current_step": 2},
            ),
        )
    )

    run2 = create_historical_run(
        db_session, pilot_source.id, window_start=None, window_end=None, page_size=10,
        include_archived=False,
    )
    second = await execute_run(db_session, run2.id, settings=_settings(), actor="test")

    assert second.created_count == 0
    assert second.updated_count == 1
    assert second.skipped_count == 0
    # Новая версия появилась, старая НЕ удалена — обе версии на месте.
    assert _version_count(db_session, pilot_source.id) == 2
    assert _task_count(db_session, pilot_source.id) == 1

    membership = db_session.execute(
        select(PyrusTaskSource).where(PyrusTaskSource.source_id == pilot_source.id)
    ).scalar_one()
    assert membership is not None


# --- Этап G3, раздел 4/19: безопасное хранение confidential+ источников ---


@respx.mock
async def test_confidential_source_sync_blocked_without_encryption_key(
    db_session: Session, confidential_source: PyrusSource
) -> None:
    _mock_auth()
    form_id = int(confidential_source.pyrus_source_id)
    b = _unique_id_base()
    task_id = b + 1
    respx.get(f"{API_URL}/forms/{form_id}/register").mock(
        return_value=httpx.Response(200, json=_register_page([task_id]))
    )
    respx.get(f"{API_URL}/tasks/{task_id}").mock(
        return_value=httpx.Response(200, json=_task_detail(task_id))
    )

    run = create_historical_run(
        db_session, confidential_source.id, window_start=None, window_end=None,
        page_size=10, include_archived=False,
    )
    # raw_payload_encryption_key не задан в _settings() -> жёсткая блокировка,
    # а не тихая запись сырого payload в plaintext.
    with pytest.raises(UnsafeStorageError):
        await execute_run(db_session, run.id, settings=_settings(), actor="test")
    db_session.rollback()


@respx.mock
async def test_confidential_source_sync_redacts_plaintext_and_encrypts_raw(
    db_session: Session, confidential_source: PyrusSource
) -> None:
    _mock_auth()
    form_id = int(confidential_source.pyrus_source_id)
    b = _unique_id_base()
    task_id = b + 1
    secret_value = "СЕКРЕТНОЕ_ЗНАЧЕНИЕ_ИНН_7000000001"
    respx.get(f"{API_URL}/forms/{form_id}/register").mock(
        return_value=httpx.Response(200, json=_register_page([task_id]))
    )
    respx.get(f"{API_URL}/tasks/{task_id}").mock(
        return_value=httpx.Response(
            200,
            json=_task_detail(
                task_id,
                extra={"fields": [{"id": 1, "type": "text", "name": "ИНН", "value": secret_value}]},
            ),
        )
    )

    key = _b64_key()
    settings = _settings(
        raw_payload_encryption_key=key,
        raw_payload_encryption_key_version=1,
        store_raw_pyrus_payload=True,
    )

    run = create_historical_run(
        db_session, confidential_source.id, window_start=None, window_end=None,
        page_size=10, include_archived=False,
    )
    result = await execute_run(db_session, run.id, settings=settings, actor="test")
    assert result.status == SyncStatus.SUCCESS
    assert result.created_count == 1

    task = db_session.execute(
        select(PyrusTask).where(PyrusTask.pyrus_task_id == task_id)
    ).scalar_one()

    # Секретное значение НЕ попало в открытый normalized_payload.
    import json

    plaintext_dump = json.dumps(task.normalized_payload, ensure_ascii=False)
    assert secret_value not in plaintext_dump
    assert task.normalized_payload["_storage_mode"] == "redacted_safe_storage"

    # Полный payload доступен только через дешифровку явно переданным ключом.
    assert task.encrypted_raw_payload is not None
    decrypted = crypto.decrypt_payload(task.encrypted_raw_payload, settings)
    assert decrypted["fields"][0]["value"] == secret_value

    # Комментарии не хранятся в plaintext для confidential+ источников.
    comment = db_session.execute(
        select(PyrusComment).where(PyrusComment.task_id == task.id)
    ).scalar_one()
    assert comment.text_redacted is None
    assert comment.encrypted_text is None  # confidential -> редактируется, не шифруется


# --- Этап G3, раздел G3B-5/18: heartbeat + устойчивость к duplicate delivery ---


@respx.mock
async def test_execute_run_updates_heartbeat(
    db_session: Session, pilot_source: PyrusSource
) -> None:
    _mock_auth()
    form_id = int(pilot_source.pyrus_source_id)
    b = _unique_id_base()
    task_id = b + 1
    respx.get(f"{API_URL}/forms/{form_id}/register").mock(
        return_value=httpx.Response(200, json=_register_page([task_id]))
    )
    respx.get(f"{API_URL}/tasks/{task_id}").mock(
        return_value=httpx.Response(200, json=_task_detail(task_id))
    )

    before = datetime.datetime.now(tz=datetime.UTC)
    run = create_historical_run(
        db_session, pilot_source.id, window_start=None, window_end=None,
        page_size=10, include_archived=False,
    )
    result = await execute_run(db_session, run.id, settings=_settings(), actor="test")

    assert result.last_heartbeat_at is not None
    assert result.last_heartbeat_at >= before


@respx.mock
async def test_duplicate_celery_delivery_after_completion_is_a_safe_noop(
    db_session: Session, pilot_source: PyrusSource
) -> None:
    """Раздел G3B-5: повторная доставка того же run_id Celery-брокером
    (например, после долгой обработки и переотправки без ack) не должна
    дублировать задачи — идемпотентный UPSERT уже это гарантирует, здесь
    явный regression test именно на сценарий "повторный вызов execute_run
    с тем же id после SUCCESS"."""
    _mock_auth()
    form_id = int(pilot_source.pyrus_source_id)
    b = _unique_id_base()
    task_id = b + 1

    respx.get(f"{API_URL}/forms/{form_id}/register").mock(
        side_effect=[
            httpx.Response(200, json=_register_page([task_id])),
            httpx.Response(200, json=_register_page([task_id])),  # граница курсора, без новых
        ]
    )
    respx.get(f"{API_URL}/tasks/{task_id}").mock(
        return_value=httpx.Response(200, json=_task_detail(task_id))
    )

    run = create_historical_run(
        db_session, pilot_source.id, window_start=None, window_end=None,
        page_size=10, include_archived=False,
    )
    first = await execute_run(db_session, run.id, settings=_settings(), actor="test")
    assert first.status == SyncStatus.SUCCESS
    assert first.created_count == 1

    # "Повторная доставка": тот же run_id вызывается снова. Курсор уже на
    # task_id -> id_gt=task_id больше ничего не вернёт -> сразу завершение.
    respx.get(f"{API_URL}/forms/{form_id}/register").mock(
        return_value=httpx.Response(200, json=_register_page([]))
    )
    second = await execute_run(db_session, run.id, settings=_settings(), actor="test")
    assert second.id == first.id
    assert second.created_count == 1  # не увеличилось повторно
    assert _task_count(db_session, pilot_source.id) == 1


@respx.mock
async def test_uncaught_exception_marks_run_failed_not_orphaned_running(
    db_session: Session, pilot_source: PyrusSource
) -> None:
    """Раздел G3B-5 Этапа G3: живым инцидентом (Волна 4, источники 43/82) —
    PyrusValidationError из get_form_register() (уровень страницы) падал
    необработанным, оставляя SyncRun в статусе RUNNING навсегда (осиротевшая
    запись). Теперь любое необработанное исключение помечает run FAILED
    с текстом ошибки перед повторным raise — воспроизводится напрямую
    исключением уровня страницы, не завязано на конкретный HTTP-код."""
    _mock_auth()
    form_id = int(pilot_source.pyrus_source_id)
    respx.get(f"{API_URL}/forms/{form_id}/register").mock(
        return_value=httpx.Response(
            400, json={"error": "some other validation problem", "error_code": "bad_request"}
        )
    )

    run = create_historical_run(
        db_session, pilot_source.id, window_start=None, window_end=None,
        page_size=10, include_archived=False,
    )
    with pytest.raises(Exception):  # noqa: B017 - PyrusValidationError, детали не важны для этого теста
        await execute_run(db_session, run.id, settings=_settings(), actor="test")

    db_session.refresh(run)
    assert run.status == SyncStatus.FAILED
    assert run.error is not None
    assert run.finished_at is not None


@respx.mock
async def test_resuming_queued_run_with_checkpoint_records_sync_resumed_audit(
    db_session: Session, pilot_source: PyrusSource
) -> None:
    """Раздел G3B-5/16: переход QUEUED/STALLED -> RUNNING с непустым
    cursor_last_id — это возобновление, а не первый старт; должно
    фиксироваться отдельным audit-событием sync_resumed."""
    _mock_auth()
    form_id = int(pilot_source.pyrus_source_id)
    respx.get(f"{API_URL}/forms/{form_id}/register").mock(
        return_value=httpx.Response(200, json=_register_page([]))
    )

    run = create_historical_run(
        db_session, pilot_source.id, window_start=None, window_end=None,
        page_size=10, include_archived=False,
    )
    # Симулируем "зависший, потом восстановленный" run с чекпоинтом.
    run.status = SyncStatus.STALLED
    run.cursor_last_id = "12345"
    db_session.commit()

    await execute_run(db_session, run.id, settings=_settings(), actor="test")

    entry = db_session.execute(
        select(AuditLog).where(
            AuditLog.action == "sync_resumed", AuditLog.entity_id == str(run.id)
        )
    ).scalar_one()
    assert entry.actor == "test"


@respx.mock
async def test_highly_restricted_source_encrypts_comment_text(
    db_session: Session, highly_restricted_source: PyrusSource
) -> None:
    """Раздел G3B-1.4: restricted/highly_restricted хранят зашифрованный
    оригинал комментария (не редактируют его в None, как confidential)."""
    _mock_auth()
    form_id = int(highly_restricted_source.pyrus_source_id)
    b = _unique_id_base()
    task_id = b + 1
    comment_text = "паспорт 4507 123456, оклад 150000"
    respx.get(f"{API_URL}/forms/{form_id}/register").mock(
        return_value=httpx.Response(200, json=_register_page([task_id]))
    )
    respx.get(f"{API_URL}/tasks/{task_id}").mock(
        return_value=httpx.Response(
            200,
            json=_task_detail(
                task_id,
                extra={
                    "comments": [
                        {
                            "id": task_id * 1000 + 1,
                            "text": comment_text,
                            "create_date": "2026-01-01T00:00:00Z",
                            "author": {"id": 1},
                        }
                    ]
                },
            ),
        )
    )

    settings = _settings(
        raw_payload_encryption_key=_b64_key(),
        raw_payload_encryption_key_version=1,
        store_raw_pyrus_payload=True,
    )
    run = create_historical_run(
        db_session, highly_restricted_source.id, window_start=None, window_end=None,
        page_size=10, include_archived=False,
    )
    result = await execute_run(db_session, run.id, settings=settings, actor="test")
    assert result.status == SyncStatus.SUCCESS

    task = db_session.execute(
        select(PyrusTask).where(PyrusTask.pyrus_task_id == task_id)
    ).scalar_one()
    comment = db_session.execute(
        select(PyrusComment).where(PyrusComment.task_id == task.id)
    ).scalar_one()
    assert comment.text_redacted is None
    assert comment.encrypted_text is not None
    decrypted = crypto.decrypt_payload(comment.encrypted_text, settings)
    assert decrypted["text"] == comment_text
