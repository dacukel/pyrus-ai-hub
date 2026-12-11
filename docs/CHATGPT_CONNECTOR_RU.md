# Подключение Pyrus AI Hub к ChatGPT

## Что нужно подготовить

1. Hub должен работать на сервере.
2. Для ChatGPT нужен удалённый MCP endpoint: публичный HTTPS-адрес или
   Secure MCP Tunnel. Локальный адрес `127.0.0.1` сам по себе ChatGPT не видит.
3. Нужна роль администратора/владельца ChatGPT Business либо право создавать
   custom MCP connections в вашей организации.
4. Для выдачи оригинальных файлов нужен отдельный HTTPS-адрес gateway
   `/artifacts/`. Если его нет, поиск и текстовая аналитика могут работать, но
   скачивание оригинала будет недоступно.

![Схема подключения](assets/chatgpt-connection.svg)

## Как создать подключение в ChatGPT Web

Интерфейс OpenAI меняется, поэтому названия пунктов могут немного отличаться.
Актуальная схема для custom MCP server:

1. Откройте ChatGPT в браузере, не мобильное приложение.
2. Откройте **Plugins**.
3. Нажмите **+** и выберите **Add custom MCP server**.
4. Укажите понятное имя, например `Pyrus AI Hub`.
5. В **Connection** вставьте HTTPS MCP endpoint Hub, например
   `https://hub.example.com/mcp`, либо выберите **Tunnel** и укажите
   доступный `tunnel_id`.
6. Если используется Secure MCP Tunnel, выберите созданный `tunnel_id`. Он
   должен быть связан не только с Platform organization, но и с нужным
   ChatGPT workspace.
7. Настройте требуемую авторизацию, подтвердите предупреждение о рисках и
   нажмите **Create as a plugin**.
8. Дождитесь обнаружения инструментов. Проверьте, что список содержит
   ожидаемые read-only операции и не содержит методов изменения Pyrus.
9. Сначала протестируйте `get_connection_info`, затем `get_sync_coverage`,
   поиск задачи и поиск документа. Только после этого публикуйте приложение
   для workspace.

Обезличенные примеры экранов: [меню добавления](assets/chatgpt-add-menu.png) и
[форма Tunnel](assets/chatgpt-mcp-form.png).

Официальная инструкция OpenAI: [Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)
и [Connecting custom MCP servers in ChatGPT](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt).

### Если VM выходит в OpenAI через VLESS

VLESS-ссылка нужна только установщику на VM. Её не нужно вставлять в ChatGPT,
в поле MCP endpoint или в GitHub. Xray на VM устанавливает исходящее
соединение, а tunnel-client использует его как outbound HTTP proxy. MCP-сервер
при этом остаётся на `http://127.0.0.1:8092/mcp` и не открывается в интернет.

У туннеля должны быть отдельные значения `tunnel_id` и Runtime API key.
Ключ с форматом `sk-proj-...` не является ошибкой сам по себе: если в его
правах есть `Tunnels Read + Use`, он может использоваться как runtime key.
Tracking ID и admin key нельзя считать заменой runtime key.

Если непонятно, где создать эти значения, используйте отдельную пошаговую
[инструкцию по Tunnel и Runtime API key](OPENAI_TUNNEL_SETUP_RU.md) с
иллюстрациями без реальных идентификаторов и секретов.

В типовой установке Hub используется read-only API-key режим: установщик сам
создаёт интеграционный ключ владельца и передаёт его tunnel-client только на
локальный адрес MCP через защищённый файл. Это не тот же ключ, что Runtime API
key туннеля. Переход на пользовательский OAuth возможен отдельно после
настройки Auth0 и `MCP_V2_AUTH_MODE=oauth`; для обычной установки Auth0 не
требуется.

## Первый тестовый диалог

```text
Сначала вызови get_connection_info и get_sync_coverage.
Покажи, какие источники разрешены, сколько задач синхронизировано,
какие документы ещё pending и есть ли ограничения покрытия.
Не выполняй никаких изменений в Pyrus.
```

После этого задайте конкретный вопрос по задаче или документу. Если файл ещё
в очереди, корректный ответ Hub — «документ пока не обработан», а не догадка.

### Как посмотреть синхронизацию, OCR и очередь

Для полной сводки отправьте в чат с подключённым Hub этот запрос:

```text
Вызови get_sync_coverage и get_pipeline_status.
Покажи отдельно источники, задачи, discovered, downloaded, AV passed,
processed/extracted, OCR documents/pages, indexed, pending, failed,
unsupported, quarantined, oldest pending, throughput за 1/6/24 часа и ETA.
Отдельно укажи HIGHLY_RESTRICTED, текущие файлы и исторические версии.
Объясни, от какого знаменателя рассчитан процент покрытия.
```

`downloaded` означает, что бинарный файл действительно сохранён и проверен
хэшем; `processed/extracted` — что текст или таблицы извлечены; `OCR` — только
файлы, которым понадобилось распознавание. `coverage_percent` считается от
обнаруженных вложений. Общий `declared`-счётчик Pyrus может быть неизвестен,
поскольку API не отдаёт его надёжно для всей разрешённой области.

Перед приглашением пользователя администратор может получить готовую памятку
по подключению прямо на VM:

```bash
sudo /opt/pyrus-ai-hub/scripts/status.sh
```

В выводе будут Tunnel ID, состояние tunnel-client, готовность MCP, адрес
`/artifacts/` (если он настроен) и первые команды для проверки. Runtime API key
и локальный MCP API key в этот вывод не попадают.

## Если инструменты не видны

- Убедитесь, что endpoint доступен из интернета по HTTPS или подключён через
  Secure MCP Tunnel.
- Если статус VM показывает `inactive`/`failed` для Tunnel, сначала выполните
  `sudo /opt/pyrus-ai-hub/scripts/configure_tunnel.sh` с новым Runtime API key.
- Проверьте, что туннель указывает именно на `http://127.0.0.1:8092/mcp` на VM.
- Переподключите или обновите список инструментов в настройках приложения.
- Проверьте права администратора/владельца и публикацию приложения в workspace.
- На сервере выполните `docker compose ps` и проверку
  `curl -fsS http://127.0.0.1:8080/readyz`.

## Важные ограничения

- Custom MCP connections доступны через веб-версию ChatGPT; мобильное
  приложение не является рабочим каналом для этой настройки.
- Видимость приложения в workspace не расширяет права Pyrus-технической
  учётной записи.
- ChatGPT видит только источники, которые Hub синхронизировал и разрешил.
- Инструмент чтения не превращается в writeback: базовая установка Hub
  сохраняет `READ_ONLY_MODE=true` и `ENABLE_WRITEBACK=false`.
