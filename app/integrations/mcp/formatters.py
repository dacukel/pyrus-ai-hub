"""Общие форматтеры для MCP tools: канонический URL задачи, текст покрытия/
ограничений (раздел 17 мастер-промпта Этапа F), безопасный plain-text
сниппет (без HTML — вывод идёт в ChatGPT, не в браузер)."""

import html
import re

from app.core.config import Settings

_LIMITATION_NOTE = (
    "Результат ограничен разрешёнными и синхронизированными источниками "
    "текущей установки."
)


def task_canonical_url(settings: Settings, pyrus_task_id: int) -> str:
    """Внутренняя карточка Web UI — единственный подтверждённый URL
    (см. раздел 14 мастер-промпта: "не придумывай URL Pyrus, если его формат
    не подтверждён"). Доступна пользователю внутри LAN."""
    base = settings.app_base_url.rstrip("/")
    return f"{base}/tasks/{pyrus_task_id}"


def coverage_completeness_note(total: int, analyzed: int) -> str:
    return (
        f"{_LIMITATION_NOTE} Всего синхронизировано задач: {total}, "
        f"из них с предварительным ИИ-анализом: {analyzed}."
    )


_TAG_RE = re.compile(r"<[^>]+>")


def plain_snippet(text: str | None, max_len: int = 240) -> str:
    """Источник — тот же html.escape()'нутый snippet_html, что и Web UI
    (см. app.services.search_query._render_snippet): убирает теги (<mark>)
    И раскодирует HTML-сущности (&quot; -> ") обратно в обычный текст —
    MCP отдаёт данные в ChatGPT (текстовый канал), а не HTML для браузера."""
    if not text:
        return ""
    stripped = _TAG_RE.sub("", text)
    unescaped = html.unescape(stripped)
    unescaped = " ".join(unescaped.split())
    if len(unescaped) > max_len:
        return unescaped[: max_len - 1].rstrip() + "…"
    return unescaped
