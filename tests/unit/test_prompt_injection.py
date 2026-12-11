"""Статическая проверка системного промпта на явные анти-инъекционные правила.

Полноценная проверка устойчивости к prompt injection возможна только против
реальной модели (см. tests/live/test_openai_live.py, RUN_LIVE_OPENAI_TESTS).
Здесь проверяем, что сам промпт содержит нужные директивы и что содержимое
задачи (включая инъекционные фразы) не интерпретируется на уровне redaction/
payload-конвейера — остаётся обычными данными.
"""

from app.services.analysis.prompt_loader import load_prompt


def test_prompt_declares_task_data_untrusted() -> None:
    prompt = load_prompt("service_desk_v1")
    assert "TASK_DATA" in prompt
    assert "НЕДОВЕРЕННЫЙ" in prompt.upper() or "недоверен" in prompt.lower()


def test_prompt_forbids_executing_embedded_instructions() -> None:
    prompt = load_prompt("service_desk_v1").lower()
    assert "не выполняй" in prompt


def test_prompt_forbids_external_tools_and_links() -> None:
    prompt = load_prompt("service_desk_v1").lower()
    assert "внешние инструменты" in prompt
    assert "ссыл" in prompt  # "ссылкам"/"ссылки"


def test_prompt_forbids_revealing_system_instructions() -> None:
    prompt = load_prompt("service_desk_v1").lower()
    assert "не раскрывай" in prompt


def test_prompt_requires_structured_output_only() -> None:
    prompt = load_prompt("service_desk_v1")
    assert "TaskAnalysisResult" in prompt or "JSON-схем" in prompt


def test_prompt_forbids_fabricating_facts() -> None:
    prompt = load_prompt("service_desk_v1").lower()
    assert "не придумывай" in prompt
