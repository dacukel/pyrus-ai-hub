# OpenAI: что создать для установки Pyrus AI Hub

На установщике есть несколько разных полей. Они не взаимозаменяемы:

| Поле установщика | Где взять | Для чего нужно |
| --- | --- | --- |
| Pyrus email | Техническая учётная запись Pyrus | Чтение разрешённых форм и задач |
| Pyrus security key | Pyrus → профиль/API-доступ | Авторизация в Pyrus |
| OpenAI API key | Platform → API keys | Необязательный AI-анализ внутри Hub |
| Tunnel ID | Platform → Tunnels | Выбор OpenAI-туннеля |
| Runtime API key | Organization → API keys | Работа `tunnel-client` через туннель |
| VLESS-ссылка | От сетевого администратора | Только если VM не выходит к OpenAI напрямую |

## Какое поле заполняется на шаге Tunnel ID

На строке:

```text
OpenAI Secure MCP Tunnel ID (...):
```

нужно указать идентификатор туннеля из таблицы **Tunnels**. Если туннель ещё не
создан, сначала создайте его по инструкции ниже.

Следующая строка:

```text
OpenAI Tunnel runtime API key (Tunnels Read + Use):
```

ожидает секретный runtime-ключ. При вводе символы не отображаются — это
нормально. Вставьте ключ и нажмите Enter.

Не вставляйте сюда:

- Pyrus security key;
- VLESS-ссылку;
- Tunnel ID;
- Admin API key;
- ключ, в правах которого нет `Tunnels Read + Use`.

## Шаг 1. Создать runtime API key

