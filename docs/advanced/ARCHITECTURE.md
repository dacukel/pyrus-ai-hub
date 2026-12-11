# Архитектура

## Контур

```text
Pyrus API
  -> discovery and source governance
  -> historical/incremental sync with checkpoints
  -> PostgreSQL: tasks, raw payloads, snapshots, events, documents
  -> Celery queues: downloads, AV, extraction, OCR, indexing
  -> MCP v2: read-only task, document, analytics and coverage tools
  -> ChatGPT
```

PostgreSQL хранит проверяемые метаданные и provenance. Зашифрованные бинарные
файлы живут в отдельном Docker volume. Artifact gateway выдаёт временный
доступ к разрешённому оригиналу.

## Контуры обработки

### Синхронизация

Новые и изменённые задачи проходят incremental sync. Reconciliation периодически
обходит разрешённую область независимо от incremental cursor, чтобы старый
объект не оставался пропущенным бесконечно.

### История

Hub хранит snapshots и append-only события. Если Pyrus не сообщает прежнее
значение, событие маркируется `UNKNOWN_PRIOR_VALUE`. После первого наблюдения
последующие изменения сравниваются с сохранённым состоянием.

### Документы

Discovery нормализует вложения из полей, комментариев и historical
`field_updates`. Каждая увиденная версия сохраняет `file_id`, `root_id`, version,
checksum, provenance и статус обработки. Новая версия не удаляет старую.

## Принцип multi-tenant

В репозитории нет данных конкретного tenant. Источники, allowlist, sensitivity
и mappings появляются только после установки и решения администратора. Это
позволяет использовать один код для разных Pyrus accounts без копирования
чужих бизнес-правил.
