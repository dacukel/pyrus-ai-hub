"""Этап G5-финал, раздел 12 -> ПЕРЕСМОТРЕНО в аудите переданного проекта.

ИСТОРИЯ. Изначально здесь стоял триггер-предохранитель: живой аудит
2026-08-25 показал, что ни один из 28 тогдашних источников не имел
canonical-поля для объекта/площадки, и решение звучало как
sites_or_objects_status=not_applicable_for_current_sources. Тест намеренно
падал, если такое поле появится, чтобы решение пересмотрели, а не забыли.

ТРИГГЕР СРАБОТАЛ. При сверке с переданным проектом external reporting system выяснилось, что
его справочник tenant field reference содержит роль `objekt` («Объекты»), и
витрина плана платежей ею пользовалась. Поле добавлено как канонический
`site_object` (миграция c8b7000000001), а повторное открытие GATE B принесло
формы, где оно реально заполняется. Предпосылка исходного решения больше не
верна: объект/площадка теперь моделируются явно.

Тест сохранён, но проверяет новый инвариант: поля, похожие на объект,
должны маппиться ИМЕННО в site_object и не растекаться по чужим
каноническим полям. Регресс по-прежнему ловится — просто теперь он
означает другое."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.field_mapping import FieldMapping

_SITE_LIKE_KEYWORDS = ("объект", "площадк", "ресторан", "филиал", "магазин", "site", "location")

# Канонические поля, в которые «объектное» слово попадать допустимо.
# department/budget_item/cost_center — потому что реальные формы называют
# ЦФО и статьи расходов через объект, и это осознанно разные сущности.
_ALLOWED_FOR_SITE_LIKE = {"site_object", "department", "budget_item", "cost_center"}


def test_site_like_fields_map_to_site_object_not_elsewhere(db_session: Session) -> None:
    mappings = db_session.execute(select(FieldMapping)).scalars().all()
    site_like = [
        m for m in mappings
        if any(kw in (m.pyrus_field_name or "").lower() for kw in _SITE_LIKE_KEYWORDS)
    ]
    stray = [m for m in site_like if m.canonical_field not in _ALLOWED_FOR_SITE_LIKE]
    assert stray == [], (
        "Поля, похожие на объект/площадку, попали в неожиданные канонические поля: "
        f"{[(m.pyrus_field_name, m.canonical_field) for m in stray]}"
    )


def test_site_object_is_a_real_canonical_field_now() -> None:
    """Фиксирует сам факт пересмотра решения: если site_object исчезнет из
    движка маппинга, это станет регрессом относительно переданного проекта,
    где роль objekt реально использовалась."""
    from app.services.field_mapping import detect_field_mappings

    mappings = detect_field_mappings(
        {"fields": [{"id": 1, "type": "catalog", "name": "Объекты"}]}
    )
    assert mappings and mappings[0].canonical_field == "site_object"
