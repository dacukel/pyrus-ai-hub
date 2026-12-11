#!/usr/bin/env bash
# GATE E.4C.3: продление сертификата публичного шлюза артефактов.
#
# ПОЧЕМУ СО ОСТАНОВКОЙ ШЛЮЗА. Наружу проброшен только TCP/443 -> 8443,
# порт 80 закрыт, поэтому HTTP-01 недоступен и проверка идёт по
# TLS-ALPN-01 на том же 8443. Слушать его одновременно с nginx нельзя,
# значит на время проверки шлюз останавливается. Простой — секунды, и
# приходится он на одно скачивание файла, а не на работу Hub: MCP,
# синхронизация и документный конвейер этого порта не касаются.
#
# Запускать чаще, чем нужно, безопасно: срок проверяется ДО остановки
# шлюза, и при достаточном запасе скрипт не трогает вообще ничего.
set -euo pipefail

cd "$(dirname "$0")/.."

DOMAIN="${GATEWAY_DOMAIN:-}"
if [[ -z "${DOMAIN}" ]]; then
    echo "GATEWAY_DOMAIN обязателен для выпуска сертификата" >&2
    exit 2
fi
EMAIL="${GATEWAY_ACME_EMAIL:-admin@${DOMAIN}}"
LEGO_VOLUME="pyrus-ai-hub_gateway_lego"
TLS_VOLUME="pyrus-ai-hub_gateway_tls"
RENEW_BEFORE_DAYS="${GATEWAY_RENEW_DAYS:-30}"

log() { printf '[%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }

log "проверка срока сертификата ${DOMAIN}"
if ! docker run --rm -v "${LEGO_VOLUME}:/data" alpine \
        test -f "/data/certificates/${DOMAIN}.crt"; then
    log "сертификата нет — нужен первичный выпуск, продление неприменимо"
    exit 1
fi

# Срок считаем САМИ, ДО остановки чего-либо. В lego 5.x подкоманды renew
# нет, а повторный `run` каждый раз выпускает НОВЫЙ сертификат — при
# еженедельном запуске это упёрлось бы в лимит дубликатов Let's Encrypt и
# создавало бы простой шлюза на пустом месте. Поэтому пока запас больше
# порога, скрипт не трогает вообще ничего.
NOT_AFTER="$(docker run --rm -v "${LEGO_VOLUME}:/data" alpine/openssl     x509 -in "/data/certificates/${DOMAIN}.crt" -noout -enddate | cut -d= -f2)"
EXPIRY_TS="$(date -u -d "${NOT_AFTER}" +%s)"
DAYS_LEFT=$(( (EXPIRY_TS - $(date -u +%s)) / 86400 ))
log "до истечения ${DAYS_LEFT} дн. (порог ${RENEW_BEFORE_DAYS})"

if [ "${DAYS_LEFT}" -gt "${RENEW_BEFORE_DAYS}" ]; then
    log "продление не требуется — шлюз не останавливаю"
    exit 0
fi

# Останавливаем шлюз только на время проверки и возвращаем ВСЕГДА, даже
# если lego упал: иначе неудачное продление оставило бы выдачу файлов
# выключенной до ручного вмешательства.
restore_gateway() {
    log "возвращаю шлюз"
    docker compose start artifact_gateway >/dev/null 2>&1 || \
        docker compose up -d artifact_gateway >/dev/null 2>&1 || true
}
trap restore_gateway EXIT

log "останавливаю шлюз на время TLS-ALPN-01"
docker compose stop artifact_gateway >/dev/null 2>&1

set +e
docker run --rm -p 8443:8443 \
    -v "${LEGO_VOLUME}:/data" -e LEGO_PATH=/data \
    goacme/lego run -a -m "${EMAIL}" -d "${DOMAIN}" --tls --tls.address :8443
lego_status=$?
set -e

if [ "$lego_status" -ne 0 ]; then
    log "lego завершился с кодом ${lego_status} — сертификат НЕ обновлён"
    exit "$lego_status"
fi

# Копируем в том nginx только после успешного продления. Порядок важен:
# сначала проверяем, что файл читается и это действительно сертификат,
# и лишь затем подменяем рабочий — иначе битый файл уронил бы шлюз.
log "проверяю выпущенный сертификат"
docker run --rm -v "${LEGO_VOLUME}:/data" alpine/openssl \
    x509 -in "/data/certificates/${DOMAIN}.crt" -noout -subject -dates

log "устанавливаю сертификат в шлюз"
docker run --rm -v "${LEGO_VOLUME}:/lego" -v "${TLS_VOLUME}:/tls" alpine sh -c "
    cp /lego/certificates/${DOMAIN}.crt /tls/fullchain.pem.new &&
    cp /lego/certificates/${DOMAIN}.key /tls/privkey.pem.new &&
    mv /tls/fullchain.pem.new /tls/fullchain.pem &&
    mv /tls/privkey.pem.new /tls/privkey.pem &&
    chmod 644 /tls/fullchain.pem && chmod 640 /tls/privkey.pem"

log "готово"
