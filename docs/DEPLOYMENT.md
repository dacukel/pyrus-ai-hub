# Развёртывание

## Предпосылки

- Ubuntu 22.04 или 24.04;
- 2 vCPU для небольшой установки, 4 vCPU рекомендуется при включённом OCR;
- 16 GB RAM рекомендуется для OCR и большой очереди документов;
- 8 GB RAM — минимальный ориентир для небольшой установки;
- 100 GB свободного места для небольшой установки плюс резерв под вложения;
- резервное место под PostgreSQL, encrypted document volume и artifact volume.

Для автоматической настройки Secure MCP Tunnel нужна VM amd64/x86_64: официальный
архив `tunnel-client`, который скачивает установщик, имеет этот формат. ARM64
может использовать основной Hub с совместимым заранее установленным клиентом или
публичным HTTPS MCP endpoint, но автоматическая загрузка туннеля на ARM64 не
выполняется.

`scripts/install.sh` устанавливает Git, Docker Engine, Docker Compose v2, `curl`
и `openssl` автоматически на поддерживаемой Ubuntu. Установка ограничена
Ubuntu 22.04/24.04 и не выполняется молча на другой операционной системе.

## Первый запуск

Используйте корневой установщик:

```bash
chmod +x scripts/install.sh
sudo ./scripts/install.sh
```

Он создаёт `.env`, применяет Alembic migrations, запускает Compose profile
`mcp_v2`, создаёт read-only integration key и включает systemd unit.
Установщик можно запускать повторно после пропущенных полей: существующие
пароли БД, ключи шифрования и MCP-ключ сохраняются, а пустой ввод оставляет
текущее значение без вывода секрета.

### Выход OpenAI через VLESS/Xray

Если на VM прямой доступ к `api.openai.com` ограничен, установщик предложит
скрыто вставить VLESS Reality-ссылку. Поддерживается VLESS + TCP + Reality с
`xtls-rprx-vision` и параметрами `sni`, `fp`, `pbk`, `sid`, `spx`.

Установщик устанавливает официальный Xray-core версии не ниже `v26.11.9`,
проверяет конфигурацию командой `xray run -test`, запускает отдельный
`pyrus-ai-hub-xray.service`, создаёт HTTP-прокси со случайными credentials и
передаёт `OPENAI_PROXY_URL` только контейнерам Hub. `tunnel-client` получает
тот же прокси через `CONTROL_PLANE_HTTP_PROXY`. Запросы к Pyrus и внутренние
сервисы через него не идут.

Проверка введённых ID моделей выполняется после запуска Xray, поэтому при
ограниченном прямом доступе к OpenAI установщик использует тот же прокси и для
проверки каталога моделей. Неподтверждённую модель можно пропустить без отказа
от синхронизации, MCP и документного контура.

VLESS-строка, UUID, ключ Reality и пароль локального прокси сохраняются только
на VM в `/etc/pyrus-ai-hub-xray` с ограниченными правами. В репозитории есть только
шаблон и парсер, но нет корпоративной ссылки.

Проверка:

```bash
sudo systemctl is-active pyrus-ai-hub-xray.service
sudo journalctl -u pyrus-ai-hub-xray.service -n 50 --no-pager
docker compose exec -T worker_ai sh -lc 'python -c "import os; print(bool(os.getenv(\"OPENAI_PROXY_URL\")))"'
```

Если ссылку не вводили во время установки, настройте её отдельно:

```bash
sudo /opt/pyrus-ai-hub/scripts/configure_xray.sh
sudo systemctl restart pyrus-ai-hub.service
```

## Ручная проверка

```bash
docker compose ps
curl -fsS http://127.0.0.1:8080/healthz
curl -fsS http://127.0.0.1:8080/readyz
docker compose exec -T api alembic current
sudo ./scripts/status.sh
sudo ./scripts/status.sh --json
```

`status.sh` не выводит API keys, Runtime keys, пароли, VLESS-ссылку или
внутренние пути хранения. Он показывает версию, состояние сервисов, реальную
очередь документов, OCR/индексацию, pending/failed, ETA, историю файлов,
состояние туннеля и дальнейшие шаги подключения ChatGPT.

## Запуск после перезагрузки

```bash
sudo cp deploy/pyrus-ai-hub.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now pyrus-ai-hub.service
```

Сервис поднимает Compose stack. Если в установщике были указаны tunnel ID и
Runtime API key, он скачивает актуальный официальный `tunnel-client`, проверяет
SHA-256 архива и включает `pyrus-ai-hub-mcp-tunnel.service`. Пользовательские
запросы проходят через туннель. В базовом режиме Hub `api_key` установщик
создаёт отдельный read-only integration key и передаёт его только локальному
MCP через `MCP_EXTRA_HEADERS=file:/...`; этот заголовок не отправляется в
OpenAI control plane. OAuth discovery отключён, потому что базовая установка
не требует отдельного Auth0-тенанта. Для собственного Auth0/OAuth-контура
нужно отдельно перевести `MCP_V2_AUTH_MODE=oauth`, настроить Auth0 и удалить
статические MCP-заголовки.

Проверка туннеля:

```bash
sudo systemctl status pyrus-ai-hub-mcp-tunnel.service --no-pager
sudo journalctl -u pyrus-ai-hub-mcp-tunnel.service -n 80 --no-pager
```

В Platform OpenAI создайте отдельный Runtime API key с `Tunnels Read + Use`.
Полный секрет ключа может иметь формат `sk-proj-...`; это допустимо при
наличии `Tunnels Read + Use` в той же Platform organization. Не подставляйте
Tracking ID или admin key.

## Переезд и обновление

Перед обновлением сохраните PostgreSQL и document volume:

```bash
./scripts/backup_documents.sh
git pull --ff-only
./scripts/deploy.sh
```

Не выполняйте `docker compose down -v`, если не хотите удалить данные.

### Проверки при deploy

`scripts/deploy.sh` по умолчанию дважды запускает переносимый unit-набор внутри
только что собранного API-контейнера, затем lint, mypy и smoke-проверку. Он
намеренно не запускает весь `tests/integration` против рабочей БД: часть
интеграционных сценариев требует отдельной тестовой БД и tenant-specific
фикстур. Это защищает данные пользователя и не превращает реальные формы в
условия прохождения публичного релиза.

Полный интеграционный набор запускайте только на отдельной тестовой БД:

```bash
DEPLOY_RUN_INTEGRATION_TESTS=1 \
DEPLOY_TEST_DATABASE_URL='postgresql+psycopg://user:password@test-db:5432/pyrus_ai_test' \
sudo -E ./scripts/deploy.sh
```

`DEPLOY_TEST_DATABASE_URL` обязателен и передаётся только в тестовый процесс;
рабочая `DATABASE_URL` не используется. Для обычной установки эти переменные
не задаются.

## Публичные файлы

Для выдачи оригиналов нужен публичный HTTPS reverse proxy с DNS-именем этой
установки. Укажите его через `PUBLIC_ARTIFACT_BASE_URL` и `GATEWAY_DOMAIN`.
Дистрибутив не содержит готового корпоративного домена. На чистой установке
`artifact_gateway` не запускается автоматически, пока в его TLS volume нет
сертификата: это предотвращает бесконечный restart loop и не выдаёт файлы по
небезопасному HTTP. После выпуска сертификата запустите:

```bash
docker compose --profile artifacts up -d artifact_gateway
```

Если публичная выдача оригиналов пока не нужна, этот шаг можно пропустить —
синхронизация, поиск и текстовая аналитика продолжают работать.
