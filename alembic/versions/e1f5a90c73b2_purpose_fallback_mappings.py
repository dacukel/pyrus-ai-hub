"""GATE E.4D.1C.1: запасные маппинги назначения платежа

Форензика сверки с книгой владельца показала два источника, где Hub
терял назначение платежа при заполненных данных в Pyrus:

  источник 73 (форма 700009 «Согласование оплаты госпошлин»)
      Основное поле 18 «Назначение платежа» пусто в 288 задачах из 304,
      при этом поле 10 «Причина оплаты» заполнено во всех 304. Заводим
      поле 10 запасным: у него больший id маппинга, поэтому основное
      поле 18 продолжает выигрывать в тех 16 задачах, где оно заполнено
      (проверено: там значения различаются — 18 даёт формальную строку
      «Оплата за … по счету … Сумма …», 10 даёт причину человеком).

  источник 21 (форма 700003 «Оплата штрафов»)
      Маппинга назначения не было вовсе, а поле 2 «Нарушение» заполнено
      во всех 685 задачах. Именно из него старая книга брала колонку
      «Назначение»: VBA-ветка формы 700003 читает
      fields(2).value.choice_names(1).

review_status='confirmed', а не 'auto_detected': persist_field_mappings()
удаляет auto_detected-записи, не найденные повторной автодетекцией, и
эти два маппинга исчезли бы при следующей переразметке источника.

Revision ID: e1f5a90c73b2
Revises: d4b8c2f61a37
"""

import sqlalchemy as sa
from alembic import op

revision = "e1f5a90c73b2"
down_revision = "d4b8c2f61a37"
branch_labels = None
depends_on = None

# (source_id, pyrus_field_id, имя поля, тип поля)
_FALLBACKS = (
    (73, 10, "Причина оплаты", "text"),
    (21, 2, "Нарушение", "multiple_choice"),
)


def upgrade() -> None:
    conn = op.get_bind()
    for source_id, field_id, field_name, field_type in _FALLBACKS:
        # Источник может отсутствовать в чужой среде (тестовая БД, свежая
        # установка) — тогда вставлять нечего, а падать незачем.
        exists_source = conn.execute(
            sa.text("SELECT 1 FROM pyrus_sources WHERE id = :s"), {"s": source_id}
        ).first()
        if exists_source is None:
            continue
        conn.execute(
            sa.text(
                """
                INSERT INTO field_mappings (
                    source_id, pyrus_field_id, pyrus_field_name, pyrus_field_type,
                    canonical_field, mapping_version, review_status,
                    created_at, updated_at
                )
                SELECT :s, :f, :n, :t, 'payment_purpose', 1, 'confirmed',
                       now(), now()
                WHERE NOT EXISTS (
                    SELECT 1 FROM field_mappings
                    WHERE source_id = :s AND pyrus_field_id = :f
                )
                """
            ),
            {"s": source_id, "f": field_id, "n": field_name, "t": field_type},
        )


def downgrade() -> None:
    conn = op.get_bind()
    for source_id, field_id, _name, _type in _FALLBACKS:
        conn.execute(
            sa.text(
                """
                DELETE FROM field_mappings
                WHERE source_id = :s AND pyrus_field_id = :f
                  AND canonical_field = 'payment_purpose'
                  AND review_status = 'confirmed'
                """
            ),
            {"s": source_id, "f": field_id},
        )
