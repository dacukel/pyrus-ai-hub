# Дизайн синхронизации

## Два режима

- **Incremental** быстро забирает новые и изменённые задачи вокруг watermark.
- **Reconciliation** с cursor и pagination периодически проходит всю разрешённую
  область и сравнивает Pyrus с Hub.

Один режим не заменяет другой: быстрый режим нужен для свежести, полный проход
нужен для обнаружения пропусков.

## Надёжность

- cursor сохраняется в `sync_runs` и sweep tables;
- retry/backoff применяются к временным ошибкам Pyrus;
- постоянные ошибки получают error/dead-letter state;
- повторный запуск использует идемпотентные upsert и не создаёт дубли;
- старые задачи не голодают из-за фиксированного окна последних N записей;
- сбой одного source/task/document не останавливает остальные;
- `get_sync_coverage` показывает pending, failed, unsupported, throughput и ETA.

## Изменение кода после установки

После изменения sync pipeline сначала запускайте unit/integration tests, затем
делайте deploy и повторную проверку `get_connection_info` и
`get_sync_coverage`. Production Pyrus остаётся read-only.
