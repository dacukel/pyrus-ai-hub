"""Типизированные модели известных структур ответов Pyrus API v4.

Поля основаны на официальной документации Pyrus и проверяются на входе.
Все модели используют extra="allow" — реальные ответы API почти наверняка
содержат больше полей, чем задокументировано; на Этапе B задача — не потерять
их при разборе, а не описать 100% контракта. Схема будет уточнена по итогам
live-теста.
"""

from typing import Any

from pydantic import BaseModel, ConfigDict


class PyrusAuthResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    access_token: str
    api_url: str
    files_url: str | None = None


class PyrusFormField(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int
    type: str
    name: str


class PyrusForm(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int
    name: str
    deleted_or_closed: bool | None = None
    fields: list[PyrusFormField] = []
    steps: dict[str, Any] | None = None


class PyrusFormsResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    forms: list[PyrusForm] = []


class PyrusList(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int
    name: str


class PyrusListsResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    lists: list[PyrusList] = []


class PyrusPerson(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int | None = None
    first_name: str | None = None
    last_name: str | None = None
    email: str | None = None


class PyrusComment(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int | None = None
    create_date: str | None = None
    author: PyrusPerson | None = None
    text: str | None = None


class PyrusTask(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int
    create_date: str | None = None
    last_modified_date: str | None = None
    close_date: str | None = None
    form_id: int | None = None
    current_step: int | None = None
    fields: list[dict[str, Any]] = []
    comments: list[PyrusComment] = []


class PyrusRegisterResponse(BaseModel):
    """Ответ GET /forms/{id}/register. Возможности пагинации зависят от API."""

    model_config = ConfigDict(extra="allow")

    tasks: list[dict[str, Any]] = []
    has_more: bool | None = None


class PyrusListTasksResponse(BaseModel):
    """Ответ GET /lists/{id}/tasks. Подтверждена пагинация через has_more (без cursor/offset)."""

    model_config = ConfigDict(extra="allow")

    tasks: list[dict[str, Any]] = []
    has_more: bool | None = None
