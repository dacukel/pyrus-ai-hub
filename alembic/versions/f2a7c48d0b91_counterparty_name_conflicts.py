"""GATE E.4D.1C.1: пометить склейки контрагентов по ИНН

Совпадение ИНН считалось достаточным для слияния, поэтому разные
организации молча оказывались в одной записи, а несовпадающее имя
становилось обычным алиасом. Живой замер: 18 записей контрагентов имеют
алиас без единого общего значимого слова с каноническим именем, и на них
приходится 1145 платежей.

Миграция ничего не расщепляет и не переклеивает: она только поднимает
match_status='conflict' и review_status='needs_review' там, где имена
разошлись, чтобы запись попала человеку на разбор. Решать, кто из двух
прав, автоматика не вправе — среди этих 18 есть и настоящее
переименование при сохранении одного идентификатора.

Логика слов продублирована здесь намеренно: миграция обязана давать один
и тот же результат независимо от будущих правок app-кода.

Revision ID: f2a7c48d0b91
Revises: e1f5a90c73b2
"""

import re

import sqlalchemy as sa
from alembic import op

revision = "f2a7c48d0b91"
down_revision = "e1f5a90c73b2"
branch_labels = None
depends_on = None

_GENERIC = frozenset({
    "ооо", "оао", "зао", "пао", "ао", "ип", "нао", "гбу", "мбу", "фгуп", "гуп",
    "муп", "чоп", "чоо", "тсж", "снт", "филиал", "общество", "компания",
    "предприятие", "учреждение", "россии", "рф", "москве", "москвы", "г",
})
_SPLIT = re.compile(r"[^0-9a-zA-Zа-яёА-ЯЁ]+")
_QUOTES = re.compile(r"[\"'«»]")


def _tokens(value):
    if not value:
        return frozenset()
    text = _QUOTES.sub(" ", str(value)).lower().replace("ё", "е")
    return frozenset(p for p in _SPLIT.split(text) if p and p not in _GENERIC and len(p) > 1)


def upgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(sa.text(
        """
        SELECT c.id, c.canonical_name, a.id AS alias_id, a.normalized_name
        FROM counterparties c
        JOIN counterparty_aliases a ON a.counterparty_id = c.id
        WHERE c.inn IS NOT NULL
        """
    )).mappings().all()

    conflicted, alias_ids = set(), []
    for r in rows:
        base, alias = _tokens(r["canonical_name"]), _tokens(r["normalized_name"])
        if base and alias and not (base & alias):
            conflicted.add(r["id"])
            alias_ids.append(r["alias_id"])

    if conflicted:
        conn.execute(
            sa.text("UPDATE counterparties SET match_status = 'conflict', "
                    "updated_at = now() WHERE id = ANY(:ids)"),
            {"ids": sorted(conflicted)},
        )
    if alias_ids:
        conn.execute(
            sa.text("UPDATE counterparty_aliases SET review_status = 'needs_review', "
                    "updated_at = now() WHERE id = ANY(:ids)"),
            {"ids": sorted(alias_ids)},
        )


def downgrade() -> None:
    # Обратный переход возвращает статусы к прежним значениям. Записи,
    # помеченные conflict вручную через resolve_counterparty_conflict(),
    # эта миграция не создавала и не трогает — их отличает review в
    # counterparty_aliases, поэтому откат ограничен needs_review.
    conn = op.get_bind()
    conn.execute(sa.text(
        """
        UPDATE counterparties SET match_status = 'exact', updated_at = now()
        WHERE match_status = 'conflict'
          AND id IN (SELECT counterparty_id FROM counterparty_aliases
                     WHERE review_status = 'needs_review')
        """
    ))
    conn.execute(sa.text(
        "UPDATE counterparty_aliases SET review_status = 'auto_detected', "
        "updated_at = now() WHERE review_status = 'needs_review'"
    ))
