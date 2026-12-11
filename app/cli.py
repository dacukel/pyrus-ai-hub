import asyncio
import datetime
import getpass
import json
from pathlib import Path

import typer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clients.openai_client import OpenAIClient, OpenAIRequestError
from app.clients.pyrus import PyrusClient
from app.core.exceptions import OpenAIConfigurationError
from app.core.logging import configure_logging, get_logger
from app.core.security import hash_password
from app.db.enums import AnalysisRating, SyncStatus
from app.db.models.analysis import AnalysisJob, AnalysisResult, AnalysisReview
from app.db.models.catalog import PyrusCatalogSyncRun
from app.db.models.document import Document
from app.db.models.source import PyrusSource
from app.db.models.sync import SyncRun
from app.db.models.task import PyrusComment, PyrusTask, PyrusTaskSource
from app.db.models.user import User
from app.db.session import SessionLocal
from app.services import analytics as analytics_service
from app.services import discovery, search_index
from app.services.analysis.analyzer import (
    RESUMABLE_JOB_STATUSES,
    execute_analysis_job,
    get_or_create_job,
)
from app.services.analysis.profiles import (
    get_or_create_service_desk_profile,
    get_profile_for_source,
)
from app.services.documents import discovery_sync as document_discovery_sync
from app.services.documents import knowledge_sync as document_knowledge_sync
from app.services.documents import pipeline as document_pipeline
from app.services.field_allowlist import FieldAllowlistNotFoundError
from app.services.payload_builder import build_ai_payload
from app.services.preview import SourceNotFoundError, preview_source
from app.services.redaction import scan_for_leaks
from app.services.search_query import SearchFilters, export_rows, search_tasks
from app.services.sync import catalogs as catalogs_service
from app.services.sync import incremental as incremental_service
from app.services.sync import reconciliation
from app.services.sync.forms import create_historical_run, execute_run
from app.web.export import build_csv, build_json, build_xlsx

app = typer.Typer(
    add_completion=False,
    help="Pyrus AI Hub CLI. Часть команд появится на следующих этапах проекта.",
)
logger = get_logger(__name__)

_FIELD_ALLOWLIST_PATH = Path(__file__).resolve().parents[1] / "config" / "field_allowlist.yaml"


@app.callback()
def _callback() -> None:
    """Pyrus AI Hub — служебные команды."""


@app.command("version")
def version_cmd() -> None:
    """Раздел 7 Этапа G6.4: печатает GIT_COMMIT/BUILD_TIMESTAMP/APP_VERSION
    запечённые в образ (см. app/core/version.py, Dockerfile). worker/beat —
    не HTTP-серверы, у них нет /version, поэтому именно эта команда
    (`docker compose exec worker python -m app.cli version`) используется
    scripts/smoke_test.sh для сверки версии со всеми тремя сервисами
    (api сверяется через HTTP GET /version)."""
    from app.core.version import get_version_info

    info = get_version_info()
    typer.echo(f"git_commit={info['git_commit']}")
    typer.echo(f"build_timestamp={info['build_timestamp']}")
    typer.echo(f"app_version={info['app_version']}")


@app.command("hub-status")
def hub_status_cmd(
    as_json: bool = typer.Option(False, "--json", help="Вывести машинно-читаемый JSON."),
) -> None:
    """Показать единый read-only статус синхронизации и документной очереди."""
    from app.services.sweeps import pipeline_coverage

    db = SessionLocal()
    try:
        report = pipeline_coverage(db)
    finally:
        db.close()

    if as_json:
        typer.echo(json.dumps(report, ensure_ascii=False, default=str, indent=2))
        return

    documents = report.get("documents", {})
    versions = report.get("file_versions", {})
    sources = report.get("sources", {})
    history = report.get("history", {})
    sweeps = report.get("sweeps", {})
    typer.echo("Pyrus AI Hub — статус")
    typer.echo(f"  Источники: синхронизируются за 24ч={sources.get('syncing_last_24h', 0)}, "
               f"заблокированы правами={sources.get('blocked_by_pyrus_permissions', 0)}")
    typer.echo(f"  Документы: обнаружено={documents.get('discovered', 0)}, "
               f"скачано={documents.get('downloaded', 0)}, AV={documents.get('av_passed', 0)}, "
               f"обработано={documents.get('processed', 0)}, индексировано={documents.get('indexed_fragments', 0)}")
    typer.echo(f"  Очередь: pending={documents.get('pending', 0)}, "
               f"failed_download={documents.get('failed_download', 0)}, "
               f"failed_extract={documents.get('failed_extract', 0)}, "
               f"unsupported={documents.get('unsupported', 0)}, "
               f"quarantined={documents.get('quarantined', 0)}")
    typer.echo(f"  Покрытие={documents.get('coverage_percent', 0)}%, "
               f"темп/час={documents.get('throughput_per_hour')}, "
               f"ETA_часов={documents.get('backlog_eta_hours')}, "
               f"старый pending={documents.get('oldest_pending_at')}")
    typer.echo(f"  Версии файлов: цепочек={versions.get('version_chains', 0)}, "
               f"повторных версий={versions.get('superseding_versions', 0)}")
    typer.echo(f"  История: задач={history.get('tasks_with_accumulated_history', 0)}, "
               f"событий={history.get('events', 0)}")
    typer.echo(f"  Reconciliation: {json.dumps(sweeps, ensure_ascii=False, default=str)}")
    typer.echo("  Ограничение: показатели относятся только к источникам, доступным этой учётной записи Pyrus.")


@app.command("create-admin")
def create_admin(
    username: str = typer.Option(..., "--username", help="Логин администратора"),
    password: str = typer.Option(
        ..., "--password", prompt=True, hide_input=True, confirmation_prompt=True
    ),
) -> None:
    """Создать локального администратора веб-интерфейса."""
    configure_logging()
    db = SessionLocal()
    try:
        existing = db.execute(select(User).where(User.username == username)).scalar_one_or_none()
        if existing is not None:
            typer.echo(f"Пользователь '{username}' уже существует.", err=True)
            raise typer.Exit(code=1)

        user = User(
            username=username,
            password_hash=hash_password(password),
            is_active=True,
            is_admin=True,
        )
        db.add(user)
        db.commit()
        typer.echo(f"Администратор '{username}' создан (id={user.id}).")
    finally:
        db.close()


@app.command("test-pyrus")
def test_pyrus() -> None:
    """Проверить подключение к Pyrus API (read-only, без записи в БД)."""
    configure_logging()
    result = asyncio.run(discovery.test_connection())
    status = "SUCCESS" if result.get("authenticated") else "FAILED"
    typer.echo(f"Pyrus authentication: {status}")


@app.command("discover-pyrus")
def discover_pyrus() -> None:
    """Обнаружить формы и списки Pyrus, сохранить как источники (enabled=false)."""
    configure_logging()
    db = SessionLocal()
    try:
        result = asyncio.run(discovery.discover(db, actor="cli"))
        typer.echo(
            f"Форм найдено: {result['forms_discovered']} (новых: {result['forms_new']})"
        )
        typer.echo(
            f"Списков найдено: {result['lists_discovered']} (новых: {result['lists_new']})"
        )
    finally:
        db.close()


@app.command("list-sources")
def list_sources() -> None:
    """Показать источники Pyrus, сохранённые в БД (после discover-pyrus)."""
    db = SessionLocal()
    try:
        sources = db.execute(select(PyrusSource).order_by(PyrusSource.id)).scalars().all()
        if not sources:
            typer.echo("Источники не найдены. Сначала выполните discover-pyrus.")
            return
        for source in sources:
            typer.echo(
                f"id={source.id}\ttype={source.source_type.value}\t"
                f"pyrus_id={source.pyrus_source_id}\tname={source.name}\t"
                f"enabled={source.enabled}"
            )
    finally:
        db.close()


@app.command("preview-source")
def preview_source_cmd(
    source_id: int = typer.Option(
        ..., "--source-id", help="ID источника в таблице pyrus_sources"
    ),
) -> None:
    """Показать до 5 задач источника. Не сохраняет данные, не запускает анализ."""
    configure_logging()
    db = SessionLocal()
    try:
        result = asyncio.run(preview_source(db, source_id, actor="cli"))
        typer.echo(f"Источник {source_id}: получено задач {result['task_count']}")
        for task in result["tasks"]:
            typer.echo(
                f"  id={task['id']} last_modified={task['last_modified_date']} "
                f"fields={task['field_count']}"
            )
    except SourceNotFoundError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    finally:
        db.close()


def _parse_cli_date(value: str, *, end_of_day: bool = False) -> datetime.datetime:
    date_obj = datetime.datetime.strptime(value, "%Y-%m-%d").date()
    time_part = datetime.time.max if end_of_day else datetime.time.min
    return datetime.datetime.combine(date_obj, time_part, tzinfo=datetime.UTC)


def _print_run_summary(run: SyncRun) -> None:
    typer.echo(
        f"run_id={run.id} status={run.status.value} completeness={run.completeness.value} "
        f"cursor_last_id={run.cursor_last_id}"
    )
    typer.echo(
        f"received={run.received_count} created={run.created_count} "
        f"updated={run.updated_count} skipped={run.skipped_count} errors={run.error_count}"
    )
    if run.error:
        typer.echo(f"error={run.error}")


@app.command("enable-source")
def enable_source_cmd(
    source_id: int = typer.Option(..., "--source-id"),
    enabled: bool = typer.Option(True, "--enabled/--disabled"),
) -> None:
    """Включить/выключить источник как активный для синхронизации."""
    db = SessionLocal()
    try:
        source = db.get(PyrusSource, source_id)
        if source is None:
            typer.echo(f"Источник id={source_id} не найден", err=True)
            raise typer.Exit(code=1)
        source.enabled = enabled
        db.commit()
        typer.echo(f"Источник {source_id} ({source.name}): enabled={enabled}")
    finally:
        db.close()


