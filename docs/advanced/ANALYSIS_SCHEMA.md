# Схема результата анализа (TaskAnalysisResult)

`app/schemas/analysis.py`. Единственный допустимый формат вывода OpenAI —
Structured Outputs, `additionalProperties: false` на всех объектах (Pydantic
`extra="forbid"`).

```json
{
  "schema_version": "1.0",
  "task_id": 123456,
  "summary": "...",
  "request_type": "incident",
  "service": null,
  "category": null,
  "priority": "normal",
  "status": "in_progress",
  "problem_statement": "...",
  "result": null,
  "root_cause": null,
  "blockers": [],
  "next_actions": [],
  "risk_flags": [],
  "data_quality": {
    "sufficient": true,
    "missing": [],
    "contradictions": []
  },
  "confidence": 0.9,
  "evidence": [
    {
      "source_type": "field",
      "source_id": "Проблема",
      "field_name": null,
      "reason": "...",
      "excerpt": "..."
    }
  ]
}
```

## Enum'ы

| Поле | Значения |
|---|---|
| `request_type` | `incident`, `service_request`, `change`, `consultation`, `approval`, `complaint`, `problem`, `other`, `unknown` |
| `priority` | `critical`, `high`, `normal`, `low`, `unknown` |
| `status` | `new`, `in_progress`, `waiting_requester`, `waiting_internal`, `waiting_external`, `resolved`, `closed`, `cancelled`, `unknown` |
| `risk_flags[]` | `personal_data`, `financial_data`, `legal_data`, `security_incident`, `deadline_risk`, `conflict`, `insufficient_access`, `none` |
| `evidence[].source_type` | `field`, `comment` |

## Authoritative task_id

`task_id` в результате **не является источником истины** — сервер всегда
привязывает результат к задаче по факту того, какую задачу отправили на
анализ (`AnalysisResult.task_id` = внутренний FK на `pyrus_tasks.id`,
известный ДО вызова OpenAI). Если модель вернула другой `task_id` —
`validate_result()` отклоняет весь результат (`validation_failed`), даже
если остальные поля выглядят правдоподобно.

## Валидация evidence (после ответа OpenAI, до сохранения)

`app/services/analysis/validation.py::validate_result()`:

1. `result.task_id == expected_pyrus_task_id` — иначе отклонить.
2. Для каждого `evidence`:
   - `source_type="field"` → `source_id` должен быть ключом в `payload["fields"]`.
   - `source_type="comment"` → `source_id` должен быть среди
     `payload["comments"][].comment_id`.
   - `excerpt` должен буквально встречаться во входном (redacted) payload.

Если любая проверка не прошла — результат **не сохраняется** как успешный;
job получает статус `validation_failed` (после одной попытки эскалации на
`escalation_model`, если исходная попытка тоже провалилась).

## Confidence и эскалация

`confidence` — субъективная оценка модели (0.0–1.0), используется для
маршрутизации, не как строгая вероятность. Порог —
`AnalysisProfile.confidence_threshold` (по умолчанию `0.70`,
`ANALYSIS_CONFIDENCE_THRESHOLD`). Если `confidence < threshold` **или**
локальная валидация не прошла — один повторный запрос к
`escalation_model`. Максимум одна эскалация на задачу (не бесконечная
цепочка).

## Идемпотентность и версии

Ключ анализа: `(task_id, last_modified_date, profile_version)` —
`UNIQUE` на `analysis_jobs`. При успешном сохранении нового
`AnalysisResult` все прочие результаты этой задачи помечаются
`is_stale=true` — история не удаляется, только помечается устаревшей.

## AnalysisProfile

`service_desk_v1` (`app/services/analysis/profiles.py`) — создаётся лениво
при первом использовании (`get_or_create_service_desk_profile`). Хранит:
`code`, `version`, `system_prompt` (полный текст, не только путь к файлу),
`schema_json` (JSON Schema `TaskAnalysisResult.model_json_schema()`),
`bulk_model`, `escalation_model`, `confidence_threshold`.

## Ручная оценка качества

```bash
docker compose exec api python -m app.cli rate-analysis \
  --result-id <id> --rating correct|partially_correct|incorrect [--comment "..."]
```

Сохраняется в `analysis_reviews` (не влияет на автоматические метрики —
только для ручного контроля качества по выборке).
