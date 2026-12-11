"""GATE E.4D.1D, разделы 3/4/12: хранилище владельческой аналитики.

ЗАЧЕМ ОТДЕЛЬНЫЕ ТАБЛИЦЫ. Существующие analysis_* хранят результат
LLM-разбора ОДНОЙ задачи. Здесь речь о другом: управленческий вопрос,
план его разбора, собранные доказательства и утверждения, каждое со своим
классом доказательности. Смешивать эти сущности нельзя — у них разный
срок жизни и разные читатели.

ПОЧЕМУ ВОСПРОИЗВОДИМОСТЬ ОБЯЗАТЕЛЬНА. Владелец принимает решения по
ответу. Через месяц у него будет право спросить, откуда взялась цифра, — и
ответ «модель так посчитала» не годится. Прогон хранит вопрос, план,
хэши запроса и набора задач, версии метрик и сборки: тот же прогон
воспроизводится по analysis_run_id.

ПОЧЕМУ ИСПРАВЛЕНИЯ ХРАНЯТСЯ ОТДЕЛЬНО. Ошибочный вывод уже был сделан и уже
повлиял на решение. Стереть его и заменить правильным — значит потерять
причину, по которой ошибка стала возможной. Correction хранит оба
утверждения, корневую причину и ссылку на регрессионный тест, который эту
причину закрывает.
"""

import datetime

from sqlalchemy import DateTime, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin


class AnalysisRun(Base, TimestampMixin):
    """Один управленческий вопрос и всё, что понадобилось для ответа."""

    __tablename__ = "owner_analysis_runs"
    __table_args__ = (
        Index("ix_owner_analysis_runs_created", "created_at"),
        Index("ix_owner_analysis_runs_status", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    analysis_run_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)

    question: Mapped[str] = mapped_column(Text, nullable=False)
    #: Хэш вопроса для аудита: сам вопрос может содержать имена людей.
    question_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    normalized_intent: Mapped[str | None] = mapped_column(String(64), nullable=True)
    interpretation_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    plan_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    requested_as_of: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    effective_as_of: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False)
    requested_period: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    effective_period: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    requested_scope: Mapped[str | None] = mapped_column(String(64), nullable=True)
    effective_scope: Mapped[str | None] = mapped_column(String(64), nullable=True)

    data_scope_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    toolset_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tool_schema_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    build_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    metric_versions: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    query_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    task_ids_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_ids: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    form_ids: Mapped[list | None] = mapped_column(JSONB, nullable=True)

    actor: Mapped[str | None] = mapped_column(String(128), nullable=True)
    api_key_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Раздел 20: аудит показывает не намерение плана, а произошедшее.
    #: Расхождение между «что собирались вызвать» и «что вызвали» —
    #: находка сама по себе, и увидеть её можно только храня оба.
    tools_called: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    artifacts: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ok")
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)


class QueryEvidenceManifest(Base, TimestampMixin):
    """Чем именно подкреплён ответ и чего в нём не хватает."""

    __tablename__ = "query_evidence_manifests"
    __table_args__ = (
        Index("ix_query_evidence_manifests_run", "analysis_run_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    manifest_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    analysis_run_id: Mapped[str] = mapped_column(String(64), nullable=False)

    question: Mapped[str | None] = mapped_column(Text, nullable=True)
    interpreted_intent: Mapped[str | None] = mapped_column(String(64), nullable=True)
    claim_risk_level: Mapped[str | None] = mapped_column(String(16), nullable=True)

    #: Полный слепок манифеста. Поля перечислены в разделе 4 задания и
    #: хранятся целиком: выборочное хранение сделало бы манифест
    #: непроверяемым ровно там, где он нужен.
    manifest_json: Mapped[dict] = mapped_column(JSONB, nullable=False)

    analysis_scope: Mapped[str | None] = mapped_column(String(32), nullable=True)
    coverage_percent: Mapped[float | None] = mapped_column(nullable=True)
    confidence: Mapped[str | None] = mapped_column(String(16), nullable=True)
    query_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    task_ids_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    provenance_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)


class AnalysisClaim(Base, TimestampMixin):
    """Одно утверждение с его классом доказательности."""

    __tablename__ = "owner_analysis_claims"
    __table_args__ = (
        Index("ix_owner_analysis_claims_run", "analysis_run_id"),
        Index("ix_owner_analysis_claims_status", "claim_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    claim_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    analysis_run_id: Mapped[str] = mapped_column(String(64), nullable=False)

    claim_text: Mapped[str] = mapped_column(Text, nullable=False)
    claim_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    claim_risk: Mapped[str] = mapped_column(String(16), nullable=False, default="LOW")
    claim_status: Mapped[str] = mapped_column(String(48), nullable=False)

    metric_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    metric_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    metric_unit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    metric_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    formula: Mapped[str | None] = mapped_column(Text, nullable=True)
    denominator: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[str | None] = mapped_column(String(16), nullable=True)

    evidence_manifest_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    limitations: Mapped[str | None] = mapped_column(Text, nullable=True)
    evidence_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)


class AnalysisCorrection(Base, TimestampMixin):
    """Ошибочный вывод, его причина и закрывающий регрессионный тест."""

    __tablename__ = "owner_analysis_corrections"
    __table_args__ = (
        Index("ix_owner_analysis_corrections_status", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    correction_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    analysis_run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    question: Mapped[str | None] = mapped_column(Text, nullable=True)
    original_claim: Mapped[str] = mapped_column(Text, nullable=False)
    original_claim_class: Mapped[str | None] = mapped_column(String(48), nullable=True)
    original_evidence_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    corrected_claim: Mapped[str] = mapped_column(Text, nullable=False)
    corrected_claim_class: Mapped[str | None] = mapped_column(String(48), nullable=True)
    new_evidence: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    affected_task_ids: Mapped[list | None] = mapped_column(JSONB, nullable=True)

    root_cause: Mapped[str] = mapped_column(Text, nullable=False)
    rule_version_before: Mapped[str | None] = mapped_column(String(64), nullable=True)
    rule_version_after: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: Ссылка на тест, который делает повтор этой ошибки невозможным.
    #: Исправление без такого теста — обещание, а не защита.
    regression_test_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="applied")
    provenance: Mapped[str | None] = mapped_column(Text, nullable=True)
