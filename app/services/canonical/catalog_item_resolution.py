"""GATE D: точное разрешение catalog-типизированного значения поля задачи в
уже синхронизированный PyrusCatalogItem (app/services/sync/catalogs.py) — по
item_id, а не по совпадению текста/названия. Живым тестом подтверждено
(2026-08-27): item_id глобально уникален по всем 13065 синхронизированным
строкам справочников (13065 строк = 13065 различных item_id), поэтому поиск
по item_id без уточнения catalog_id безопасен.

Отдельно от app/services/canonical/catalog_mappings.py (G5B, "какая колонка
de-normalized catalog-значения — текст") — этот модуль работает ПОСЛЕ него,
когда есть точный item_id: достаёт структурированные ИНН/КПП/ОГРН из
реальной строки справочника вместо текстового угадывания."""

import re
from typing import NamedTuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.catalog import PyrusCatalogItem

_INN_HEADER_RE = re.compile(r"инн|^inn$", re.IGNORECASE)
_KPP_HEADER_RE = re.compile(r"кпп|^kpp$", re.IGNORECASE)
_OGRN_HEADER_RE = re.compile(r"огрн|^ogrn$", re.IGNORECASE)
_NAME_HEADER_RE = re.compile(r"назван|наименован|^name$", re.IGNORECASE)


class ResolvedCatalogItem(NamedTuple):
    item: PyrusCatalogItem
    display_name: str | None
    inn: str | None
    kpp: str | None
    ogrn: str | None


def resolve_catalog_item(db: Session, raw_value: object) -> ResolvedCatalogItem | None:
    """raw_value — сырое значение catalog-поля задачи (см.
    app/services/canonical/parsing.py::value_to_text для формы). Возвращает
    None, если это не catalog-значение, item_id отсутствует, или элемент ещё
    не синхронизирован (sync-catalogs не запускался/каталог недоступен)."""
    if not isinstance(raw_value, dict):
        return None
    item_id = raw_value.get("item_id")
    if item_id is None:
        return None

    item = db.execute(
        select(PyrusCatalogItem).where(
            PyrusCatalogItem.pyrus_item_id == item_id, PyrusCatalogItem.removed_at.is_(None)
        )
    ).scalars().first()
    if item is None:
        return None

    headers = raw_value.get("headers")
    values: list = item.values if isinstance(item.values, list) else []
    if not isinstance(headers, list) or len(headers) != len(values):
        # Заголовки задачного значения устарели относительно текущей
        # синхронизации справочника (изменилась структура колонок) —
        # честно не сопоставляем колонки, просто возвращаем item без
        # разбора ИНН/КПП/ОГРН.
        return ResolvedCatalogItem(item=item, display_name=None, inn=None, kpp=None, ogrn=None)

    display_name = inn = kpp = ogrn = None
    for header, value in zip(headers, values, strict=False):
        if not isinstance(header, str) or not isinstance(value, str) or not value.strip():
            continue
        if inn is None and _INN_HEADER_RE.search(header):
            inn = value.strip()
        elif kpp is None and _KPP_HEADER_RE.search(header):
            kpp = value.strip()
        elif ogrn is None and _OGRN_HEADER_RE.search(header):
            ogrn = value.strip()
        elif display_name is None and _NAME_HEADER_RE.search(header):
            display_name = value.strip()

    return ResolvedCatalogItem(item=item, display_name=display_name, inn=inn, kpp=kpp, ogrn=ogrn)
