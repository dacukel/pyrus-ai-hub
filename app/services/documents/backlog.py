"""Продолжение Этапа G4, раздел 16/17: приоритетная фоновая обработка
backlog DISCOVERED-документов небольшими партиями по расписанию — НЕ
полный разовый обход всего архива (раздел 3: 82.8GB metadata не означает
"скачать всё и сразу", раздел 16: "P0..P5 обрабатываются постепенно").

Тир строится по Sensitivity (то же деление, что и контролируемые волны
G4B-1..4): internal -> confidential -> restricted -> highly_restricted.
Внутри тира — FIFO по Document.id (старые обнаруженные документы первыми).
Обязательный pre-flight перед каждым запуском — при блокировке backlog тихо
пропускает цикл (не поднимает исключение, чтобы не спамить Celery retry)."""

import datetime
from collections.abc import Sequence

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.clients.pyrus import PyrusClient
from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.db.enums import DocumentPipelineStatus, Sensitivity
from app.db.models.document import Document, DocumentSyncRun
from app.db.models.task import PyrusTask
from app.services.documents import pipeline as document_pipeline
from app.services.documents.preflight import run_preflight_check

logger = get_logger(__name__)

DOCUMENT_BACKLOG_TIERS: dict[str, Sensitivity] = {
    "documents-internal": Sensitivity.INTERNAL,
    "documents-confidential": Sensitivity.CONFIDENTIAL,
    "documents-restricted": Sensitivity.RESTRICTED,
    "documents-highly-restricted": Sensitivity.HIGHLY_RESTRICTED,
}


def claim_discovered_documents(
    db: Session, *, limit: int, source_id: int | None = None, sensitivity: Sensitivity | None = None
) -> Sequence[Document]:
    """GATE D: живой инцидент — планировщик Celery (process_document_backlog_tier,
    staggered-расписание) и ручной backlog-скрипт (process-documents CLI по
    source_id) оба сканируют DISCOVERED без claim, каждый своей WHERE (по
    sensitivity/по source_id соответственно) — их множества пересекаются
    (документ одного source_id почти всегда имеет и какую-то sensitivity),
    поэтому оба процесса могут выбрать ОДИН И ТОТ ЖЕ документ и оба попытаться
    создать DocumentVersion(document_id, version_number=1) — второй падает на
    uq_doc_version UniqueViolation (найдено дважды в regression-прогонах,
    воспроизведено на реальных document_id во время активного backlog).

    Атомарный claim: UPDATE ... WHERE id IN (SELECT ... FOR UPDATE SKIP LOCKED)
    — стандартный Postgres-паттерн для очереди с несколькими независимыми
    потребителями. SELECT FOR UPDATE SKIP LOCKED пропускает строки, уже
    заблокированные другой конкурентной транзакцией, вместо того чтобы
    блокироваться на них или выбрать их же — после немедленного commit самого
    claim'а окно блокировки предельно короткое (не на всю обработку волны)."""
    conditions = [Document.download_status == DocumentPipelineStatus.DISCOVERED]
    if source_id is not None:
        conditions.append(Document.source_id == source_id)
    if sensitivity is not None:
        conditions.append(Document.sensitivity == sensitivity)

    # Полоса 1: свежая работа. Ключ — дата последнего изменения ЗАДАЧИ, а
    # не id документа: именно она отличает вложение из сегодняшней заявки
    # от версии файла, пролежавшей в истории два года.
    fresh_take = max(1, (limit * 7) // 10)
    fresh_ids = list(
        db.execute(
            select(Document.id)
            .join(PyrusTask, PyrusTask.id == Document.task_id)
            .where(*conditions)
            .order_by(PyrusTask.last_modified_date.desc().nullslast(), Document.id.desc())
            .limit(fresh_take)
            .with_for_update(of=Document, skip_locked=True)
        ).scalars().all()
    )

    # Полоса 2: прежний FIFO. Без неё исторический пласт не разобрался бы
    # никогда — «сначала свежие» само по себе есть голодание наоборот.
    # Остаток лимита, а НЕ max(1, ...): прежний вариант заставлял взять
    # фоновый документ даже когда свежая полоса уже выбрала весь лимит, и
    # выборка его превышала.
    remaining = limit - len(fresh_ids)
    backlog_ids: list[int] = []
    if remaining > 0:
        backlog_conditions = list(conditions)
        if fresh_ids:
            backlog_conditions.append(Document.id.notin_(fresh_ids))
        backlog_ids = list(
            db.execute(
                select(Document.id)
                .where(*backlog_conditions)
                .order_by(Document.id)
                .limit(remaining)
                .with_for_update(skip_locked=True)
            ).scalars().all()
        )

    candidate_ids = list(dict.fromkeys([*fresh_ids, *backlog_ids]))
    if not candidate_ids:
        return []

    db.execute(
        update(Document)
        .where(Document.id.in_(candidate_ids))
        .values(download_status=DocumentPipelineStatus.QUEUED)
    )
    db.commit()

    return db.execute(
        select(Document).where(Document.id.in_(candidate_ids)).order_by(Document.id)
    ).scalars().all()


async def process_document_backlog_tier(
    db: Session, tier: str, settings: Settings | None = None, *, limit: int = 10
) -> dict[str, int]:
    settings = settings or get_settings()
    sensitivity = DOCUMENT_BACKLOG_TIERS.get(tier)
    if sensitivity is None:
        raise ValueError(f"Неизвестный tier документного backlog: {tier}")

    run = DocumentSyncRun(
        wave_label=f"backlog:{tier}",
        status="running",
        started_at=datetime.datetime.now(datetime.UTC),
    )
    db.add(run)
    db.flush()

    preflight = run_preflight_check(db, settings)
    if not preflight.ok:
        logger.warning("document_backlog_blocked_by_preflight", tier=tier, blockers=preflight.blockers)
        run.status = "blocked_by_preflight"
        run.error = "; ".join(preflight.blockers)[:2000]
        run.finished_at = datetime.datetime.now(datetime.UTC)
        db.commit()
        return {"processed": 0, "skipped_preflight": 1}

    documents = claim_discovered_documents(db, limit=limit, sensitivity=sensitivity)
    run.files_discovered = len(documents)

    if not documents:
        run.status = "success"
        run.finished_at = datetime.datetime.now(datetime.UTC)
        db.commit()
        return {"processed": 0}

    async with PyrusClient(settings) as client:
        for document in documents:
            await document_pipeline.process_discovered_document(
                db, document=document, client=client, settings=settings
            )
            db.commit()

    counts: dict[str, int] = {"processed": len(documents)}
    for document in documents:
        db.refresh(document)
        key = document.download_status.value
        counts[key] = counts.get(key, 0) + 1
        if key in ("ready", "clean"):
            run.files_downloaded += 1
        if key == "ready":
            run.files_clean += 1
        elif key == "infected":
            run.files_infected += 1
        elif key == "failed":
            run.files_failed += 1

    run.status = "success"
    run.finished_at = datetime.datetime.now(datetime.UTC)
    db.commit()
    return counts