Откройте [Organization → API keys](https://platform.openai.com/settings/organization/api-keys)
и выберите ту же Platform organization, которая указана у туннеля.

![Создание Restricted runtime key](assets/openai-runtime-key.svg)

1. Нажмите **Create new secret key**.
2. Введите имя, например `pyrus-hub-tunnel-runtime`.
3. Для теста можно выбрать владельца **You**. Для постоянной эксплуатации лучше
   использовать отдельный service account.
4. В **Permissions** выберите **Restricted**.
5. В разделе **Tunnels** включите одновременно **Read** и **Use**.
6. Не выбирайте **All** и не используйте **Admin keys**.
7. Создайте ключ и сразу скопируйте его. OpenAI показывает полный секрет только
   один раз.

Права `Tunnels Read/Use` выдаются на уровне Platform organization. Выбранный
проект и его обычные API-права не заменяют организационное право запуска
туннеля; ключ и Tunnel должны относиться к одной организации.

В показанном примере ключ имел только `Tunnels Read`. Такой ключ
может видеть данные туннеля, но его недостаточно для запуска `tunnel-client`.
Нужны оба права: **Read + Use**. Если интерфейс показывает только Read,
нужно добавить право Use для владельца ключа через роли/группы организации.

Если в форме создания отображается `Tunnels: All selected`, это избыточный
доступ. Переключите ключ на **Restricted** и оставьте только `Tunnels Read` и
`Tunnels Use`. Имя ключа само по себе ничего не доказывает — откройте его
детали и проверьте фактические права.

OpenAI разделяет права создания туннеля и права его запуска: создание/изменение
требует `Tunnels Read + Manage`, а работа `tunnel-client` — `Tunnels Read + Use`.
[Официальное описание прав](https://github.com/openai/tunnel-client/blob/master/docs/permissions.md).

### Если tunnel-client не запускается

Проверьте `sudo /opt/pyrus-ai-hub/scripts/status.sh`. Состояние `activating` или
`failed` вместе с сообщением `control plane API key is malformed` обычно означает,
что tunnel-client получил не полный секрет, Tracking ID, лишний текст или
строку `file:/...` вместо содержимого ключа. В Hub путь к секретному файлу
передаётся через параметр `--control-plane.api-key file:/...`; не подменяйте
его переменной со значением `file:/...`. Проверьте также права `Tunnels Read`
и `Tunnels Use` в той же Platform organization. Для уже установленного Hub
достаточно выполнить:

```bash
sudo /opt/pyrus-ai-hub/scripts/configure_tunnel.sh
```

Сам ключ в ChatGPT не вставляется.

## Шаг 2. Проверить или создать Tunnel

Откройте [Platform → Tunnels](https://platform.openai.com/settings/organization/tunnels).

![Создание Secure MCP Tunnel](assets/openai-tunnel-setup.svg)

Если туннель уже есть:

1. Откройте его редактирование.
2. Проверьте Platform organization.
3. Проверьте, что выбран нужный ChatGPT workspace.
4. Скопируйте только `tunnel_id`.

Если создаёте новый:

1. **Name:** например `Pyrus AI Hub — test`.
2. **Description:** `Private read-only MCP connection`.
3. В **Organizations** выберите ту же организацию, где создан runtime key.
4. В **ChatGPT workspaces** выберите workspace, где будет тестироваться plugin.
5. Нажмите **Create**.

После создания используйте один и тот же `tunnel_id` и на VM, и при добавлении
MCP-подключения в ChatGPT. Сам MCP-сервер остаётся внутри VM; туннель создаёт
исходящее соединение к OpenAI и не требует открывать входящий порт.

## Шаг 3. Что вводить в установщик

На VM:

```bash
sudo /opt/pyrus-ai-hub/scripts/install.sh
```

| Шаг | Что сделать |
| --- | --- |
| Pyrus email | Ввести email технической учётки Pyrus |
| Pyrus security key | Вставить скрытым вводом |
| OpenAI API key | Ввести для AI-анализа или нажать Enter |
| VLESS Reality link | Ввести только при недоступном прямом OpenAI-маршруте |
| Tunnel ID | Ввести `tunnel_id` из Platform Tunnels |
| Runtime API key | Вставить созданный Restricted key с Read + Use |
| HTTPS `/artifacts/` | Ввести позже, если нужен оригинальный файл через ссылку |

## Что такое массовая модель и эскалация

Установщик может дополнительно использовать две модели OpenAI:

- **массовая модель** — обычная обработка большого числа задач или документов;
- **модель эскалации** — более сложный или дорогой повторный анализ, когда
  обычная обработка не смогла уверенно разобрать результат.

Обе настройки необязательны. Если вы не знаете, какая модель доступна вашему
OpenAI-проекту, в обоих полях просто нажмите Enter. Синхронизация Pyrus,
документы, OCR, поиск и MCP продолжат работать; AI-анализ можно включить позже.

`Tunnel ID` не является ID модели. Его нельзя вводить в поля массовой модели или
эскалации.

На текущей VM Xray уже проверен отдельно: локальный прокси отвечает. Поэтому
при повторном запуске на шаге VLESS можно нажать Enter, чтобы сохранить ранее
настроенный маршрут.

## Шаг 4. Проверить результат

```bash
sudo /opt/pyrus-ai-hub/scripts/status.sh
sudo systemctl is-active pyrus-ai-hub-mcp-tunnel.service
sudo journalctl -u pyrus-ai-hub-mcp-tunnel.service -n 80 --no-pager
```

Ожидаемый результат:

- Docker-сервисы `Up`/healthy;
- API `healthz` и `readyz` отвечают;
- `pyrus-ai-hub-mcp-tunnel.service` имеет статус `active`;
- tunnel-client проходит discovery и polling;
- в выводе нет API keys, runtime key или VLESS-ссылки.

В ChatGPT Web создайте custom MCP connection: **Plugins → + → Add custom MCP
server → Connection: Tunnel**, выберите тот же туннель и подтвердите создание
plugin. После подключения первым запросом выполните:

```text
Вызови get_connection_info и get_sync_coverage. Покажи состояние подключения,
разрешённые источники, количество задач, документы pending и ограничения.
Ничего не изменяй в Pyrus.
```

Актуальные ограничения и порядок подключения описаны в [официальной инструкции
OpenAI](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels) и в
[инструкции custom MCP для ChatGPT](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt).

## Если что-то не работает

| Симптом | Что проверить |
| --- | --- |
| `401/403` при запросе `/v1/models` через прокси | Маршрут до OpenAI отвечает; это не обязательно ошибка Xray |
| `HTTP 000` | Xray не готов или VM не может достучаться до VLESS-сервера |
| `401/403` у tunnel-client | Runtime key не имеет Read + Use или выбран другой organization |
| Tunnel не виден в ChatGPT | К туннелю не привязан нужный workspace или нет права Use |
| Инструменты не появились | Перезапустить tunnel-client и обновить список tools в plugin |
| Файл нельзя скачать | Не настроен публичный HTTPS `/artifacts/` или файл ещё pending |

Никогда не помещайте runtime key, OpenAI API key, Pyrus key или VLESS-ссылку в
README, GitHub Issues, скриншоты, командную строку или URL.
