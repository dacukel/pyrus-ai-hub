# Операторский быстрый старт

Перед подключением ChatGPT подготовьте Tunnel ID и отдельный Restricted
Runtime API key с правами `Tunnels Read + Use`: [пошаговая инструкция с
иллюстрациями](../OPENAI_TUNNEL_SETUP_RU.md).

## 1. Проверить сервисы

```bash
docker compose ps
curl -fsS http://127.0.0.1:8080/healthz
curl -fsS http://127.0.0.1:8080/readyz
```

## 2. Проверить Pyrus и обнаружить источники

```bash
docker compose exec -T api python -m app.cli test-pyrus
docker compose exec -T api python -m app.cli discover-pyrus
docker compose exec -T api python -m app.cli list-sources
```

## 3. Согласовать источники

```bash
docker compose exec -T api python -m app.cli classify-sources
docker compose exec -T api python -m app.cli audit-sources --max-concurrency 2
```

После проверки включайте источники по одному:

```bash
docker compose exec -T api python -m app.cli enable-source --source-id <ID>
```

## 4. Подготовить поля и запустить синхронизацию

```bash
docker compose exec -T api python -m app.cli generate-field-allowlist --all
docker compose exec -T api python -m app.cli sync --source-id <ID> --mode historical --queue
```

Периодические sync/reconciliation выполняют Celery Beat и workers. После
перезапуска состояние хранится в PostgreSQL, Redis и Docker volumes.

## 5. Проверить результат для ChatGPT

```bash
docker compose logs --tail=100 beat worker worker_documents worker_ocr mcp_v2
docker compose exec -T api alembic current
```

Через MCP сначала запросите `get_connection_info`, затем
`get_sync_coverage`. Если документ находится в `pending`, его нельзя считать
доступным для анализа.

## Обновление

```bash
git pull --ff-only
./scripts/deploy.sh
```

Перед обновлением сделайте резервную копию PostgreSQL и document volume.
