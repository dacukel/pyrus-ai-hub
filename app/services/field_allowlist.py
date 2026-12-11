"""Загрузка белого списка полей формы (config/field_allowlist.yaml).

Форма без записи в конфиге не может быть проанализирована — это осознанное
ограничение (не включаем поля "потому что они есть").
"""

import functools
from pathlib import Path
from typing import Any

import yaml

from app.core.exceptions import AppError

_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "field_allowlist.yaml"


class FieldAllowlistNotFoundError(AppError):
    """Для этой формы не настроен field allowlist — анализ запрещён."""


@functools.lru_cache
def _load_config() -> dict[str, Any]:
    with _CONFIG_PATH.open(encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return data if isinstance(data, dict) else {}


def get_form_allowlist(form_id: int | None) -> dict[str, Any]:
    config = _load_config()
    entry = config.get(str(form_id)) if form_id is not None else None
    if entry is None:
        raise FieldAllowlistNotFoundError(
            f"Для формы id={form_id} не настроен field allowlist "
            f"(config/field_allowlist.yaml) — анализ запрещён без явного allowlist."
        )
    return entry
