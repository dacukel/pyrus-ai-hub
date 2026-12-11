#!/usr/bin/env bash
set -Eeuo pipefail

# Единая безопасная проверка установленного Hub.
# Не выводит API keys, Runtime keys, пароли, VLESS-ссылки и локальные пути
# хранения файлов.

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
  BLUE=$'\033[1;34m'
  CYAN=$'\033[1;36m'
  GREEN=$'\033[1;32m'
  YELLOW=$'\033[1;33m'
  RESET=$'\033[0m'
else
  BLUE="" CYAN="" GREEN="" YELLOW="" RESET=""
fi

if [[ "${1:-}" == "--json" ]]; then
  exec docker compose exec -T api python -m app.cli hub-status --json
fi

title() { printf '\n%s%s%s\n' "$BLUE" "$1" "$RESET"; }
line() { printf '  %-34s %s\n' "$1" "$2"; }
state() {
  local unit="$1" current
  current="$(systemctl is-active "$unit" 2>/dev/null || true)"
  if systemctl cat "$unit" >/dev/null 2>&1; then
    printf '%s' "${current:-unknown}"
  else
    printf 'not-installed'
  fi
}
env_value() {
  local key="$1"
  awk -v k="$key" 'index($0, k "=") == 1 {print substr($0, length(k) + 2); exit}' .env 2>/dev/null || true
}

printf '%s╔══════════════════════════════════════════════════════════════╗%s\n' "$BLUE" "$RESET"
printf '%s║             Pyrus AI Hub — текущий статус                   ║%s\n' "$BLUE" "$RESET"
printf '%s╚══════════════════════════════════════════════════════════════╝%s\n' "$BLUE" "$RESET"

title "Сервисы Hub"
docker compose ps
health_code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 http://127.0.0.1:8080/healthz || true)"
ready_code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 http://127.0.0.1:8080/readyz || true)"
line "healthz" "$health_code"
line "readyz" "$ready_code"
if [[ "$health_code" == "200" && "$ready_code" == "200" ]]; then
  printf '%s  ✓ Hub отвечает и готов%s\n' "$GREEN" "$RESET"
else
  printf '%s  ! Проверьте логи API%s\n' "$YELLOW" "$RESET"
fi

title "Версия сборки"
docker compose exec -T api python -m app.cli version || true

title "Синхронизация, документы и OCR"
docker compose exec -T api python -m app.cli hub-status || true
printf '  Полный JSON: %s%s/scripts/status.sh --json%s\n' "$CYAN" "$ROOT_DIR" "$RESET"

title "Исходящий маршрут OpenAI"
if [[ -f /etc/pyrus-ai-hub-xray/proxy.env ]]; then
  set -a
  # shellcheck disable=SC1091
  . /etc/pyrus-ai-hub-xray/proxy.env
  set +a
  route_code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 20 \
    --proxy "$TUNNEL_PROXY_URL" https://api.openai.com/v1/models || true)"
  line "Xray service" "$(state pyrus-ai-hub-xray.service)"
  line "OpenAI route" "$route_code (401/403 = маршрут отвечает)"
else
  line "Xray service" "не настроен; используется прямой маршрут"
fi

title "Secure MCP Tunnel"
tunnel_state="$(state pyrus-ai-hub-mcp-tunnel.service)"
line "tunnel service" "$tunnel_state"
if [[ -f /etc/pyrus-ai-hub/mcp-tunnel.env ]]; then
  tunnel_id="$(awk -F= '/^CONTROL_PLANE_TUNNEL_ID=/{print $2; exit}' /etc/pyrus-ai-hub/mcp-tunnel.env 2>/dev/null || true)"
  line "Tunnel ID" "${tunnel_id:-не указан}"
  line "Runtime API key" "настроен локально; не выводится"
  if [[ "$tunnel_state" != "active" ]]; then
    line "Tunnel hint" "проверьте Restricted key: Tunnels Read + Use"
  fi
else
  line "Tunnel" "не настроен; его можно добавить повторным запуском install.sh"
fi

title "Подключение ChatGPT"
line "MCP на VM" "http://127.0.0.1:8092/mcp (наружу не публикуется)"
artifact_url="$(env_value PUBLIC_ARTIFACT_BASE_URL)"
line "/artifacts/" "${artifact_url:-не настроен; оригиналы файлов недоступны}"
printf '  1. В ChatGPT Web создайте custom MCP connection через Secure MCP Tunnel.\n'
printf '  2. Выберите Tunnel ID выше; Runtime API key в ChatGPT не вставляется.\n'
printf '  3. После подключения первым запросом: get_connection_info и get_sync_coverage.\n'
printf '  4. Подробная инструкция: %sdocs/CHATGPT_CONNECTOR_RU.md%s\n' "$CYAN" "$RESET"

printf '\n%sПроверка завершена. Этот отчёт не содержит секретов.%s\n' "$GREEN" "$RESET"