@app.command("sync")
def sync_cmd(
    source_id: int | None = typer.Option(None, "--source-id"),
    mode: str = typer.Option("historical", "--mode", help="historical|incremental"),
    date_from: str | None = typer.Option(None, "--from", help="YYYY-MM-DD"),
    date_to: str | None = typer.Option(None, "--to", help="YYYY-MM-DD"),
    page_size: int = typer.Option(1000, "--page-size"),
    include_archived: bool = typer.Option(False, "--include-archived"),
    max_tasks: int | None = typer.Option(None, "--max-tasks"),
    resume_run_id: int | None = typer.Option(None, "--resume-run-id"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    queue: bool = typer.Option(
        False, "--queue",
        help="Раздел G3B-5: поставить в очередь Celery вместо блокирующего "
        "выполнения в текущем CLI/SSH-сеансе — рекомендуется для крупных "
        "источников (найдено живым инцидентом: обрыв SSH оставил зависший "
        "процесс и неосвобождённую блокировку, источник 69, Волна 3).",
    ),
) -> None:
    """Запустить historical/incremental sync. По умолчанию — синхронно
    (диагностический режим, блокирует текущий процесс); с --queue — ставит
    SyncRun в очередь Celery и возвращается немедленно."""
    configure_logging()
    db = SessionLocal()
    try:
        if resume_run_id is not None:
            existing_run = db.get(SyncRun, resume_run_id)
            if existing_run is None:
                typer.echo(f"SyncRun id={resume_run_id} не найден", err=True)
                raise typer.Exit(code=1)
            typer.echo(
                f"Resume run_id={resume_run_id} "
                f"(status={existing_run.status.value}, cursor={existing_run.cursor_last_id})"
            )
            if dry_run:
                return
            if queue:
                from app.tasks.sync_tasks import run_sync_task

                existing_run.status = SyncStatus.QUEUED
                db.commit()
                run_sync_task.delay(resume_run_id)
                typer.echo(f"queued run_id={resume_run_id}")
                return
            run = asyncio.run(execute_run(db, resume_run_id, actor="cli"))
            if run.sync_type.value == "incremental":
                incremental_service.update_watermark_if_complete(db, run)
            _print_run_summary(run)
            return

        if source_id is None:
            typer.echo("Нужен --source-id (или --resume-run-id)", err=True)
            raise typer.Exit(code=1)

        if mode == "historical":
            window_start = _parse_cli_date(date_from) if date_from else None
            window_end = _parse_cli_date(date_to, end_of_day=True) if date_to else None
            if dry_run:
                typer.echo(
                    f"[dry-run] historical source_id={source_id} "
                    f"window=[{window_start}, {window_end}] page_size={page_size} "
                    f"include_archived={include_archived} max_tasks={max_tasks}"
                )
                return
            run = create_historical_run(
                db,
                source_id,
                window_start=window_start,
                window_end=window_end,
                page_size=page_size,
                include_archived=include_archived,
                max_tasks=max_tasks,
            )
        elif mode == "incremental":
            if dry_run:
                w_start, w_end = incremental_service.compute_incremental_window(source_id, db)
                typer.echo(f"[dry-run] incremental source_id={source_id} window=[{w_start}, {w_end}]")
                return
            run = incremental_service.create_incremental_run(
                db,
                source_id,
                page_size=page_size,
                include_archived=include_archived,
                max_tasks=max_tasks,
            )
        else:
            typer.echo(f"Неизвестный режим sync: {mode}", err=True)
            raise typer.Exit(code=1)

        typer.echo(f"SyncRun создан: id={run.id} type={run.sync_type.value}")
        if queue:
            from app.tasks.sync_tasks import run_sync_task

            run.status = SyncStatus.QUEUED
            db.commit()
            run_sync_task.delay(run.id)
            typer.echo(f"queued run_id={run.id}")
            return
        run = asyncio.run(execute_run(db, run.id, actor="cli"))
        if run.sync_type.value == "incremental":
            if incremental_service.update_watermark_if_complete(db, run):
                typer.echo("Watermark обновлён.")
            else:
                typer.echo("Watermark НЕ обновлён (run не completeness=complete).")
        _print_run_summary(run)
    finally:
        db.close()


@app.command("sync-status")
def sync_status_cmd(run_id: int = typer.Option(..., "--run-id")) -> None:
    """Показать текущий статус и checkpoint запуска синхронизации."""
    db = SessionLocal()
    try:
        run = db.get(SyncRun, run_id)
        if run is None:
            typer.echo(f"SyncRun id={run_id} не найден", err=True)
            raise typer.Exit(code=1)
        _print_run_summary(run)
    finally:
        db.close()


@app.command("resume-sync")
def resume_sync_cmd(run_id: int = typer.Option(..., "--run-id")) -> None:
    """Продолжить незавершённый запуск синхронизации с последнего checkpoint."""
    configure_logging()
    db = SessionLocal()
    try:
        run = asyncio.run(execute_run(db, run_id, actor="cli"))
        if run.sync_type.value == "incremental":
            incremental_service.update_watermark_if_complete(db, run)
        _print_run_summary(run)
    finally:
        db.close()


@app.command("sync-catalogs")
def sync_catalogs_cmd() -> None:
    """GATE D: полная синхронизация справочников Pyrus (GET /catalogs +
    GET /catalogs/{id}) в pyrus_catalogs/headers/items/versions. Не per-
    источник — справочники общие на весь аккаунт."""
    from app.core.config import get_settings

    configure_logging()
    settings = get_settings()
    db = SessionLocal()
    try:
        run = catalogs_service.create_sync_run(db)

        async def _run() -> PyrusCatalogSyncRun:
            async with PyrusClient(settings) as client:
                return await catalogs_service.execute_sync_run(db, run.id, client)

        run = asyncio.run(_run())
        typer.echo(
            f"run_id={run.id} status={run.status.value} completeness={run.completeness.value}"
        )
        typer.echo(
            f"discovered={run.catalogs_discovered} synced={run.catalogs_synced} "
            f"unchanged={run.catalogs_unchanged} skipped_deleted={run.catalogs_skipped_deleted} "
            f"failed={run.catalogs_failed}"
        )
        typer.echo(f"items_upserted={run.items_upserted} items_removed={run.items_removed}")
        if run.error:
            typer.echo(f"error={run.error}")
    finally:
        db.close()


@app.command("reconcile")
def reconcile_cmd(source_id: int = typer.Option(..., "--source-id")) -> None:
    """Сверить полный обход register с содержимым PostgreSQL. Ничего не удаляет."""
    configure_logging()
    db = SessionLocal()
    try:
        report = asyncio.run(reconciliation.reconcile(db, source_id, actor="cli"))
        typer.echo(f"Pyrus unique IDs: {report.pyrus_unique_ids}")
        typer.echo(f"DB unique IDs: {report.db_unique_ids}")
        typer.echo(f"Missing locally: {len(report.missing_locally)}")
        typer.echo(f"Unexpected locally: {len(report.unexpected_locally)}")
        typer.echo(f"Pagination complete: {report.pagination_complete}")
        typer.echo(f"Consistent: {report.is_consistent}")
    finally:
        db.close()


@app.command("test-openai")
def test_openai_cmd() -> None:
    """Проверить подключение к OpenAI API минимальным нейтральным запросом."""
    configure_logging()

    async def _run() -> dict:
        async with OpenAIClient() as client:
            return await client.test_connection()

    try:
        result = asyncio.run(_run())
    except OpenAIConfigurationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    except OpenAIRequestError as exc:
        typer.echo(f"OpenAI authentication: FAILED ({exc})", err=True)
        raise typer.Exit(code=1) from exc

    status = "SUCCESS" if result.get("response_ok") else "FAILED"
    typer.echo(f"OpenAI authentication: {status}")
    typer.echo(f"Model available: {result.get('model')}")


def _find_task_by_pyrus_id(db: Session, pyrus_task_id: int) -> PyrusTask | None:
    return db.execute(
        select(PyrusTask).where(PyrusTask.pyrus_task_id == pyrus_task_id)
    ).scalar_one_or_none()


@app.command("preview-ai-payload")
def preview_ai_payload_cmd(
    task_id: int = typer.Option(..., "--task-id", help="pyrus_task_id (не внутренний id)"),
) -> None:
    """Показать именно тот payload (после allowlist+redaction), который уйдёт в OpenAI."""
    db = SessionLocal()
    try:
        task = _find_task_by_pyrus_id(db, task_id)
        if task is None:
            typer.echo(f"Задача pyrus_task_id={task_id} не найдена локально", err=True)
            raise typer.Exit(code=1)

        comments = db.execute(
            select(PyrusComment).where(PyrusComment.task_id == task.id)
        ).scalars().all()

        try:
            payload, report = build_ai_payload(task, comments)
        except FieldAllowlistNotFoundError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=1) from exc

        leaks = scan_for_leaks(payload)

        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        typer.echo("---")
        typer.echo(f"Redaction report: {report}")
        if leaks:
            typer.echo(f"BLOCK OPENAI REQUEST — обнаружены потенциальные утечки: {leaks}", err=True)
            raise typer.Exit(code=1)
        typer.echo("Leak scan: OK (утечек не обнаружено)")
    finally:
        db.close()


@app.command("analyze")
def analyze_cmd(
    task_id: int | None = typer.Option(None, "--task-id", help="pyrus_task_id одной задачи"),
    source_id: int | None = typer.Option(None, "--source-id", help="Массовый анализ по источнику"),
    limit: int = typer.Option(5, "--limit", help="Максимум задач при --source-id"),
) -> None:
    """Синхронный (диагностический) запуск анализа: одна задача или limit задач источника.

    Раздел "AI-профили по доменам" Этапа "Единый Hub 1.0": профиль
    выбирается по business_domain источника задачи (get_profile_for_source),
    не всегда service_desk — HR/договоры/платежи получают профиль с
    подходящей формулировкой вместо IT-service-desk framing."""
    configure_logging()
    db = SessionLocal()
    try:
        if task_id is not None:
            task = _find_task_by_pyrus_id(db, task_id)
            if task is None:
                typer.echo(f"Задача pyrus_task_id={task_id} не найдена локально", err=True)
                raise typer.Exit(code=1)
            task_source = db.execute(
                select(PyrusSource)
                .join(PyrusTaskSource, PyrusTaskSource.source_id == PyrusSource.id)
                .where(PyrusTaskSource.task_id == task.id)
            ).scalars().first()
            profile = get_profile_for_source(db, task_source) if task_source else get_or_create_service_desk_profile(db)
            job, created = get_or_create_job(db, task, profile)
            if created or job.status in RESUMABLE_JOB_STATUSES:
                job = asyncio.run(execute_analysis_job(db, job.id, actor="cli"))
            else:
                typer.echo(
                    f"job_id={job.id} уже в терминальном статусе "
                    f"{job.status.value} — используйте retry для повтора"
                )
            _print_job_summary(job)
            return

        if source_id is not None:
            source = db.get(PyrusSource, source_id)
            if source is None:
                typer.echo(f"Источник id={source_id} не найден", err=True)
                raise typer.Exit(code=1)
            profile = get_profile_for_source(db, source)
            typer.echo(f"Профиль анализа: {profile.code} ({profile.name})")
            tasks = db.execute(
                select(PyrusTask)
                .join(PyrusTaskSource, PyrusTaskSource.task_id == PyrusTask.id)
                .where(PyrusTaskSource.source_id == source_id)
                .order_by(PyrusTask.id)
                .limit(limit)
            ).scalars().all()
            typer.echo(f"Найдено задач для анализа: {len(tasks)}")
            for task in tasks:
                job, created = get_or_create_job(db, task, profile)
                if created or job.status in RESUMABLE_JOB_STATUSES:
                    job = asyncio.run(execute_analysis_job(db, job.id, actor="cli"))
                _print_job_summary(job)
            return

        typer.echo("Нужен --task-id или --source-id", err=True)
        raise typer.Exit(code=1)
    finally:
        db.close()


def _print_job_summary(job: AnalysisJob) -> None:
    typer.echo(
        f"job_id={job.id} task_id={job.task_id} status={job.status.value} "
        f"escalated={job.escalated}"
    )
    if job.error:
        typer.echo(f"  error={job.error}")


@app.command("list-analysis")
def list_analysis_cmd(
    status: str | None = typer.Option(None, "--status"),
    limit: int = typer.Option(50, "--limit"),
) -> None:
    """Показать последние AnalysisJob."""
    db = SessionLocal()
    try:
        query = select(AnalysisJob).order_by(AnalysisJob.id.desc()).limit(limit)
        if status is not None:
            query = query.where(AnalysisJob.status == status)
        jobs = db.execute(query).scalars().all()
        if not jobs:
            typer.echo("Задач анализа не найдено.")
            return
        for job in jobs:
            _print_job_summary(job)
    finally:
        db.close()


@app.command("rate-analysis")
def rate_analysis_cmd(
    result_id: int = typer.Option(..., "--result-id", help="ID строки analysis_results"),
    rating: str = typer.Option(
        ..., "--rating", help="correct|partially_correct|incorrect"
    ),
    comment: str | None = typer.Option(None, "--comment"),
    reviewed_by: str = typer.Option("cli", "--reviewed-by"),
) -> None:
    """Ручная оценка качества результата анализа."""
    db = SessionLocal()
    try:
        result = db.get(AnalysisResult, result_id)
        if result is None:
            typer.echo(f"AnalysisResult id={result_id} не найден", err=True)
            raise typer.Exit(code=1)
        try:
            rating_enum = AnalysisRating(rating)
        except ValueError:
            typer.echo(
                f"Некорректный rating '{rating}'. Допустимо: "
                f"{[r.value for r in AnalysisRating]}",
                err=True,
            )
            raise typer.Exit(code=1) from None

        review = AnalysisReview(
            result_id=result.id,
            rating=rating_enum,
            comment=comment,
            reviewed_by=reviewed_by,
            created_at=datetime.datetime.now(tz=datetime.UTC),
        )
        db.add(review)
        db.commit()
        typer.echo(f"Оценка сохранена: result_id={result_id} rating={rating_enum.value}")
    finally:
        db.close()


