import datetime

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin
from app.db.enums import Sensitivity, SourceGovernanceStatus, SourceType


class PyrusSource(Base, TimestampMixin):
    __tablename__ = "pyrus_sources"
    __table_args__ = (
        UniqueConstraint("source_type", "pyrus_source_id", name="uq_source_type_pyrus_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source_type: Mapped[SourceType] = mapped_column(
        # length=16 явный — "inbox"(5) сейчас умещается в auto-sized
        # VARCHAR(6), но защитно расширяем (тот же класс бага, что
        # StringDataRightTruncation на sensitivity, Этап G2).
        Enum(SourceType, name="source_type", native_enum=False, length=16), nullable=False
    )
    pyrus_source_id: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    sensitivity: Mapped[Sensitivity] = mapped_column(
        # length=32 явно (не auto-sized по текущим членам enum) — иначе рост
        # enum (как HIGHLY_RESTRICTED на Этапе F) может снова разойтись с уже
        # созданной колонкой без миграции. Найдено live-тестом G2A
        # (StringDataRightTruncation на VARCHAR(12)).
        Enum(Sensitivity, name="sensitivity", native_enum=False, length=32),
        default=Sensitivity.INTERNAL,
        nullable=False,
    )
    analysis_profile_id: Mapped[int | None] = mapped_column(
        ForeignKey("analysis_profiles.id", ondelete="SET NULL"), nullable=True
    )
    include_comments: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    detail_mode: Mapped[str] = mapped_column(String(32), default="full", nullable=False)
    allow_batch: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    chat_visible: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    writeback_allowed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    config_json: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    structure_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_discovered_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # --- Этап G: source governance (раздел 6 мастер-промпта) ---
    # Осознанно НЕ добавлены здесь на этом подэтапе: business_process,
    # process_owner, document_policy, write_allowlist, retention_policy,
    # document_count — они относятся к инфраструктуре, которая ещё не
    # построена (документы — G4, write — G10). Добавление пустых колонок
    # под них сейчас было бы преждевременной абстракцией; будут добавлены
    # в своих миграциях вместе с соответствующей функциональностью.
    governance_status: Mapped[SourceGovernanceStatus] = mapped_column(
        Enum(SourceGovernanceStatus, name="source_governance_status", native_enum=False, length=32),
        default=SourceGovernanceStatus.DISCOVERED,
        nullable=False,
    )
    business_domain: Mapped[str | None] = mapped_column(String(128), nullable=True)
    task_count_cached: Mapped[int] = mapped_column(default=0, nullable=False)
    last_activity_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # --- Этап "Единый Hub 1.0", раздел 6: четыре независимых флага вместо
    # одного `enabled`. `enabled`/`governance_status` остаются как были
    # (управляют v1-видимостью и "канонична ли эта запись для метрик"),
    # но НЕ управляют больше сами по себе тем, что технически синхронизи-
    # руется (raw_sync_enabled), что видит owner_full (owner_access_enabled)
    # и что анализирует AI (ai_analysis_enabled) — раньше эти три вопроса
    # были неявно слиты в один governance/enabled гейт, что и не позволяло
    # владельцу получить "raw+owner доступ ко всему технически доступному,
    # метрики — только по каноничным" без нарушения governance-контроля.
    raw_sync_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    default_metrics_included: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    owner_access_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    ai_analysis_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    raw_sync_status: Mapped[str] = mapped_column(String(32), default="not_started", nullable=False)

    # --- Дедупликация/каноничность (раздел 5) ---
    is_current: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_test: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_archive: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    duplicate_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("pyrus_sources.id", ondelete="SET NULL"), nullable=True
    )
    superseded_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("pyrus_sources.id", ondelete="SET NULL"), nullable=True
    )
    exclusion_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
