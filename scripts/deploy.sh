#!/usr/bin/env bash
# Этап G6.4, раздел 7: единственная поддерживаемая процедура деплоя.
#
# `docker compose cp` ЗАПРЕЩЕНА как способ деплоя (см. docs/ARCHITECTURE.md,
# запись про инцидент в начале Этапа G6.3 — `docker compose cp` пишет
# ТОЛЬКО в эфемерный writable-слой запущенного контейнера, никогда в
# host build-контекст (~/pyrus-ai-hub, откуда `build: .` в docker-
# compose.yml реально берёт код) и никогда в сам образ. Последующий
# `--force-recreate` для ЛЮБОЙ другой причины (например, обновление
# .env) пересоздаёт контейнер из последнего РЕАЛЬНО собранного образа —
# всё, что было только `docker compose cp`, откатывается без предупреждения).
#
# Правильная последовательность (см. docs/DEPLOYMENT_RUNBOOK.md):
#   1. код уже синхронизирован в host build-контекст (scp/rsync — НЕ
#      docker compose cp) — этот скрипт НЕ синхронизирует код сам, он
#      предполагает, что ~/pyrus-ai-hub уже содержит финальные файлы;
#   2. git status/diff — что реально будет задеплоено;
#   3. docker compose build (с GIT_COMMIT/BUILD_TIMESTAMP/APP_VERSION —
#      раздел 7, одинаковыми для api/worker/beat/mcp/mcp_v2);
#   4. docker compose up -d --force-recreate;
#   5. alembic upgrade head;
#   6. portable pytest -q ×2 (проверка на flakiness), ruff check, mypy app/ —
#      ВНУТРИ пересозданного контейнера. Интеграционные тесты tenant-данных
#      НЕ запускаются против рабочей БД; их явный opt-in описан ниже;
#   7. scripts/smoke_test.sh;
#   8. docker compose ps — финальный статус.
#
# При ЛЮБОЙ ошибке скрипт останавливается (set -e) — печатает откуда
# продолжить/откатиться (раздел "Откат" в DEPLOYMENT_RUNBOOK.md), НЕ
# откатывает автоматически (миграции БД не всегда безопасно авто-
# откатить).

set -euo pipefail

# This script is also run from an interactive SSH terminal. Git may otherwise
# open a pager for `diff --stat`, leaving a deploy apparently frozen until the
# operator presses q. A deploy must be non-interactive and deterministic.
export GIT_PAGER=cat

cd "$(dirname "$0")/.."

if [ ! -f docker-compose.yml ] || [ ! -d .git ]; then
    echo "ОШИБКА: запускать из корня ~/pyrus-ai-hub (нет docker-compose.yml или .git)" >&2
    exit 1
fi

# ИСТОРИЯ: до Этапа G6.6 mcp_v2 намеренно исключался из списка по
# умолчанию (черновик, владелец ещё не разрешил включение — см. историю
# в git blame этого файла). С Этапа G6.4B/G6.5/G6.6 MCP v2 — реально
# работающий production-контур (владелец явно авторизовал полную
# настройку Auth0+MCP v2+Tunnel v2, и реальный вызов из ChatGPT это
# подтвердите его по документации вашей среды,
# docs/G6_5_CHATGPT_TOOL_DIAGNOSTICS.md "Уровень C"). Исключение mcp_v2
# из деплоя более неверно: любой деплой без него оставлял бы mcp_v2 на
# СТАРОМ образе без нового кода/version stamps — найдено живьём на
# Этапе G6.6 (get_connection_info возвращал server_version="unknown"
# после "успешного" deploy.sh, т.к. mcp_v2 просто не пересобирался).
# mcp_v2 включён в SERVICES по умолчанию начиная с этого коммита.
# GATE D.2, раздел 2: worker isolation — worker_documents/worker_ocr/
# worker_ai/worker_finance добавлены к обязательному набору сервисов
# деплоя (та же причина, что и историческое включение mcp_v2 выше: любой
# деплой без них оставлял бы их на СТАРОМ образе без нового кода).
# artifact_gateway намеренно не входит в обычный деплой: nginx требует
# заранее выпущенные TLS-сертификаты и на чистой установке иначе уходит в
# restart-loop. После настройки HTTPS его можно включить явно через
# `docker compose --profile artifacts up -d artifact_gateway`.
SERVICES="${DEPLOY_SERVICES:-api worker worker_documents worker_ocr worker_ai worker_finance beat mcp mcp_v2}"

echo "=== 1. git status/diff (что будет задеплоено) ==="
git status --short
echo "---"
git --no-pager diff --stat HEAD 2>/dev/null || echo "(нет предыдущего коммита — первый деплой)"

echo
echo "=== 2. версия сборки ==="
export GIT_COMMIT="$(git rev-parse --short=12 HEAD 2>/dev/null || echo unknown)"
export BUILD_TIMESTAMP="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
export APP_VERSION="${APP_VERSION:-$(grep -m1 '^version' pyproject.toml | sed -E 's/version *= *"([^"]+)"/\1/')}"
echo "GIT_COMMIT=$GIT_COMMIT"
echo "BUILD_TIMESTAMP=$BUILD_TIMESTAMP"
echo "APP_VERSION=$APP_VERSION"
echo "(эти три значения вычислены ОДИН РАЗ здесь и переданы одинаковыми во все сервисы — раздел 7)"

echo
echo "=== 3. docker compose build ($SERVICES) ==="
# shellcheck disable=SC2086
docker compose build $SERVICES

echo
echo "=== 4. docker compose up -d --force-recreate ($SERVICES) ==="
# shellcheck disable=SC2086
docker compose up -d --force-recreate $SERVICES

echo
echo "=== 5. alembic upgrade head ==="
docker compose exec -T api alembic upgrade head
docker compose exec -T api alembic current

echo
echo "=== 6. portable pytest -q (проход 1/2) ==="
docker compose exec -T api pytest -q tests/unit
echo "=== 6. portable pytest -q (проход 2/2, проверка на flakiness) ==="
docker compose exec -T api pytest -q tests/unit

if [[ "${DEPLOY_RUN_INTEGRATION_TESTS:-0}" == "1" ]]; then
  if [[ -z "${DEPLOY_TEST_DATABASE_URL:-}" ]]; then
    echo "ОШИБКА: для integration-тестов задайте DEPLOY_TEST_DATABASE_URL отдельной тестовой БД." >&2
    echo "Рабочая DATABASE_URL намеренно не используется для интеграционного набора." >&2
    exit 1
  fi
  echo "=== 6b. integration pytest (явно разрешено оператором) ==="
  docker compose exec -T -e APP_ENV=test -e DATABASE_URL="${DEPLOY_TEST_DATABASE_URL}" api pytest -q tests/integration
fi

echo "=== 6. ruff check ==="
docker compose exec -T api ruff check app/ tests/
echo "=== 6. mypy app/ ==="
docker compose exec -T api mypy app/

echo
echo "=== 7. smoke test ==="
bash scripts/smoke_test.sh

echo
echo "=== 8. docker compose ps ==="
docker compose ps

echo
echo "ДЕПЛОЙ ЗАВЕРШЁН: GIT_COMMIT=$GIT_COMMIT BUILD_TIMESTAMP=$BUILD_TIMESTAMP APP_VERSION=$APP_VERSION"
