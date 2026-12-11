# Безопасность

## Граница доступа

Базовый дистрибутив работает в режиме только чтения относительно Pyrus:

```text
READ_ONLY_MODE=true
ENABLE_WRITEBACK=false
```

Внешний MCP получает только инструменты с read-only annotations. Формы и
документы проходят source governance, role scope и sensitivity policy до
формирования результата.

## Секреты

- `.env`, Pyrus security key, OpenAI key, integration key и tunnel credentials
  исключены из Git.
- Установщик пишет локальные secret-файлы с ограниченными правами и не выводит
  их содержимое.
- Логи маскируют поля вроде `password`, `secret`, `authorization`, `token` и
  `api_key`.
- Временные artifact URL не содержат API keys и не раскрывают путь на диске.

## Документы

Документный pipeline разделяет метаданные, зашифрованное бинарное содержимое,
checksum, версию, AV-статус, extraction/OCR-статус и provenance. Файл можно
выдать только после проверки source scope и document access policy.

Если политика запрещает выдачу или файл ещё находится в очереди, Hub возвращает
ограничение. Он не подменяет недоступную версию текущей и не объявляет
необработанный файл прочитанным.

## Сеть

PostgreSQL и Redis должны оставаться во внутренней Docker-сети. MCP v2 и
artifact gateway публикуются наружу только через предусмотренный tunnel/TLS
слой. Не выставляйте PostgreSQL, Redis или внутренние порты worker напрямую в
интернет.

## Эксплуатация

Храните резервные копии PostgreSQL и document volume отдельно от Git. Не
переносите в issues, логи, CI artifacts или публичные примеры реальные задачи,
документы, Pyrus credentials и OpenAI keys. Перед открытием репозитория запустите
`bash scripts/check_release.sh` и вручную просмотрите список файлов.
