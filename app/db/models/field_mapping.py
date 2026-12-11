from sqlalchemy import ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin


class FieldMapping(Base, TimestampMixin):
    """Этап G3, раздел G3B-6: соответствие поля Pyrus каноническому
    финансовому полю. Только по реально существующим полям формы (раздел
    G3B-6: "не выдумывай отсутствующие значения") — заполняется по
    результатам аудита конкретного источника, не шаблоном."""

    __tablename__ = "field_mappings"
    __table_args__ = (
        UniqueConstraint("source_id", "pyrus_field_id", name="uq_field_mapping_source_field"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(
        ForeignKey("pyrus_sources.id", ondelete="CASCADE"), nullable=False, index=True
    )
    pyrus_field_id: Mapped[int] = mapped_column(Integer, nullable=False)
    # Text, не String(255): реальные Pyrus-формы используют длинные поля
    # ("checkmark" с текстом согласия/подтверждения вместо короткого
    # лейбла) — найдено живым крашем detect-field-mappings --all-approved
    # на 376-символьном названии (источник 19, текст согласия с СБ).
    pyrus_field_name: Mapped[str] = mapped_column(Text, nullable=False)
    pyrus_field_type: Mapped[str] = mapped_column(String(64), nullable=False)
    canonical_field: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    transformation: Mapped[str | None] = mapped_column(Text, nullable=True)
    validation_rule: Mapped[str | None] = mapped_column(Text, nullable=True)
    mapping_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    review_status: Mapped[str] = mapped_column(String(32), default="auto_detected", nullable=False)
    # GATE D: метаданные, которых нет в значении поля задачи — только в
    # шаблоне формы (GET /forms/{id}). catalog_ref_id — "id"-справочника
    # Pyrus для catalog-полей (field.info.catalog_id, напр. 700017 для
    # "Контрагент" источника 81); money_currency — валюта из
    # field.info.currency money-поля (напр. "Rub"), живым тестом
    # подтверждено на источнике 81 (2026-08-27) — опровергает более раннее
    # заявление "money-поля никогда не содержат метаданных валюты"
    # (то было проверено только на источнике 16, не на всём аккаунте).
    catalog_ref_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    money_currency: Mapped[str | None] = mapped_column(String(16), nullable=True)