@app.command("reindex-search")
def reindex_search_cmd(
    source_id: int | None = typer.Option(None, "--source-id"),
    task_id: int | None = typer.Option(None, "--task-id", help="pyrus_task_id"),
    full: bool = typer.Option(False, "--full", help="Переиндексировать все задачи"),
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Построить/обновить task_search_documents. Не обращается к OpenAI."""
    if not full and source_id is None and task_id is None:
        typer.echo("Нужен --source-id, --task-id или --full", err=True)
        raise typer.Exit(code=1)
    db = SessionLocal()
    try:
        if dry_run:
            query = select(PyrusTask.id)
            if task_id is not None:
                query = query.where(PyrusTask.pyrus_task_id == task_id)
            if source_id is not None:
                query = query.join(
                    PyrusTaskSource, PyrusTaskSource.task_id == PyrusTask.id
                ).where(PyrusTaskSource.source_id == source_id)
            count = len(db.execute(query).all())
            typer.echo(f"[dry-run] будет переиндексировано задач: {count}")
            return
        stats = search_index.reindex_all(db, source_id=source_id, task_id=task_id)
        typer.echo(f"Переиндексировано задач: {stats['tasks_indexed']}")
    finally:
        db.close()


@app.command("search")
def search_cmd(
    query: str = typer.Option(..., "--query", help="Текст запроса или точный Pyrus ID"),
    limit: int = typer.Option(20, "--limit"),
) -> None:
    """Полнотекстовый поиск по локальному индексу (диагностика CLI)."""
    db = SessionLocal()
    try:
        page = search_tasks(db, SearchFilters(q=query, limit=limit))
        typer.echo(f"Найдено: {page.total} (показано {len(page.items)})")
        for item in page.items:
            typer.echo(
                f"  id={item.pyrus_task_id} status={item.status} "
                f"priority={item.priority} has_analysis={item.has_analysis}"
            )
    finally:
        db.close()


@app.command("analytics-summary")
def analytics_summary_cmd(source_id: int | None = typer.Option(None, "--source-id")) -> None:
    """Показать сводку аналитики (та же логика, что и /analytics)."""
    db = SessionLocal()
    try:
        summary = analytics_service.get_summary(db, SearchFilters(source_id=source_id))
        typer.echo(f"Всего задач: {summary.total_tasks}")
        typer.echo(f"Проанализировано: {summary.analyzed_tasks} ({summary.coverage_percent}%)")
        typer.echo(f"validation_failed: {summary.validation_failed}")
        typer.echo(f"failed: {summary.failed}")
        typer.echo(f"blocked_by_redaction: {summary.blocked_by_redaction}")
        typer.echo(f"stale: {summary.stale}")
        typer.echo(f"не проанализировано: {summary.not_analyzed}")
        typer.echo(f"средняя уверенность: {summary.average_confidence}")
    finally:
        db.close()


@app.command("export")
def export_cmd(
    output: str = typer.Option(..., "--output", help="Путь к выходному файлу"),
    fmt: str = typer.Option("csv", "--format", help="csv|xlsx|json"),
    source_id: int | None = typer.Option(None, "--source-id"),
    max_rows: int = typer.Option(5000, "--max-rows"),
) -> None:
    """Экспорт отфильтрованной выборки задач (redacted, formula-injection safe)."""
    if fmt not in ("csv", "xlsx", "json"):
        typer.echo("Недопустимый --format (csv|xlsx|json)", err=True)
        raise typer.Exit(code=1)
    db = SessionLocal()
    try:
        rows = export_rows(db, SearchFilters(source_id=source_id), max_rows)
        builder = {"csv": build_csv, "xlsx": build_xlsx, "json": build_json}[fmt]
        body = builder(rows)
        with open(output, "wb") as f:
            f.write(body)
        typer.echo(f"Экспортировано строк: {len(rows)} -> {output}")
    finally:
        db.close()


@app.command("reset-admin-password")
def reset_admin_password_cmd(
    username: str = typer.Option(..., "--username", help="Логин администратора"),
) -> None:
    """Безопасно сбросить пароль администратора. Пароль вводится интерактивно
    (скрыто), не передаётся аргументом командной строки и не пишется в логи."""
    configure_logging()
    db = SessionLocal()
    try:
        user = db.execute(select(User).where(User.username == username)).scalar_one_or_none()
        if user is None:
            typer.echo(f"Пользователь '{username}' не найден.", err=True)
            raise typer.Exit(code=1)

        password = getpass.getpass("Новый пароль: ")
        password_confirm = getpass.getpass("Повторите пароль: ")
        if password != password_confirm:
            typer.echo("Пароли не совпадают.", err=True)
            raise typer.Exit(code=1)
        if len(password) < 8:
            typer.echo("Пароль должен быть не короче 8 символов.", err=True)
            raise typer.Exit(code=1)

        user.password_hash = hash_password(password)
        db.commit()
        typer.echo(f"Пароль пользователя '{username}' обновлён.")
    finally:
        db.close()


@app.command("classify-sources")
def classify_sources_cmd() -> None:
    """Этап G, G1: классифицировать все источники по имени (устаревшие/домен).
    Не запускает синхронизацию, не меняет enabled/chat_visible/writeback_allowed."""
    from app.services.source_governance import classify_all_sources

    db = SessionLocal()
    try:
        results = classify_all_sources(db)
        counts: dict[str, int] = {}
        for r in results:
            counts[r.recommended_status.value] = counts.get(r.recommended_status.value, 0) + 1
        typer.echo(f"Классифицировано источников: {len(results)}")
        for status, count in sorted(counts.items()):
            typer.echo(f"  {status}: {count}")
    finally:
        db.close()


@app.command("source-catalog")
def source_catalog_cmd() -> None:
    """Этап G, G1: вывести каталог источников (форма/ID/домен/статус/chat_visible/write)."""
    db = SessionLocal()
    try:
        sources = db.execute(select(PyrusSource).order_by(PyrusSource.governance_status, PyrusSource.name)).scalars().all()
        for s in sources:
            typer.echo(
                f"{s.id}\t{s.pyrus_source_id}\t{s.governance_status.value}\t"
                f"{s.business_domain or '-'}\t{'chat' if s.chat_visible else '-'}\t"
                f"{'write' if s.writeback_allowed else '-'}\t{s.name}"
            )
    finally:
        db.close()


@app.command("audit-sources")
def audit_sources_cmd(
    report_path: str = typer.Option("/tmp/stage_g2_inventory.json", "--report-path"),
    max_concurrency: int = typer.Option(4, "--max-concurrency"),
    limit: int | None = typer.Option(None, "--limit", help="Ограничить число источников (для теста)"),
) -> None:
    """Этап G2A: read-only аудит всех pending_review источников
    (GET /forms/{id}, GET /forms/{id}/register) — без OpenAI, без записи в
    Pyrus. Обновляет business_domain/sensitivity/governance_status/
    task_count_cached/last_activity_at в БД и сохраняет полный JSON-отчёт
    (с сигналами по полям и реестру) на диск для построения markdown-отчёта."""
    import dataclasses as dc

    from app.clients.pyrus import PyrusClient
    from app.core.exceptions import (
        PyrusAccessDeniedError,
        PyrusNotFoundError,
        PyrusRateLimitError,
        PyrusTemporaryError,
        PyrusValidationError,
    )
    from app.db.enums import SourceGovernanceStatus
    from app.services.source_inventory import SourceAuditResult, audit_source

    db = SessionLocal()
    try:
        query = select(PyrusSource).where(
            PyrusSource.governance_status == SourceGovernanceStatus.PENDING_REVIEW
        ).order_by(PyrusSource.id)
        if limit:
            query = query.limit(limit)
        pending = db.execute(query).scalars().all()
        typer.echo(f"Источников для аудита: {len(pending)}")

        sem = asyncio.Semaphore(max_concurrency)
        results: list = []
        errors = 0

        async def _run_one(source: PyrusSource, client: PyrusClient) -> None:
            async with sem:
                result = await audit_source(
                    client, source.id, source.pyrus_source_id, source.name,
                    source.business_domain, is_already_deprecated=False,
                )
                results.append(result)
                status_note = "OK" if result.error is None else f"ERROR: {result.error[:80]}"
                typer.echo(f"  [{len(results)}/{len(pending)}] {source.name[:50]:50s} -> {status_note}")

        async def _run_all() -> None:
            async with PyrusClient() as client:
                await asyncio.gather(*[_run_one(s, client) for s in pending])

        try:
            asyncio.run(_run_all())
        except (
            PyrusAccessDeniedError, PyrusNotFoundError, PyrusRateLimitError,
            PyrusTemporaryError, PyrusValidationError,
        ) as exc:
            typer.echo(f"Прервано ошибкой Pyrus API: {exc}", err=True)

        for r in results:
            source = db.get(PyrusSource, r.source_id)
            if source is None:
                continue
            if r.error is not None:
                errors += 1
                source.governance_status = SourceGovernanceStatus.ERROR
                continue
            source.business_domain = r.recommended_domain
            source.sensitivity = r.recommended_sensitivity
            source.governance_status = r.recommended_status
            if r.register:
                source.task_count_cached = r.register.task_count_all_sample
                source.last_activity_at = r.register.last_activity_at
        db.commit()

        def _serialize(r: SourceAuditResult) -> dict:
            d = dc.asdict(r)
            return json.loads(json.dumps(d, default=str))

        with open(report_path, "w", encoding="utf-8") as f:
            json.dump([_serialize(r) for r in results], f, ensure_ascii=False, indent=2, default=str)

        typer.echo(f"Готово: {len(results)} аудитов, ошибок: {errors}. Отчёт: {report_path}")
    finally:
        db.close()


@app.command("migrate-sensitive-storage")
def migrate_sensitive_storage_cmd(
    dry_run: bool = typer.Option(False, "--dry-run"),
    source_id: int | None = typer.Option(None, "--source-id"),
    all_sensitive: bool = typer.Option(False, "--all-sensitive"),
    batch_size: int = typer.Option(200, "--batch-size"),
    verify: bool = typer.Option(False, "--verify"),
) -> None:
    """Раздел G3B-1: ретроактивная миграция ранее сохранённых plaintext-задач
    confidential/restricted/highly_restricted источников в safe storage
    (AES-256-GCM). Идемпотентно — повторный запуск безопасен (checkpoint по
    task.id, resume автоматический через пропуск уже мигрированных строк)."""
    from sqlalchemy import func
    from sqlalchemy import text as sql_text

    from app.core.config import get_settings
    from app.db.enums import Sensitivity
    from app.services import sensitive_migration
    from app.services.crypto import EncryptionKeyError

    if source_id is None and not all_sensitive:
        typer.echo("Нужен --source-id или --all-sensitive", err=True)
        raise typer.Exit(code=1)

    configure_logging()
    settings = get_settings()
    db = SessionLocal()
    try:
        if source_id is not None:
            source = db.get(PyrusSource, source_id)
            if source is None:
                typer.echo(f"Источник id={source_id} не найден", err=True)
                raise typer.Exit(code=1)
            sources = [source]
        else:
            sources = list(
                db.execute(
                    select(PyrusSource)
                    .where(
                        PyrusSource.sensitivity.in_(
                            [Sensitivity.CONFIDENTIAL, Sensitivity.RESTRICTED, Sensitivity.HIGHLY_RESTRICTED]
                        )
                    )
                    .order_by(PyrusSource.id)
                ).scalars().all()
            )

        mode_prefix = "[dry-run] " if dry_run else ""
        for source in sources:
            try:
                total = sensitive_migration.migrate_source_fully(
                    db, source, batch_size=batch_size, dry_run=dry_run, settings=settings,
                )
            except EncryptionKeyError as exc:
                typer.echo(f"{mode_prefix}source_id={source.id}: ОШИБКА — {exc}", err=True)
                continue
            typer.echo(
                f"{mode_prefix}source_id={source.id} ({source.name}) [{source.sensitivity.value}]: "
                f"scanned={total.tasks_scanned} migrated={total.tasks_migrated} "
                f"already_safe={total.tasks_already_safe} versions_migrated={total.versions_migrated} "
                f"comments_redacted={total.comments_redacted} comments_encrypted={total.comments_encrypted} "
                f"comments_unchanged={total.comments_unchanged}"
            )
            if verify and not dry_run:
                remaining = db.execute(
                    select(func.count())
                    .select_from(PyrusTask)
                    .join(PyrusTaskSource, PyrusTaskSource.task_id == PyrusTask.id)
                    .where(PyrusTaskSource.source_id == source.id)
                    .where(
                        sql_text(
                            "normalized_payload->>'_storage_mode' IS DISTINCT FROM 'redacted_safe_storage'"
                        )
                    )
                ).scalar_one()
                typer.echo(f"  verify: plaintext задач осталось = {remaining}")
    finally:
        db.close()


@app.command("verify-encryption-key")
def verify_encryption_key_cmd() -> None:
    """Раздел G3B-2: расшифровывает контрольную запись и подтверждает
    key version — НЕ выводит plaintext, только факт успеха/неуспеха."""
    from app.core.config import get_settings
    from app.services import crypto

    settings = get_settings()
    if not crypto.encryption_configured(settings):
        typer.echo(
            "НЕ НАСТРОЕНО: store_raw_pyrus_payload/raw_payload_encryption_key отсутствуют", err=True
        )
        raise typer.Exit(code=1)

    probe = {"_verify_probe": True, "key_version": settings.raw_payload_encryption_key_version}
    try:
        blob = crypto.encrypt_payload(probe, settings)
        decrypted = crypto.decrypt_payload(blob, settings)
    except crypto.EncryptionKeyError as exc:
        typer.echo(f"ОШИБКА: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    ok = decrypted == probe
    typer.echo(f"encryption_key: {'OK' if ok else 'MISMATCH'}")
    typer.echo(f"active_key_version: {settings.raw_payload_encryption_key_version}")
    typer.echo(f"blob_size_bytes: {len(blob)}")
    if not ok:
        raise typer.Exit(code=1)

    # Дополнительно: расшифровываем одну реальную зашифрованную запись из БД
    # (если такие уже есть), не выводя её содержимое — только факт успеха.
    db = SessionLocal()
    try:
        sample = db.execute(
            select(PyrusTask).where(PyrusTask.encrypted_raw_payload.is_not(None)).limit(1)
        ).scalar_one_or_none()
        if sample is not None and sample.encrypted_raw_payload is not None:
            try:
                crypto.decrypt_payload(sample.encrypted_raw_payload, settings)
                typer.echo(f"real_record_check: OK (task_id={sample.pyrus_task_id})")
            except crypto.EncryptionKeyError as exc:
                typer.echo(f"real_record_check: FAILED — {exc}", err=True)
                raise typer.Exit(code=1) from exc
        else:
            typer.echo("real_record_check: пропущен (в БД пока нет зашифрованных задач)")
    finally:
        db.close()


@app.command("verify-document-encryption-key")
def verify_document_encryption_key_cmd() -> None:
    """Этап G4, раздел 5: проверяет DOCUMENT_ENCRYPTION_KEY (ОТДЕЛЬНЫЙ от
    raw_payload_encryption_key) шифрованием/расшифровкой тестовых байт в
    памяти — не пишет на диск, не использует реальные документы, не выводит
    значение ключа."""
    from app.core.config import get_settings
    from app.services.documents import crypto as document_crypto

    settings = get_settings()
    if not document_crypto.document_encryption_configured(settings):
        typer.echo("НЕ НАСТРОЕНО: document_encryption_key отсутствует", err=True)
        raise typer.Exit(code=1)

    probe = b"_verify_document_probe_" + str(settings.document_encryption_key_version).encode()
    try:
        blob = document_crypto.encrypt_bytes(probe, settings)
        decrypted = document_crypto.decrypt_bytes(blob, settings)
    except document_crypto.DocumentEncryptionKeyError as exc:
        typer.echo(f"ОШИБКА: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    ok = decrypted == probe
    typer.echo(f"document_encryption_key: {'OK' if ok else 'MISMATCH'}")
    typer.echo(f"active_key_version: {settings.document_encryption_key_version}")
    typer.echo(f"blob_size_bytes: {len(blob)}")
    if not ok:
        raise typer.Exit(code=1)


@app.command("sync-documents")
def sync_documents_cmd(
    source_id: int = typer.Option(..., "--source-id"),
    limit: int = typer.Option(0, "--limit", help="0 = все задачи источника"),
) -> None:
    """Этап G4A/G4B: создаёт/обновляет строки documents/document_sources из
    УЖЕ синхронизированных задач источника — без новых обращений к Pyrus API."""
    from app.core.config import get_settings

    configure_logging()
    settings = get_settings()
    db = SessionLocal()
    try:
        source = db.get(PyrusSource, source_id)
        if source is None:
            typer.echo(f"Источник {source_id} не найден", err=True)
            raise typer.Exit(code=1)
        query = (
            select(PyrusTask)
            .join(PyrusTaskSource, PyrusTaskSource.task_id == PyrusTask.id)
            .where(PyrusTaskSource.source_id == source_id)
        )
        if limit:
            query = query.limit(limit)
        tasks = db.execute(query).scalars().all()
        total_created = 0
        for task in tasks:
            total_created += document_discovery_sync.sync_documents_for_task(db, task, source, settings)
        db.commit()
        typer.echo(f"tasks_scanned={len(tasks)} documents_created={total_created}")
    finally:
        db.close()


@app.command("preflight-check")
def preflight_check_cmd() -> None:
    """Продолжение Этапа G4, раздел 4: агрегированный отчёт перед волной —
    без имён файлов, без содержимого документов."""
    from app.core.config import get_settings
    from app.services.documents.preflight import run_preflight_check

    db = SessionLocal()
    try:
        report = run_preflight_check(db, get_settings())
        typer.echo(f"ok={report.ok}")
        typer.echo(f"disk_free_gb={report.disk_free_gb} / total={report.disk_total_gb} (min_required={report.disk_min_required_gb})")
        typer.echo(f"storage_used_gb={report.storage_used_gb} / quota={report.storage_quota_gb}")
        typer.echo(f"quarantine_used_gb={report.quarantine_used_gb} / quota={report.quarantine_quota_gb}")
        typer.echo(f"clamav_available={report.clamav_available}")
        typer.echo(f"document_encryption_key_configured={report.document_encryption_key_configured}")
        typer.echo(f"stalled_sync_runs={report.stalled_sync_runs}")
        typer.echo(f"documents_by_status={report.documents_by_status}")
        typer.echo(f"documents_by_scan_status={report.documents_by_scan_status}")
        if report.blockers:
            typer.echo("BLOCKERS:")
            for b in report.blockers:
                typer.echo(f"  - {b}")
            raise typer.Exit(code=1)
    finally:
        db.close()


@app.command("process-documents")
def process_documents_cmd(
    source_id: int = typer.Option(..., "--source-id"),
    limit: int = typer.Option(20, "--limit", help="Раздел G4B: волна не больше 20 файлов за раз"),
    skip_preflight: bool = typer.Option(False, "--skip-preflight", help="Только для тестов/отладки"),
) -> None:
    """Этап G4B: скачивание+карантин+сканирование+извлечение для документов
    источника в статусе DISCOVERED — последовательно (не параллельно), с
    учётом rate limit Pyrus. Один упавший файл не прерывает волну (раздел 8).
    Обязательный pre-flight перед стартом (раздел 4 продолжения G4)."""
    from app.core.config import get_settings
    from app.services.documents.preflight import run_preflight_check

    configure_logging()
    settings = get_settings()
    db = SessionLocal()
    try:
        if not skip_preflight:
            report = run_preflight_check(db, settings)
            if not report.ok:
                typer.echo("PRE-FLIGHT ЗАБЛОКИРОВАЛ ВОЛНУ:", err=True)
                for b in report.blockers:
                    typer.echo(f"  - {b}", err=True)
                raise typer.Exit(code=1)
        from app.services.documents.backlog import claim_discovered_documents

        documents = claim_discovered_documents(db, limit=limit, source_id=source_id)
        if not documents:
            typer.echo("Нет документов в статусе DISCOVERED для этого источника")
            return

        async def _run() -> None:
            async with PyrusClient(settings) as client:
                for document in documents:
                    await document_pipeline.process_discovered_document(
                        db, document=document, client=client, settings=settings
                    )
                    db.commit()

        asyncio.run(_run())

        counts: dict[str, int] = {}
        for document in documents:
            db.refresh(document)
            key = document.download_status.value
            counts[key] = counts.get(key, 0) + 1
        typer.echo(f"processed={len(documents)} " + " ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    finally:
        db.close()


@app.command("sync-knowledge-base")
def sync_knowledge_base_cmd() -> None:
    """Этап G4G: read-only синхронизация структуры + статей Базы знаний Pyrus
    в knowledge_sections/knowledge_articles/knowledge_article_versions.
    document_chat_visible остаётся False для всех статей (раздел 25)."""
    from app.core.config import get_settings

    configure_logging()
    settings = get_settings()
    db = SessionLocal()
    try:

        async def _run() -> dict[str, int]:
            async with PyrusClient(settings) as client:
                return await document_knowledge_sync.sync_knowledge_base(db, client)

        result = asyncio.run(_run())
        db.commit()
        typer.echo(" ".join(f"{k}={v}" for k, v in result.items()))
    finally:
        db.close()


@app.command("verify-document-restore")
def verify_document_restore_cmd(
    database_url: str = typer.Option(..., "--database-url", help="Изолированная restore-test БД, НЕ production"),
    storage_dir: str = typer.Option(..., "--storage-dir", help="Каталог с распакованным document_storage (clean/)"),
    sample_size: int = typer.Option(3, "--sample-size"),
) -> None:
    """Продолжение Этапа G4, раздел 18: test-restore — метаданные + encrypted
    binary + ключ -> расшифровка -> sha256 совпадает -> fragment/table/cell
    provenance сохранён. database_url ОБЯЗАН указывать на изолированную
    restore-test БД (проверяется по имени, содержащему 'restore_test') —
    защита от случайного запуска против production."""
    if "restore_test" not in database_url:
        typer.echo(
            "ОШИБКА: --database-url должен указывать на изолированную restore-test БД "
            "(имя должно содержать 'restore_test') — отказ от запуска против production",
            err=True,
        )
        raise typer.Exit(code=1)

    import hashlib
    from pathlib import Path

    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker

    from app.core.config import get_settings
    from app.db.models.document import (
        Document,
        DocumentCell,
        DocumentFragment,
        DocumentTable,
        DocumentTableRow,
        DocumentVersion,
    )
    from app.services.documents.crypto import decrypt_bytes

    settings = get_settings()
    restore_settings = settings.model_copy(update={"document_storage_dir": storage_dir})

    engine = create_engine(database_url, pool_pre_ping=True, future=True)
    RestoreSession = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)
    db = RestoreSession()
    try:
        documents = db.execute(
            select(Document).where(Document.sha256.isnot(None), Document.storage_key.isnot(None)).limit(sample_size)
        ).scalars().all()
        if not documents:
            typer.echo("НЕТ документов с sha256/storage_key в восстановленной БД для проверки", err=True)
            raise typer.Exit(code=1)

        checked = 0
        for document in documents:
            assert document.storage_key is not None  # noqa: S101 - гарантировано WHERE storage_key.isnot(None)
            path = Path(storage_dir) / document.storage_key
            if not path.exists():
                typer.echo(f"ОШИБКА: файл не найден на диске для document_id={document.id}", err=True)
                raise typer.Exit(code=1)
            blob = path.read_bytes()
            plaintext = decrypt_bytes(blob, restore_settings)
            actual_sha256 = hashlib.sha256(plaintext).hexdigest()
            if actual_sha256 != document.sha256:
                typer.echo(f"ОШИБКА: sha256 не совпадает для document_id={document.id}", err=True)
                raise typer.Exit(code=1)

            version = db.execute(
                select(DocumentVersion).where(DocumentVersion.document_id == document.id)
            ).scalar_one_or_none()
            fragment_count = 0
            cell_count = 0
            if version is not None:
                fragment_count = len(
                    db.execute(
                        select(DocumentFragment).where(DocumentFragment.document_version_id == version.id)
                    ).scalars().all()
                )
                table_ids = db.execute(
                    select(DocumentTable.id).where(DocumentTable.document_version_id == version.id)
                ).scalars().all()
                if table_ids:
                    row_ids = db.execute(
                        select(DocumentTableRow.id).where(DocumentTableRow.table_id.in_(table_ids))
                    ).scalars().all()
                    if row_ids:
                        cell_count = len(
                            db.execute(select(DocumentCell).where(DocumentCell.row_id.in_(row_ids))).scalars().all()
                        )
            typer.echo(
                f"document_id={document.id} sha256_match=OK fragments={fragment_count} cells={cell_count}"
            )
            checked += 1

        typer.echo(f"verify-document-restore: OK ({checked}/{len(documents)} проверены)")
    finally:
        db.close()


@app.command("seed-document-access-policies")
def seed_document_access_policies_cmd() -> None:
    """Продолжение Этапа G4, раздел 21: создаёт/обновляет определения
    ролевых политик доступа — НЕ назначает их ни одному документу."""
    from app.services.documents.access_policies import seed_default_access_policies

    db = SessionLocal()
    try:
        result = seed_default_access_policies(db)
        typer.echo(f"created={result['created']} updated={result['updated']}")
    finally:
        db.close()


@app.command("reconcile-document")
def reconcile_document_cmd(document_id: int = typer.Option(..., "--document-id")) -> None:
    """Продолжение Этапа G4, раздел 10: сверка финансовых таблиц одного
    документа — печатает только агрегаты (sheet/column/суммы), без PII."""
    from app.db.models.document import DocumentVersion
    from app.services.documents.reconciliation import reconcile_document_version

    db = SessionLocal()
    try:
        document = db.get(Document, document_id)
        if document is None:
            typer.echo(f"Документ {document_id} не найден", err=True)
            raise typer.Exit(code=1)
        version = db.execute(
            select(DocumentVersion).where(DocumentVersion.document_id == document_id)
        ).scalar_one_or_none()
        if version is None:
            typer.echo("Нет версии документа (не извлечён)", err=True)
            raise typer.Exit(code=1)
        reports = reconcile_document_version(db, version.id)
        if not reports:
            typer.echo("Нет табличных данных для сверки (not_applicable)")
            return
        for report in reports:
            typer.echo(f"table_id={report.table_id} sheet={report.sheet_name}")
            for col in report.columns:
                typer.echo(
                    f"  column={col.column_index} status={col.status} "
                    f"source_rows={col.source_rows} parsed_rows={col.parsed_rows} "
                    f"sum_of_parsed_values={col.sum_of_parsed_values} declared_total={col.declared_total}"
                )
    finally:
        db.close()


@app.command("detect-document-financial-fields")
def detect_document_financial_fields_cmd(document_id: int = typer.Option(..., "--document-id")) -> None:
    """Продолжение Этапа G4, раздел 9: канонические финансовые поля по
    заголовкам таблиц документа — детерминированно, без LLM."""
    from app.db.models.document import DocumentVersion
    from app.services.documents.financial_fields import detect_financial_fields

    db = SessionLocal()
    try:
        document = db.get(Document, document_id)
        if document is None:
            typer.echo(f"Документ {document_id} не найден", err=True)
            raise typer.Exit(code=1)
        version = db.execute(
            select(DocumentVersion).where(DocumentVersion.document_id == document_id)
        ).scalar_one_or_none()
        if version is None:
            typer.echo("Нет версии документа (не извлечён)", err=True)
            raise typer.Exit(code=1)
        reports = detect_financial_fields(db, version.id)
        if not reports:
            typer.echo("Канонические финансовые поля не распознаны (заголовки не совпали)")
            return
        for report in reports:
            typer.echo(f"table_id={report.table_id} sheet={report.sheet_name}")
            for col in report.columns:
                typer.echo(f"  column={col.column_index} header={col.header_text!r} -> {col.canonical_field}")
    finally:
        db.close()


@app.command("canonical-backfill")
def canonical_backfill_cmd(
    batch_size: int = typer.Option(200, "--batch-size"),
    max_batches: int | None = typer.Option(None, "--max-batches", help="Ограничить число батчей (для теста)"),
    source_ids: str | None = typer.Option(
        None, "--source-ids",
        help="GATE D.3: пересчитать только эти источники (через запятую). "
        "Позволяет обновить финансовые источники после расширения маппинга, "
        "не прогоняя все ~44 тыс. задач и не создавая нагрузку, конкурирующую "
        "с документным backlog.",
    ),
) -> None:
    """Этап G5, раздел 25: batch-wise canonical backfill — task_facts/
    financial_facts/data_quality_facts/counterparties/legal_entities/
    departments из уже синхронизированных задач."""
    from app.core.config import get_settings
    from app.services.canonical.backfill import backfill_canonical_fully

    configure_logging()
    settings = get_settings()
    db = SessionLocal()
    try:
        parsed_source_ids = (
            [int(part) for part in source_ids.split(",") if part.strip()] if source_ids else None
        )
        result = backfill_canonical_fully(
            db, batch_size=batch_size, settings=settings, max_batches=max_batches,
            source_ids=parsed_source_ids,
        )
        typer.echo(
            f"scanned={result.tasks_scanned} mapped={result.tasks_mapped} "
            f"failed={result.tasks_failed} last_task_id={result.last_task_id}"
        )
    finally:
        db.close()


@app.command("audit-catalog-mappings")
def audit_catalog_mappings_cmd() -> None:
    """Раздел G5B/2, пункт 9: сводка catalog_field_mappings по review_status
    — без sample_values (пункт 10: "не выводи PII в обычный terminal report")."""
    from app.services.canonical.catalog_mappings import audit_catalog_mappings

    db = SessionLocal()
    try:
        rows = audit_catalog_mappings(db)
        by_status: dict[str, int] = {}
        for row in rows:
            by_status[row["review_status"]] = by_status.get(row["review_status"], 0) + 1
        typer.echo(f"всего mappings: {len(rows)}")
        for status, count in sorted(by_status.items()):
            typer.echo(f"  {status}: {count}")
        for row in rows:
            typer.echo(
                f"  id={row['id']} source_id={row['source_id']} field_id={row['pyrus_field_id']} "
                f"entity={row['canonical_entity']} status={row['review_status']} "
                f"occurrences={row['occurrences']} headers={row['headers']}"
            )
    finally:
        db.close()


@app.command("list-mapping-reviews")
def list_mapping_reviews_cmd(
    status: str = typer.Option("pending_review", "--status", help="verified|probable|ambiguous|incorrect|pending_review"),
) -> None:
    """Раздел G5B/2, пункт 9: список mappings определённого статуса с
    sample_values — инструмент для доверенного оператора, принимающего
    решение о canonical_value_column (в отличие от audit-catalog-mappings)."""
    from app.services.canonical.catalog_mappings import list_mapping_reviews

    db = SessionLocal()
    try:
        mappings = list_mapping_reviews(db, status=status)
        if not mappings:
            typer.echo(f"нет mappings со статусом {status}")
            return
        for m in mappings:
            typer.echo(
                f"id={m.id} source_id={m.source_id} field_id={m.pyrus_field_id} "
                f"entity={m.canonical_entity} occurrences={m.occurrences}\n"
                f"  headers={m.headers}\n"
                f"  sample_values={m.sample_values}\n"
                f"  текущая колонка={m.canonical_value_column}"
            )
    finally:
        db.close()


@app.command("approve-mapping")
def approve_mapping_cmd(
    mapping_id: int = typer.Argument(...),
    column: int = typer.Option(..., "--column", help="Индекс колонки в headers/values, содержащей верное значение"),
    reviewed_by: str = typer.Option(..., "--reviewed-by"),
    comment: str | None = typer.Option(None, "--comment"),
) -> None:
    """Раздел G5B/2, пункт 9: подтвердить mapping как verified — значение
    из этой колонки теперь допустимо в подтверждённых витринах. Раздел
    G5C/22: сразу пересчитывает ТОЛЬКО задачи затронутого source_id
    (incremental update, не полный backfill)."""
    from app.services.canonical.backfill import backfill_canonical_for_source
    from app.services.canonical.catalog_mappings import MappingReviewError, approve_mapping

    db = SessionLocal()
    try:
        try:
            mapping = approve_mapping(
                db, mapping_id=mapping_id, canonical_value_column=column, reviewed_by=reviewed_by, comment=comment
            )
        except MappingReviewError as exc:
            typer.echo(f"ошибка: {exc}")
            raise typer.Exit(code=1) from exc
        db.commit()
        typer.echo(f"mapping {mapping.id} -> verified, column={column}")
        result = backfill_canonical_for_source(db, source_id=mapping.source_id)
        typer.echo(
            f"incremental update source_id={mapping.source_id}: "
            f"scanned={result.tasks_scanned} mapped={result.tasks_mapped} failed={result.tasks_failed}"
        )
    finally:
        db.close()


@app.command("reject-mapping")
def reject_mapping_cmd(
    mapping_id: int = typer.Argument(...),
    status: str = typer.Option(..., "--status", help="ambiguous|incorrect|probable"),
    reviewed_by: str = typer.Option(..., "--reviewed-by"),
    comment: str | None = typer.Option(None, "--comment"),
) -> None:
    """Раздел G5B/2, пункт 9: отклонить mapping (ambiguous/incorrect) или
    понизить до probable (используется с предупреждением, не в финансовых
    подтверждённых объединениях). Раздел G5C/22: incremental update только
    для затронутого source_id."""
    from app.services.canonical.backfill import backfill_canonical_for_source
    from app.services.canonical.catalog_mappings import MappingReviewError, reject_mapping

    db = SessionLocal()
    try:
        try:
            mapping = reject_mapping(db, mapping_id=mapping_id, status=status, reviewed_by=reviewed_by, comment=comment)
        except MappingReviewError as exc:
            typer.echo(f"ошибка: {exc}")
            raise typer.Exit(code=1) from exc
        db.commit()
        typer.echo(f"mapping {mapping.id} -> {status}")
        result = backfill_canonical_for_source(db, source_id=mapping.source_id)
        typer.echo(
            f"incremental update source_id={mapping.source_id}: "
            f"scanned={result.tasks_scanned} mapped={result.tasks_mapped} failed={result.tasks_failed}"
        )
    finally:
        db.close()


@app.command("audit-financial-tables")
def audit_financial_tables_cmd() -> None:
    """Раздел G5-финал/7-8: read-only аудит обработанных финансовых
    document_tables — группирует по table_signature, определяет header row
    эвристически, создаёт/обновляет financial_table_mappings (pending_review
    по умолчанию). НЕ выводит финансовые значения — только заголовки."""
    from app.services.canonical.financial_table_audit import audit_financial_tables

    db = SessionLocal()
    try:
        results = audit_financial_tables(db)
        db.commit()
        typer.echo(f"обработано table_signature групп: {len(results)}")
        for r in results:
            typer.echo(
                f"  id={r['mapping_id']} signature={r['table_signature']} source_id={r['source_id']} "
                f"table_count={r['table_count']} status={r['review_status']} "
                f"can_amount={r['can_determine_amount']} can_currency={r['can_determine_currency']} "
                f"headers={r['headers']}"
            )
    finally:
        db.close()


@app.command("approve-financial-table-mapping")
def approve_financial_table_mapping_cmd(
    mapping_id: int = typer.Argument(...),
    status: str = typer.Option(..., "--status", help="verified|probable|ambiguous|not_applicable|rejected"),
    amount_column: int | None = typer.Option(None, "--amount-column"),
    currency_column: int | None = typer.Option(None, "--currency-column"),
    counterparty_column: int | None = typer.Option(None, "--counterparty-column"),
    legal_entity_column: int | None = typer.Option(None, "--legal-entity-column"),
    document_number_column: int | None = typer.Option(None, "--document-number-column"),
    document_date_column: int | None = typer.Option(None, "--document-date-column"),
    reviewed_by: str = typer.Option(..., "--reviewed-by"),
    comment: str | None = typer.Option(None, "--comment"),
) -> None:
    """Раздел G5-финал/7: только verified-mapping допускается для confirmed
    financial facts (раздел 10). Ручное решение по колонкам — не эвристика."""
    from app.services.canonical.financial_table_mappings import (
        FinancialTableMappingError,
        review_financial_table_mapping,
    )

    db = SessionLocal()
    try:
        try:
            mapping = review_financial_table_mapping(
                db, mapping_id=mapping_id, status=status, reviewed_by=reviewed_by, comment=comment,
                amount_column=amount_column, currency_column=currency_column,
                counterparty_column=counterparty_column, legal_entity_column=legal_entity_column,
                document_number_column=document_number_column, document_date_column=document_date_column,
            )
        except FinancialTableMappingError as exc:
            typer.echo(f"ошибка: {exc}")
            raise typer.Exit(code=1) from exc
        db.commit()
        typer.echo(f"financial_table_mapping {mapping.id} -> {status}")
    finally:
        db.close()


@app.command("reconcile-financial-tables")
def reconcile_financial_tables_cmd() -> None:
    """Раздел G5-финал/9: controlled reconciliation для всех verified
    financial_table_mappings — coverage/parsed-rows/skipped-rows, БЕЗ
    финансовых значений в выводе (раздел 8)."""
    from app.services.canonical.financial_reconciliation import reconcile_all_verified_mappings

    db = SessionLocal()
    try:
        results = reconcile_all_verified_mappings(db)
        typer.echo(f"проверено verified mappings: {len(results)}")
        for r in results:
            typer.echo(
                f"  mapping_id={r['mapping_id']} signature={r.get('table_signature')} "
                f"tables={r.get('tables_checked')} source_rows={r.get('source_rows')} "
                f"parsed_rows={r.get('parsed_rows')} skipped={r.get('skipped_rows')} "
                f"invalid_numeric={r.get('invalid_numeric_cells')} unknown_currency={r.get('unknown_currency_count')} "
                f"coverage={r.get('coverage')} status={r['reconciliation_status']}"
            )
    finally:
        db.close()


@app.command("recompute-stale-conflicts")
def recompute_stale_conflicts_cmd() -> None:
    """Раздел G5C/3: одноразовая пересборка counterparty.match_status после
    пересмотра conflict-логики (alias вместо conflict для одного лишь
    расхождения названия) — печатает old vs new counts."""
    from app.services.canonical.counterparty_matching import recompute_stale_conflicts

    db = SessionLocal()
    try:
        result = recompute_stale_conflicts(db)
        db.commit()
        typer.echo(
            f"was_conflict={result['was_conflict']} reverted={result['reverted']} "
            f"kept_conflict={result['kept_conflict']}"
        )
    finally:
        db.close()


@app.command("resolve-counterparty-conflict")
def resolve_counterparty_conflict_cmd(
    counterparty_id: int = typer.Argument(...),
    resolution: str = typer.Option(..., "--resolution", help="exact|probable|ambiguous|conflict"),
    reviewed_by: str = typer.Option(..., "--reviewed-by"),
    comment: str | None = typer.Option(None, "--comment"),
) -> None:
    """Раздел G5C/3: ручное решение по конкретному контрагенту — единственный
    способ понизить статус с conflict (автоматика этого не делает)."""
    from app.services.canonical.counterparty_matching import (
        CounterpartyReviewError,
        resolve_counterparty_conflict,
    )

    db = SessionLocal()
    try:
        try:
            cp = resolve_counterparty_conflict(
                db, counterparty_id=counterparty_id, resolution=resolution,
                reviewed_by=reviewed_by, comment=comment,
            )
        except CounterpartyReviewError as exc:
            typer.echo(f"ошибка: {exc}")
            raise typer.Exit(code=1) from exc
        db.commit()
        typer.echo(f"counterparty {cp.id} -> {resolution}")
    finally:
        db.close()


@app.command("backfill-task-status")
def backfill_task_status_cmd(
    dry_run: bool = typer.Option(False, "--dry-run"),
    batch_size: int = typer.Option(500, "--batch-size"),
) -> None:
    """Раздел G3B-7: заполняет close_date/due_date для уже синхронизированных
    задач (баг — close_date раньше всегда записывался как None). Для
    confidential+ задач источник — расшифровка encrypted_raw_payload."""
    from app.core.config import get_settings
    from app.services import task_status

    configure_logging()
    settings = get_settings()
    db = SessionLocal()
    try:
        mode_prefix = "[dry-run] " if dry_run else ""
        total = task_status.backfill_task_status_fully(
            db, batch_size=batch_size, dry_run=dry_run, settings=settings
        )
        typer.echo(
            f"{mode_prefix}scanned={total.tasks_scanned} updated={total.tasks_updated} "
            f"unchanged={total.tasks_unchanged} decrypt_failed={total.tasks_decrypt_failed}"
        )
    finally:
        db.close()


@app.command("backfill-comment-event-detail")
def backfill_comment_event_detail_cmd(
    dry_run: bool = typer.Option(False, "--dry-run"),
    batch_size: int = typer.Option(200, "--batch-size"),
) -> None:
    """GATE C, раздел 5: заполняет event_detail (approval_choice/
    reassigned_to) для уже синхронизированных approval/reassignment
    комментариев — раньше значение терялось, сохранялась только
    классификация event_type. Для источников, требующих safe storage —
    расшифровка encrypted_raw_payload задачи."""
    from app.core.config import get_settings
    from app.services import comment_backfill

    configure_logging()
    settings = get_settings()
    db = SessionLocal()
    try:
        mode_prefix = "[dry-run] " if dry_run else ""
        result = comment_backfill.backfill_comment_event_detail_fully(
            db, batch_size=batch_size, dry_run=dry_run, settings=settings
        )
        typer.echo(
            f"{mode_prefix}tasks_scanned={result.tasks_scanned} "
            f"comments_updated={result.comments_updated} "
            f"tasks_decrypt_failed={result.tasks_decrypt_failed}"
        )
    finally:
        db.close()


@app.command("backfill-comment-event-type")
def backfill_comment_event_type_cmd(
    dry_run: bool = typer.Option(False, "--dry-run"),
    batch_size: int = typer.Option(200, "--batch-size"),
) -> None:
    """GATE D.2, раздел 7: переклассифицирует уже засинхронизированные
    comment/system_event строки, у которых реальный raw payload содержит
    action=reopened/finished или reset_to_step — живым тестом (задача
    7000000001) подтверждено, что такие события раньше маскировались под
    обычный комментарий/системное событие (текст объяснения от бота при
    возврате на этап побеждал по приоритету структурный сигнал)."""
    from app.core.config import get_settings
    from app.services import comment_backfill

    configure_logging()
    settings = get_settings()
    db = SessionLocal()
    try:
        mode_prefix = "[dry-run] " if dry_run else ""
        result = comment_backfill.backfill_comment_event_type_fully(
            db, batch_size=batch_size, dry_run=dry_run, settings=settings
        )
        typer.echo(
            f"{mode_prefix}tasks_scanned={result.tasks_scanned} "
            f"comments_updated={result.comments_updated} "
            f"tasks_decrypt_failed={result.tasks_decrypt_failed}"
        )
    finally:
        db.close()


@app.command("audit-source-activity")
def audit_source_activity_cmd(
    apply_changes: bool = typer.Option(
        False, "--apply", help="Включить доказанно активные источники в метрики"
    ),
    only_source_ids: str | None = typer.Option(
        None, "--only-source-ids",
        help="Применить только к этим source_id (через запятую). Включение "
        "источника меняет KPI всей компании, поэтому массовое авто-включение "
        "остаётся решением владельца.",
    ),
) -> None:
    """Аудит переданного проекта external reporting system, раздел 6: актуальность источника
    определяется активностью, а не названием.

    Переданный SQL (30_plan_platezhey_pyrus.sql) прямо предупреждает, что
    форма 700001 «НЕ ИСПОЛЬЗОВАТЬ! Oплата счетов test category» — основной
    массив платежей и «форма ЖИВАЯ несмотря на название»."""
    from app.services import source_activity

    configure_logging()
    db = SessionLocal()
    try:
        parsed = (
            {int(p) for p in only_source_ids.split(",") if p.strip()}
            if only_source_ids else None
        )
        misclassified = source_activity.apply_activity_based_inclusion(
            db, dry_run=not apply_changes, only_source_ids=parsed
        )
        prefix = "" if apply_changes else "[dry-run] "
        typer.echo(f"{prefix}Исключены из метрик вопреки активности: {len(misclassified)}")
        for a in misclassified:
            flag = "название заявляет неактуальность" if a.name_claims_deprecated else "прочее"
            typer.echo(
                f"  form_id={a.pyrus_source_id} tasks={a.task_count} active_90d={a.active_90d} "
                f"last={a.last_activity:%Y-%m-%d} [{flag}] {a.name[:45]}"
            )
    finally:
        db.close()


@app.command("detect-field-mappings")
def detect_field_mappings_cmd(
    source_id: int | None = typer.Option(None, "--source-id"),
    all_approved: bool = typer.Option(False, "--all-approved"),
) -> None:
    """Раздел G3B-6: детерминированное определение канонических финансовых
    полей по реальному шаблону формы (GET /forms/{id}). Без OpenAI."""
    import asyncio as _asyncio

    from app.clients.pyrus import PyrusClient
    from app.db.enums import SourceGovernanceStatus
    from app.services.field_mapping import detect_field_mappings, persist_field_mappings

    if source_id is None and not all_approved:
        typer.echo("Нужен --source-id или --all-approved", err=True)
        raise typer.Exit(code=1)

    db = SessionLocal()
    try:
        if source_id is not None:
            source = db.get(PyrusSource, source_id)
            if source is None:
                typer.echo(f"Источник id={source_id} не найден", err=True)
                raise typer.Exit(code=1)
            sources = [source]
        else:
            sources = list(
                db.execute(
                    select(PyrusSource)
                    .where(PyrusSource.governance_status == SourceGovernanceStatus.APPROVED_ACTIVE)
                    .order_by(PyrusSource.id)
                ).scalars().all()
            )

        async def _run() -> None:
            async with PyrusClient() as client:
                for source in sources:
                    try:
                        template = await client.get_form(int(source.pyrus_source_id))
                    except Exception as exc:  # noqa: BLE001 - раздел 13: одна ошибка не должна останавливать батч
                        typer.echo(f"source_id={source.id}: ОШИБКА получения шаблона — {exc}", err=True)
                        continue
                    try:
                        mappings = detect_field_mappings(template)
                        saved = persist_field_mappings(db, source.id, mappings)
                    except Exception as exc:  # noqa: BLE001 - раздел 13: одна ошибка (напр. StringDataRightTruncation) не должна останавливать батч
                        db.rollback()
                        typer.echo(f"source_id={source.id}: ОШИБКА сохранения mappings — {exc}", err=True)
                        continue
                    fields_str = ", ".join(sorted({m.canonical_field for m in mappings}))
                    typer.echo(f"source_id={source.id} ({source.name}): mappings={saved} [{fields_str}]")

        _asyncio.run(_run())
    finally:
        db.close()


@app.command("preview-inbox")
def preview_inbox_cmd() -> None:
    """Раздел G3B-9: read-only preview GET /inbox (максимум 5 задач). Не
    сохраняет ничего в БД, не является постоянной синхронизацией."""
    import asyncio as _asyncio

    from app.clients.pyrus import PyrusClient
    from app.services.inbox import preview_inbox

    configure_logging()
    db = SessionLocal()

    async def _run() -> None:
        async with PyrusClient() as client:
            result = await preview_inbox(db, client)
            typer.echo(f"Всего задач в inbox (первая страница): {result.total_returned}")
            for item in result.items:
                typer.echo(
                    f"  pyrus_task_id={item.pyrus_task_id} "
                    f"last_modified={item.last_modified_date} "
                    f"already_synced_via_form={item.already_synced_via_form}"
                )

    try:
        _asyncio.run(_run())
    finally:
        db.close()


@app.command("backup-import-status")
def backup_import_status_cmd(
    import_dir: str = typer.Option("/app/import/backup", "--import-dir"),
    dry_run: bool = typer.Option(True, "--dry-run/--no-dry-run"),
) -> None:
    """Раздел G3B-13: обнаружение файлов Pyrus Sync Backup в защищённом
    каталоге + определение типа файла. НЕ разбирает содержимое — реальный
    формат зависит от выгрузки и должен быть подтверждён до импорта."""
    import datetime as _dt
    import pathlib

    from app.db.models.audit import AuditLog
    from app.services.backup_importer import discover_backup_files

    report = discover_backup_files(pathlib.Path(import_dir))
    db = SessionLocal()
    try:
        db.add(
            AuditLog(
                actor="cli", action="backup_import_dry_run", entity_type="backup_import",
                entity_id=None,
                details_json={"dir_exists": report.dir_exists, "file_count": len(report.files)},
                created_at=_dt.datetime.now(tz=_dt.UTC),
            )
        )
        db.commit()
    finally:
        db.close()

    if not report.dir_exists:
        typer.echo(f"Каталог {import_dir} не смонтирован/не существует.")
        raise typer.Exit(code=1)
    if not report.files:
        typer.echo(f"ordinary_tasks_coverage=incomplete: каталог {import_dir} пуст — файл backup ещё не предоставлен.")
        return
    for f in report.files:
        typer.echo(
            f"  {f.path}: size={f.size_bytes} kind={f.detected_kind} "
            f"is_valid_zip={f.is_valid_zip}"
        )
    if dry_run:
        typer.echo(
            "[dry-run] Формат содержимого не разбирается — раздел G3B-13 "
            "запрещает парсер без реального образца. Обнаружение файла != готовность к импорту."
        )


@app.command("backfill-document-access-policy")
def backfill_document_access_policy_cmd(
    dry_run: bool = typer.Option(False, "--dry-run"),
    batch_size: int = typer.Option(500, "--batch-size"),
) -> None:
    """GATE D, раздел 4: назначает access_policy (business/secret_excluded)
    всем документам, у которых он ещё NULL — раньше это поле оставалось
    NULL бессрочно (см. app/integrations/mcp_v2/tools.py), 0 документов
    было видно ни в одном инструменте, включая owner_full."""
    from app.services.documents.access_classification import classify_document_access_policy

    configure_logging()
    db = SessionLocal()
    try:
        total_business = total_excluded = 0
        after_id = 0
        while True:
            rows = db.execute(
                select(Document)
                .where(Document.id > after_id, Document.access_policy.is_(None))
                .order_by(Document.id)
                .limit(batch_size)
            ).scalars().all()
            if not rows:
                break
            for doc in rows:
                policy = classify_document_access_policy(doc.filename, doc.mime_type_declared)
                if not dry_run:
                    doc.access_policy = policy
                if policy == "business":
                    total_business += 1
                else:
                    total_excluded += 1
            after_id = rows[-1].id
            if not dry_run:
                db.commit()
            if len(rows) < batch_size:
                break
        mode_prefix = "[dry-run] " if dry_run else ""
        typer.echo(f"{mode_prefix}business={total_business} secret_excluded={total_excluded}")
    finally:
        db.close()


@app.command("backfill-knowledge-article-visibility")
def backfill_knowledge_article_visibility_cmd(dry_run: bool = typer.Option(False, "--dry-run")) -> None:
    """GATE D, раздел 4/12: открывает document_chat_visible=True для статей
    базы знаний без признаков секретов в тексте (раздел 25 Этапа G4:
    оставался False для всех статей в ожидании ручной проверки, которая
    так и не состоялась). Использует ту же regex-детекцию, что и
    defense-in-depth перед отправкой в OpenAI (app.services.redaction)."""
    from app.db.models.document import KnowledgeArticle
    from app.services.redaction import scan_for_leaks

    configure_logging()
    db = SessionLocal()
    try:
        articles = db.execute(
            select(KnowledgeArticle).where(KnowledgeArticle.document_chat_visible.is_(False))
        ).scalars().all()
        opened = blocked = 0
        for article in articles:
            findings = scan_for_leaks(article.body_markdown or "")
            if findings:
                blocked += 1
                typer.echo(f"article_id={article.id} ({article.title!r}): findings={findings} — оставлено скрытым")
                continue
            if not dry_run:
                article.document_chat_visible = True
            opened += 1
        if not dry_run:
            db.commit()
        mode_prefix = "[dry-run] " if dry_run else ""
        typer.echo(f"{mode_prefix}opened={opened} blocked_by_leak_scan={blocked}")
    finally:
        db.close()


@app.command("document-inventory")
def document_inventory_cmd(
    report_path: str = typer.Option("/tmp/stage_g4_document_inventory.json", "--report-path"),
) -> None:
    """Раздел G4A: metadata-only инвентаризация вложений по уже
    синхронизированным задачам (34 375). Не обращается к Pyrus API — только
    normalized_payload/расшифровка encrypted_raw_payload. Имена файлов НЕ
    выводятся в терминал (раздел 4: "не выводи имена файлов... если они
    содержат PII") — только в JSON-отчёт на диск."""
    import json as _json

    from app.core.config import get_settings
    from app.db.models.source import PyrusSource
    from app.db.models.task import PyrusTask, PyrusTaskSource
    from app.services import crypto
    from app.services.documents.inventory import (
        declared_mime_from_filename,
        discover_files_in_task_payload,
        has_suspicious_extension,
    )

    settings = get_settings()
    db = SessionLocal()
    try:
        sources = {s.id: s for s in db.execute(select(PyrusSource)).scalars().all()}
        source_by_task: dict[int, int] = {}
        for task_id, source_id in db.execute(select(PyrusTaskSource.task_id, PyrusTaskSource.source_id)).all():
            source_by_task.setdefault(task_id, source_id)

        tasks_with_files = 0
        total_files = 0
        total_size = 0
        by_source: dict[int, dict] = {}
        by_extension: dict[str, int] = {}
        by_sensitivity: dict[str, int] = {}
        no_mime = 0
        suspicious = 0
        decrypt_failed = 0
        seen_ids: dict[int, int] = {}  # pyrus_file_id -> count (duplicate detection across tasks)
        all_files: list[dict] = []

        tasks = db.execute(select(PyrusTask)).scalars().all()
        for task in tasks:
            source_id = source_by_task.get(task.id)
            source = sources.get(source_id) if source_id else None
            sensitivity = source.sensitivity.value if source else "unknown"

            if task.encrypted_raw_payload is not None:
                try:
                    full_task = crypto.decrypt_payload(task.encrypted_raw_payload, settings)
                except crypto.EncryptionKeyError:
                    decrypt_failed += 1
                    continue
            else:
                full_task = task.normalized_payload or {}

            files = discover_files_in_task_payload(full_task)
            if not files:
                continue
            tasks_with_files += 1
            for f in files:
                total_files += 1
                total_size += f.size_bytes or 0
                by_sensitivity[sensitivity] = by_sensitivity.get(sensitivity, 0) + 1
                seen_ids[f.pyrus_file_id] = seen_ids.get(f.pyrus_file_id, 0) + 1

                ext = ("." + f.filename.rsplit(".", 1)[-1].lower()) if f.filename and "." in f.filename else "none"
                by_extension[ext] = by_extension.get(ext, 0) + 1

                if declared_mime_from_filename(f.filename) is None:
                    no_mime += 1
                if has_suspicious_extension(f.filename):
                    suspicious += 1

                src_bucket = by_source.setdefault(
                    source_id or 0, {"name": source.name if source else "?", "count": 0, "size": 0}
                )
                src_bucket["count"] += 1
                src_bucket["size"] += f.size_bytes or 0

                all_files.append(
                    {
                        "pyrus_file_id": f.pyrus_file_id, "filename": f.filename,
                        "size_bytes": f.size_bytes, "md5": f.md5, "pyrus_version": f.pyrus_version,
                        "location": f.location, "field_id": f.field_id, "field_name": f.field_name,
                        "comment_id": f.comment_id, "task_id": task.pyrus_task_id,
                        "source_id": source_id, "sensitivity": sensitivity,
                    }
                )

        duplicate_ids = {fid: cnt for fid, cnt in seen_ids.items() if cnt > 1}

        report = {
            "tasks_with_files": tasks_with_files,
            "total_files": total_files,
            "total_size_bytes": total_size,
            "by_source": by_source,
            "by_extension": by_extension,
            "by_sensitivity": by_sensitivity,
            "files_without_declared_mime": no_mime,
            "files_with_suspicious_extension": suspicious,
            "duplicate_pyrus_file_ids": len(duplicate_ids),
            "decrypt_failed": decrypt_failed,
            "files": all_files,
        }
        with open(report_path, "w", encoding="utf-8") as fh:
            _json.dump(report, fh, ensure_ascii=False, indent=2, default=str)

        typer.echo(f"tasks_with_files={tasks_with_files} total_files={total_files} total_size_bytes={total_size}")
        typer.echo(f"by_extension={by_extension}")
        typer.echo(f"by_sensitivity={by_sensitivity}")
        typer.echo(
            f"no_mime={no_mime} suspicious_extension={suspicious} "
            f"duplicate_file_ids={len(duplicate_ids)} decrypt_failed={decrypt_failed}"
        )
        typer.echo(f"Полный отчёт (включая имена файлов): {report_path}")
    finally:
        db.close()


@app.command("show-mcp-resource-uri")
def show_mcp_resource_uri_cmd() -> None:
    """Раздел 11 Этапа G6.3: безопасно показывает ТОЛЬКО настроенный
    canonical resource URI (AUTH0_AUDIENCE/AUTH0_RESOURCE_URI) — без
    runtime key/client secret/любых Auth0-credentials. Не выдумывает
    значение — если не настроено, явно об этом сообщает."""
    from app.core.config import get_settings

    settings = get_settings()
    resource = settings.auth0_audience or settings.auth0_resource_uri
    if not resource:
        typer.echo("AUTH0_AUDIENCE/AUTH0_RESOURCE_URI не настроены.")
        typer.echo(
            "Раздел 11: canonical resource URI определяется ПОСЛЕ создания Tunnel v2 "
            "(его фактический OpenAI-hosted MCP endpoint), не выдумывается заранее."
        )
        raise typer.Exit(code=1)
    for forbidden, reason in (
        ("localhost", "localhost запрещён для production audience (раздел 11)"),
        ("192.168.", "приватный IP запрещён для production audience (раздел 11)"),
    ):
        if forbidden in resource:
            typer.echo(f"ПРЕДУПРЕЖДЕНИЕ: {reason}: {resource}")
    typer.echo(f"canonical_resource_uri={resource}")
    typer.echo(f"auth0_provider={settings.auth_provider}")
    typer.echo(f"auth0_domain={settings.auth0_domain or '(не настроен)'}")


@app.command("create-user-invite")
def create_user_invite_cmd(
    email: str = typer.Option(..., "--email"),
    provider: str = typer.Option("auth0", "--provider"),
    role: str = typer.Option(..., "--role", help="Любая роль кроме 'owner' (запрещено)"),
    user_type: str = typer.Option("external", "--user-type", help="internal|external"),
    allowed_domain: list[str] = typer.Option([], "--allowed-domain", help="Повторяемый флаг, имя домена/витрины"),  # noqa: B008
    allowed_source: list[int] = typer.Option([], "--allowed-source", help="Повторяемый флаг, pyrus_source_id"),  # noqa: B008
    allowed_tool: list[str] = typer.Option([], "--allowed-tool", help="Повторяемый флаг, имя MCP v2 tool"),  # noqa: B008
    document_access_level: str = typer.Option("none", "--document-access-level", help="none|policy_only"),
    financial_access_level: str = typer.Option("none", "--financial-access-level", help="none|role_gated"),
    expires_at: str | None = typer.Option(
        None, "--expires-at",
        help="ISO 8601, например 2026-12-31T00:00:00+00:00. Обязателен для --user-type=external; "
             "опущен = 'без срока', допустимо только для --user-type=internal.",
    ),
    created_by: str = typer.Option(..., "--created-by"),
) -> None:
    """Раздел 7 Этапа G6.3 + Этап G6.6A раздел 3/12: единственный
    поддерживаемый способ создать доступ (внутренний или внешний) — без
    прямого SQL. Пустые --allowed-domain/--allowed-source/--allowed-tool
    означают default deny (не 'без ограничений') — раздел 4."""
    from app.services.auth.invites import InviteError, create_invite

    expires_at_dt: datetime.datetime | None = None
    if expires_at is not None:
        try:
            expires_at_dt = datetime.datetime.fromisoformat(expires_at)
        except ValueError as exc:
            typer.echo(f"ошибка: некорректный --expires-at: {exc}")
            raise typer.Exit(code=1) from exc

    db = SessionLocal()
    try:
        try:
            invite = create_invite(
                db, email=email, provider=provider, role=role, user_type=user_type,
                allowed_domains=allowed_domain, allowed_sources=allowed_source, allowed_tools=allowed_tool,
                document_access_level=document_access_level, financial_access_level=financial_access_level,
                expires_at=expires_at_dt, created_by=created_by,
            )
        except InviteError as exc:
            typer.echo(f"ошибка: {exc}")
            raise typer.Exit(code=1) from exc
        db.commit()
        typer.echo(
            f"invite {invite.id} создан: email={invite.expected_email} role={invite.assigned_role} "
            f"status={invite.status} expires_at={invite.expires_at.isoformat() if invite.expires_at else 'без срока'} "
            f"allowed_domains={invite.allowed_domains} allowed_sources={invite.allowed_sources} "
            f"allowed_tools={invite.allowed_tools}"
        )
    finally:
        db.close()


@app.command("list-user-invites")
def list_user_invites_cmd(
    status: str | None = typer.Option(None, "--status", help="pending|active|expired|revoked|rejected"),
) -> None:
    from app.services.auth.invites import list_invites

    db = SessionLocal()
    try:
        invites = list_invites(db, status=status)
        if not invites:
            typer.echo("приглашений не найдено")
            return
        for inv in invites:
            typer.echo(
                f"id={inv.id} email={inv.expected_email} role={inv.assigned_role} status={inv.status} "
                f"expires_at={inv.expires_at.isoformat() if inv.expires_at else 'без срока'} accepted_identity_id={inv.accepted_identity_id}"
            )
    finally:
        db.close()


@app.command("show-user-invite")
def show_user_invite_cmd(invite_id: int = typer.Argument(...)) -> None:
    from app.services.auth.invites import get_invite

    db = SessionLocal()
    try:
        invite = get_invite(db, invite_id)
        if invite is None:
            typer.echo(f"invite {invite_id} не найден")
            raise typer.Exit(code=1)
        typer.echo(f"id={invite.id}")
        typer.echo(f"email={invite.expected_email}")
        typer.echo(f"provider={invite.expected_provider}")
        typer.echo(f"role={invite.assigned_role}")
        typer.echo(f"status={invite.status}")
        typer.echo(f"allowed_domains={invite.allowed_domains}")
        typer.echo(f"allowed_sources={invite.allowed_sources}")
        typer.echo(f"allowed_tools={invite.allowed_tools}")
        typer.echo(f"document_access_level={invite.document_access_level}")
        typer.echo(f"financial_access_level={invite.financial_access_level}")
        typer.echo(f"expires_at={invite.expires_at.isoformat() if invite.expires_at else 'без срока'}")
        typer.echo(f"created_by={invite.created_by}")
        typer.echo(f"created_at={invite.created_at.isoformat()}")
        typer.echo(f"accepted_identity_id={invite.accepted_identity_id}")
        typer.echo(f"accepted_at={invite.accepted_at.isoformat() if invite.accepted_at else None}")
        typer.echo(f"revoked_at={invite.revoked_at.isoformat() if invite.revoked_at else None}")
    finally:
        db.close()


@app.command("revoke-user-invite")
def revoke_user_invite_cmd(
    invite_id: int = typer.Argument(...),
    revoked_by: str = typer.Option(..., "--revoked-by"),
) -> None:
    from app.services.auth.invites import InviteError, revoke_invite

    db = SessionLocal()
    try:
        try:
            invite = revoke_invite(db, invite_id, revoked_by=revoked_by)
        except InviteError as exc:
            typer.echo(f"ошибка: {exc}")
            raise typer.Exit(code=1) from exc
        db.commit()
        typer.echo(f"invite {invite.id} -> revoked (by {revoked_by})")
    finally:
        db.close()


@app.command("expire-user-invites")
def expire_user_invites_cmd() -> None:
    """Раздел 7: разовая/периодическая зачистка pending-приглашений с
    истёкшим expires_at -> status=expired."""
    from app.services.auth.invites import expire_stale_invites

    db = SessionLocal()
    try:
        count = expire_stale_invites(db)
        db.commit()
        typer.echo(f"истёкших приглашений помечено: {count}")
    finally:
        db.close()


@app.command("create-integration-key")
def create_integration_key_cmd(
    name: str = typer.Option(..., "--name"),
    role: str = typer.Option(..., "--role"),
    preset: str | None = typer.Option(None, "--preset", help="Имя пресета из app/web/access_catalog.py (owner_full_read_only, general_director, ...) — заполняет domains/sources/tools/access-levels, флаги ниже дополняют/переопределяют"),
    service_principal: str = typer.Option(..., "--service-principal"),
    description: str | None = typer.Option(None, "--description"),
    allowed_domain: list[str] = typer.Option([], "--allowed-domain"),  # noqa: B008
    allowed_source: list[int] = typer.Option([], "--allowed-source"),  # noqa: B008
    allowed_tool: list[str] = typer.Option([], "--allowed-tool"),  # noqa: B008
    financial_access_level: str | None = typer.Option(None, "--financial-access-level", help="none|role_gated"),
    document_access_level: str | None = typer.Option(None, "--document-access-level", help="none|policy_only"),
    allow_restricted: bool = typer.Option(False, "--allow-restricted"),
    allow_highly_restricted: bool = typer.Option(False, "--allow-highly-restricted"),
    expires_at: str | None = typer.Option(None, "--expires-at", help="ISO 8601, пусто = без срока"),
    created_by: str = typer.Option(..., "--created-by"),
    save_to_file: str | None = typer.Option(None, "--save-to-file", help="Путь для сохранения полного ключа (владелец текущий пользователь, права 600) — доп. к единственному выводу в stdout"),
) -> None:
    """Раздел 4/5 Этапа G6.7: единственный поддерживаемый способ создать
    integration_api_key — без прямого SQL. Полный ключ показывается ЗДЕСЬ
    один раз, повторно получить нельзя (только rotate — новый ключ)."""
    import os
    import stat

    from app.services.auth.api_keys import ApiKeyError, create_api_key
    from app.web.access_catalog import preset_by_key, resolve_preset_tools

    domains: list[str] = list(allowed_domain)
    sources: list[int | str] = list(allowed_source)
    tools: list[str] = list(allowed_tool)
    fin_level, doc_level = financial_access_level, document_access_level
    restricted, highly_restricted = allow_restricted, allow_highly_restricted

    if preset:
        p = preset_by_key(preset)
        if p is None:
            typer.echo(f"ошибка: неизвестный preset {preset!r}")
            raise typer.Exit(code=1)
        role = role or p.role
        if not domains:
            domains = ["ALL"] if p.use_all_approved_domains else list(p.domain_names or [])
        if not sources and p.use_all_approved_domains:
            # Раздел 6: preset'ы с use_all_approved_domains=True (owner_full_
            # read_only, general_director, ...) подразумевают доступ ко ВСЕМ
            # текущим approved-источникам, не только доменам — раньше здесь
            # не было ветки вообще, allowed_sources оставался [] (deny all),
            # найдено живым тестом (available_source_count=0 у только что
            # созданного owner_full ключа).
            sources = ["ALL"]
        if not tools:
            tools = resolve_preset_tools(p)
        if fin_level is None:
            fin_level = p.financial_access_level
        if doc_level is None:
            doc_level = p.document_access_level
        restricted = restricted or p.allow_restricted
        highly_restricted = highly_restricted or p.allow_highly_restricted

    fin_level = fin_level or "none"
    doc_level = doc_level or "none"

    expires_at_dt = None
    if expires_at:
        try:
            expires_at_dt = datetime.datetime.fromisoformat(expires_at)
        except ValueError as exc:
            typer.echo(f"ошибка: некорректный --expires-at: {exc}")
            raise typer.Exit(code=1) from exc

    db = SessionLocal()
    try:
        try:
            row, full_key = create_api_key(
                db, name=name, role=role, service_principal=service_principal, created_by=created_by,
                description=description, allowed_domains=domains, allowed_sources=sources,
                allowed_tools=tools, financial_access_level=fin_level, document_access_level=doc_level,
                allow_restricted=restricted, allow_highly_restricted=highly_restricted,
                expires_at=expires_at_dt,
            )
        except ApiKeyError as exc:
            typer.echo(f"ошибка: {exc}")
            raise typer.Exit(code=1) from exc
        db.commit()

        typer.echo(f"ключ создан: id={row.id} prefix={row.key_prefix} role={row.role} status={row.status}")
        typer.echo(f"ПОЛНЫЙ КЛЮЧ (показывается один раз, сохраните сейчас):\n{full_key}")

        if save_to_file:
            directory = os.path.dirname(save_to_file)
            if directory:
                os.makedirs(directory, mode=0o700, exist_ok=True)
            with open(save_to_file, "w", encoding="utf-8") as f:
                f.write(full_key + "\n")
            os.chmod(save_to_file, stat.S_IRUSR | stat.S_IWUSR)  # 600
            typer.echo(f"также сохранён в {save_to_file} (600) — удалите файл после успешного подключения ChatGPT")
    finally:
        db.close()


@app.command("list-integration-keys")
def list_integration_keys_cmd(
    status: str | None = typer.Option(None, "--status", help="active|disabled|expired|revoked"),
) -> None:
    from app.services.auth.api_keys import list_api_keys

    db = SessionLocal()
    try:
        rows = list_api_keys(db, status=status)
        if not rows:
            typer.echo("ключей не найдено")
            return
        for r in rows:
            typer.echo(
                f"id={r.id} prefix={r.key_prefix} name={r.name!r} role={r.role} status={r.status} "
                f"service_principal={r.service_principal} expires_at={r.expires_at.isoformat() if r.expires_at else 'без срока'} "
                f"last_used_at={r.last_used_at.isoformat() if r.last_used_at else 'никогда'}"
            )
    finally:
        db.close()


@app.command("show-integration-key")
def show_integration_key_cmd(key_id: int = typer.Argument(...)) -> None:
    from app.services.auth.api_keys import get_api_key

    db = SessionLocal()
    try:
        row = get_api_key(db, key_id)
        if row is None:
            typer.echo(f"ключ {key_id} не найден")
            raise typer.Exit(code=1)
        typer.echo(f"id={row.id}")
        typer.echo(f"prefix={row.key_prefix}")
        typer.echo(f"name={row.name}")
        typer.echo(f"description={row.description}")
        typer.echo(f"service_principal={row.service_principal}")
        typer.echo(f"role={row.role}")
        typer.echo(f"status={row.status}")
        typer.echo(f"allowed_domains={row.allowed_domains}")
        typer.echo(f"allowed_sources={row.allowed_sources}")
        typer.echo(f"allowed_tools={row.allowed_tools}")
        typer.echo(f"financial_access_level={row.financial_access_level}")
        typer.echo(f"document_access_level={row.document_access_level}")
        typer.echo(f"allow_restricted={row.allow_restricted}")
        typer.echo(f"allow_highly_restricted={row.allow_highly_restricted}")
        typer.echo(f"created_by={row.created_by}")
        typer.echo(f"created_at={row.created_at.isoformat()}")
        typer.echo(f"expires_at={row.expires_at.isoformat() if row.expires_at else 'без срока'}")
        typer.echo(f"last_used_at={row.last_used_at.isoformat() if row.last_used_at else 'никогда'}")
        typer.echo(f"revoked_at={row.revoked_at.isoformat() if row.revoked_at else None}")
        typer.echo(f"rotation_parent_id={row.rotation_parent_id}")
    finally:
        db.close()


@app.command("revoke-integration-key")
def revoke_integration_key_cmd(
    key_id: int = typer.Argument(...),
    revoked_by: str = typer.Option(..., "--revoked-by"),
) -> None:
    from app.services.auth.api_keys import ApiKeyError, revoke_api_key

    db = SessionLocal()
    try:
        try:
            revoke_api_key(db, key_id, revoked_by=revoked_by)
        except ApiKeyError as exc:
            typer.echo(f"ошибка: {exc}")
            raise typer.Exit(code=1) from exc
        db.commit()
        typer.echo(f"ключ {key_id} отозван")
    finally:
        db.close()


@app.command("rotate-integration-key")
def rotate_integration_key_cmd(
    key_id: int = typer.Argument(...),
    rotated_by: str = typer.Option(..., "--rotated-by"),
    save_to_file: str | None = typer.Option(None, "--save-to-file"),
) -> None:
    import os
    import stat

    from app.services.auth.api_keys import ApiKeyError, rotate_api_key

    db = SessionLocal()
    try:
        try:
            new_row, full_key = rotate_api_key(db, key_id, rotated_by=rotated_by)
        except ApiKeyError as exc:
            typer.echo(f"ошибка: {exc}")
            raise typer.Exit(code=1) from exc
        db.commit()
        typer.echo(f"старый ключ {key_id} отозван, новый ключ id={new_row.id} prefix={new_row.key_prefix}")
        typer.echo(f"ПОЛНЫЙ КЛЮЧ (показывается один раз, сохраните сейчас):\n{full_key}")
        if save_to_file:
            directory = os.path.dirname(save_to_file)
            if directory:
                os.makedirs(directory, mode=0o700, exist_ok=True)
            with open(save_to_file, "w", encoding="utf-8") as f:
                f.write(full_key + "\n")
            os.chmod(save_to_file, stat.S_IRUSR | stat.S_IWUSR)
            typer.echo(f"также сохранён в {save_to_file} (600)")
    finally:
        db.close()


@app.command("test-integration-key")
def test_integration_key_cmd(
    key: str = typer.Option(..., "--key", help="Полный ключ для проверки (не сохраняется, только валидация)"),
) -> None:
    """Раздел 5: локальная проверка ключа без реального HTTP-запроса к
    MCP v2 — та же verify_api_key(), что использует middleware."""
    from app.services.auth.api_keys import verify_api_key

    db = SessionLocal()
    try:
        row = verify_api_key(db, key)
        if row is None:
            typer.echo("НЕДЕЙСТВИТЕЛЕН: ключ не найден, отозван, истёк или hash не совпадает")
            raise typer.Exit(code=1)
        typer.echo(
            f"ДЕЙСТВИТЕЛЕН: id={row.id} name={row.name!r} role={row.role} "
            f"service_principal={row.service_principal} status={row.status}"
        )
    finally:
        db.close()


@app.command("generate-field-allowlist")
def generate_field_allowlist_cmd(
    source_id: int | None = typer.Option(None, "--source-id"),
    all_sources: bool = typer.Option(False, "--all", help="Все источники без существующей записи в allowlist"),
    force: bool = typer.Option(False, "--force", help="Перегенерировать даже уже существующие записи"),
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Раздел "AI-профили по доменам" / GATE F: автогенерация
    config/field_allowlist.yaml по типу поля (см.
    app/services/analysis/field_allowlist_generator.py — обоснование
    правил в module docstring). Никогда не перезаписывает существующую
    запись без --force (сохраняет вручную проверенные записи)."""
    import asyncio as _asyncio

    import yaml

    from app.clients.pyrus import PyrusClient
    from app.services.analysis.field_allowlist_generator import generate_entry

    if source_id is None and not all_sources:
        typer.echo("Нужен --source-id или --all", err=True)
        raise typer.Exit(code=1)

    config_path = _FIELD_ALLOWLIST_PATH
    existing: dict = {}
    if config_path.exists():
        with config_path.open(encoding="utf-8") as f:
            existing = yaml.safe_load(f) or {}

    db = SessionLocal()
    try:
        if source_id is not None:
            source = db.get(PyrusSource, source_id)
            if source is None:
                typer.echo(f"Источник id={source_id} не найден", err=True)
                raise typer.Exit(code=1)
            sources = [source]
        else:
            sources = list(db.execute(select(PyrusSource).order_by(PyrusSource.id)).scalars().all())
            if not force:
                sources = [s for s in sources if s.pyrus_source_id not in existing]

        generated: dict[str, dict] = {}

        async def _run() -> None:
            async with PyrusClient() as client:
                for source in sources:
                    if not force and source.pyrus_source_id in existing:
                        typer.echo(f"source_id={source.id}: уже есть запись, пропущено (используйте --force)")
                        continue
                    try:
                        template = await client.get_form(int(source.pyrus_source_id))
                    except Exception as exc:  # noqa: BLE001 - раздел 13: одна ошибка не должна останавливать батч
                        typer.echo(f"source_id={source.id}: ОШИБКА получения шаблона — {exc}", err=True)
                        continue
                    entry = generate_entry(template)
                    generated[source.pyrus_source_id] = entry
                    typer.echo(
                        f"source_id={source.id} ({source.name}): "
                        f"allowed={len(entry['allowed_form_fields'])} excluded={len(entry['excluded_form_fields'])}"
                    )

        _asyncio.run(_run())

        if dry_run:
            typer.echo(f"[dry-run] сгенерировано записей: {len(generated)}, файл не изменён")
            return

        if not generated:
            typer.echo("Нечего записывать (0 новых записей).")
            return

        existing.update(generated)
        with config_path.open("w", encoding="utf-8") as f:
            yaml.safe_dump(existing, f, allow_unicode=True, sort_keys=True, default_flow_style=False)
        typer.echo(f"Записано в {config_path}: {len(generated)} новых/обновлённых записей, всего {len(existing)}.")
    finally:
        db.close()


# --- GATE E.4D.1D, раздел 12: хранилище исправлений ------------------------
#
# Записывается ТОЛЬКО отсюда. Через коннектор исправление завести нельзя:
# иначе внешняя модель смогла бы задним числом переписать историю
# собственных ошибок, и хранилище перестало бы быть свидетельством.


@app.command("analysis-corrections-seed")
def analysis_corrections_seed() -> None:
    """Завести три обязательных исправления по реальным инцидентам."""
    from app.services.owner_analytics import corrections

    db = SessionLocal()
    try:
        result = corrections.seed_mandatory_fixtures(db)
        db.commit()
        typer.echo(f"fixtures_total={result['fixtures_total']}")
        typer.echo(f"fixtures_created={len(result['fixtures_created'])}")
        for cid in result["fixtures_created"]:
            typer.echo(f"  + {cid}")
    finally:
        db.close()


@app.command("analysis-corrections-list")
def analysis_corrections_list(
    limit: int = typer.Option(50, "--limit", help="Сколько записей показать"),
) -> None:
    """Показать разобранные ошибки: было, стало, почему, каким тестом закрыто."""
    from app.services.owner_analytics import corrections

    db = SessionLocal()
    try:
        rows = corrections.list_corrections(db, limit=limit)
        if not rows:
            typer.echo("Исправлений нет.")
            return
        for row in rows:
            typer.echo(f"--- {row['correction_id']} ({row['created_at']})")
            typer.echo(f"    было : [{row['original_claim_class']}] {row['original_claim']}")
            typer.echo(f"    стало: [{row['corrected_claim_class']}] {row['corrected_claim']}")
            typer.echo(f"    причина: {row['root_cause']}")
            typer.echo(f"    тест: {row['regression_test_id'] or 'НЕ ЗАКРЫТО ТЕСТОМ'}")
    finally:
        db.close()


@app.command("analysis-corrections-add")
def analysis_corrections_add(
    original: str = typer.Option(..., "--original", help="Неверное утверждение"),
    corrected: str = typer.Option(..., "--corrected", help="Верное утверждение"),
    root_cause: str = typer.Option(..., "--root-cause", help="Почему ошибка стала возможна"),
    original_class: str = typer.Option(None, "--original-class", help="Класс неверного утверждения"),
    corrected_class: str = typer.Option(None, "--corrected-class", help="Класс верного утверждения"),
    question: str = typer.Option(None, "--question", help="Вопрос, на который отвечали"),
    analysis_run_id: str = typer.Option(None, "--run-id", help="Прогон анализа"),
    regression_test_id: str = typer.Option(None, "--test", help="Тест, закрывающий причину"),
    created_by: str = typer.Option("cli", "--by", help="Кто зафиксировал"),
) -> None:
    """Зафиксировать разобранную ошибку."""
    from app.services.owner_analytics import corrections

    if not regression_test_id:
        typer.echo(
            "ПРЕДУПРЕЖДЕНИЕ: без --test запись остаётся обещанием, а не "
            "защитой — та же причина вернётся в другой формулировке.",
            err=True,
        )
    db = SessionLocal()
    try:
        row = corrections.record_correction(
            db, created_by=created_by, original_claim=original,
            corrected_claim=corrected, root_cause=root_cause,
            original_claim_class=original_class,
            corrected_claim_class=corrected_class, question=question,
            analysis_run_id=analysis_run_id,
            regression_test_id=regression_test_id, provenance="cli",
        )
        db.commit()
        typer.echo(f"correction_id={row.correction_id}")
    finally:
        db.close()


@app.command("analysis-corrections-coverage")
def analysis_corrections_coverage() -> None:
    """Доля исправлений, закрытых регрессионным тестом."""
    from app.services.owner_analytics import corrections

    db = SessionLocal()
    try:
        result = corrections.coverage(db)
        for key in ("corrections_total", "with_regression_test",
                    "without_regression_test", "coverage_percent"):
            typer.echo(f"{key}={result[key]}")
        missing = sorted(set(result["mandatory_fixture_ids"])
                         - set(result["mandatory_present"]))
        typer.echo(f"mandatory_missing={missing or 'нет'}")
        if missing:
            raise typer.Exit(code=1)
    finally:
        db.close()


@app.command("backfill-task-author")
def backfill_task_author_cmd(
    batch: int = typer.Option(500, "--batch"),
    limit: int | None = typer.Option(None, "--limit"),
) -> None:
    """Заполняет author_id/author_name у задач, где автор доступен только
    внутри зашифрованного сырого payload.

    Дешёвую половину (открытый normalized_payload) уже сделала миграция
    b7e2f91a4c05 одним UPDATE. Здесь остаётся дорогая: расшифровать
    payload и достать автора. Идёт партиями с коммитом на каждую — урок
    прошлого инцидента: одна длинная транзакция на 47 тысяч строк
    блокировала живую синхронизацию до дедлока.
    """
    from sqlalchemy import select

    from app.db.models.task import PyrusTask
    from app.services import crypto

    configure_logging()
    db = SessionLocal()
    done = failed = 0
    try:
        while True:
            q = (
                select(PyrusTask)
                .where(PyrusTask.author_id.is_(None))
                .where(PyrusTask.encrypted_raw_payload.is_not(None))
                .limit(batch)
            )
            rows = db.execute(q).scalars().all()
            if not rows:
                break
            for task in rows:
                blob = task.encrypted_raw_payload
                if blob is None:
                    # Выборка уже отфильтрована по is_not(None), но mypy об
                    # этом не знает, а молча падать на None здесь нельзя.
                    task.author_id = 0
                    failed += 1
                    continue
                try:
                    raw = crypto.decrypt_payload(blob)
                except Exception:
                    failed += 1
                    # Помечаем нулём, иначе следующая партия возьмёт те же
                    # строки и цикл никогда не кончится.
                    task.author_id = 0
                    continue
                payload = raw.get("task") or raw
                author = payload.get("author") or {}
                raw_author_id = author.get("id")
                try:
                    task.author_id = int(raw_author_id) if raw_author_id else 0
                except (TypeError, ValueError):
                    task.author_id = 0
                name = (
                    f"{author.get('last_name', '') or ''} "
                    f"{author.get('first_name', '') or ''}"
                ).strip()
                task.author_name = name or author.get("email") or None
                if task.author_id:
                    done += 1
                else:
                    failed += 1
            db.commit()
            typer.echo(f"  обработано: {done}, без автора: {failed}")
            if limit is not None and done + failed >= limit:
                break
        typer.echo(f"ИТОГО заполнено: {done}, без автора: {failed}")
    finally:
        db.close()


@app.command("rediscover-documents")
def rediscover_documents_cmd(
    source_id: int | None = typer.Option(None, "--source-id", help="пусто = все формы"),
    batch: int = typer.Option(300, "--batch"),
) -> None:
    """Повторное обнаружение вложений по УЖЕ сохранённым payload задач.

    Обращений к Pyrus API не делает. Нужен после c9d31f6a2b48: прежние
    версии файлов лежали в comments[].field_updates[], куда дискавери
    не заглядывал, а root_id/version не сохранялись вовсе.

    Партиями с коммитом на каждую — у крупных форм десятки тысяч задач,
    и одна транзакция на всё блокировала бы живую синхронизацию.
    """
    from app.core.config import get_settings
    from app.services.documents import discovery_sync as _ds

    configure_logging()
    settings = get_settings()
    db = SessionLocal()
    try:
        sources = (
            [db.get(PyrusSource, source_id)]
            if source_id
            else db.execute(
                select(PyrusSource).where(PyrusSource.source_type == "FORM")
            ).scalars().all()
        )
        sources = [s for s in sources if s is not None]
        grand_tasks = grand_created = 0
        for src in sources:
            offset = 0
            created = scanned = 0
            while True:
                tasks = db.execute(
                    select(PyrusTask)
                    .join(PyrusTaskSource, PyrusTaskSource.task_id == PyrusTask.id)
                    .where(PyrusTaskSource.source_id == src.id)
                    .order_by(PyrusTask.id)
                    .offset(offset)
                    .limit(batch)
                ).scalars().all()
                if not tasks:
                    break
                for task in tasks:
                    try:
                        created += _ds.sync_documents_for_task(db, task, src, settings)
                    except Exception as exc:  # одна задача не валит проход
                        typer.echo(f"    задача {task.pyrus_task_id}: {type(exc).__name__}", err=True)
                        db.rollback()
                scanned += len(tasks)
                db.commit()
                offset += batch
            grand_tasks += scanned
            grand_created += created
            if created:
                typer.echo(f"  {src.name[:44]:44} задач={scanned:6} новых файлов={created}")
        typer.echo(f"ИТОГО задач просмотрено={grand_tasks} новых версий найдено={grand_created}")
    finally:
        db.close()


def main() -> None:
    app()


if __name__ == "__main__":
    main()
