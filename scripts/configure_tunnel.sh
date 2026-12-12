#!/usr/bin/env bash
set -Eeuo pipefail

umask 077

# Rotate or repair the local Secure MCP Tunnel credentials without rebuilding Hub.

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
fail() { echo "ОШИБКА: $*" >&2; exit 1; }
ok() { printf '✓ %s\n' "$*"; }
warn() { printf 'ВНИМАНИЕ: %s\n' "$*" >&2; }

[[ "$(id -u)" -eq 0 ]] || fail "запустите через sudo"

TUNNEL_ENV=/etc/pyrus-ai-hub/mcp-tunnel.env
TUNNEL_SECRET_DIR=/etc/pyrus-ai-hub-tunnel
TUNNEL_KEY_FILE=$TUNNEL_SECRET_DIR/tunnel-runtime.key
TUNNEL_HEADER_FILE=$TUNNEL_SECRET_DIR/mcp-header
INTEGRATION_KEY_FILE=/etc/pyrus-ai-hub/chatgpt-integration.key
SERVICE=pyrus-ai-hub-mcp-tunnel.service
SERVICE_USER=pyrus-ai-hub-tunnel

[[ -f "$TUNNEL_ENV" ]] || fail "Tunnel ещё не настроен; сначала запустите $ROOT_DIR/scripts/install.sh"
[[ -f "/etc/systemd/system/$SERVICE" ]] || fail "служба Tunnel не установлена; сначала запустите $ROOT_DIR/scripts/install.sh"
[[ -x /usr/local/bin/tunnel-client ]] || fail "не найден tunnel-client; повторите установку Hub"
id "$SERVICE_USER" >/dev/null 2>&1 || fail "не найден системный пользователь tunnel-client"
install -d -o root -g "$SERVICE_USER" -m 0750 "$TUNNEL_SECRET_DIR"
[[ -s "$INTEGRATION_KEY_FILE" ]] || fail "не найден локальный read-only MCP-ключ Hub"

existing_tunnel_id="$(awk -F= '/^CONTROL_PLANE_TUNNEL_ID=/{print substr($0, index($0, "=") + 1); exit}' "$TUNNEL_ENV")"
read -r -p "OpenAI Secure MCP Tunnel ID [${existing_tunnel_id:-обязательно}]: " tunnel_id_input
tunnel_id="${tunnel_id_input:-$existing_tunnel_id}"
[[ -n "$tunnel_id" ]] || fail "Tunnel ID обязателен"

read -r -s -p "Runtime API key (Restricted, Tunnels Read + Use): " runtime_key
printf '\n'
[[ -n "$runtime_key" ]] || fail "Runtime API key обязателен"
case "$runtime_key" in
  key_*) fail "введён Tracking ID (key_...). Нужен полный секретный ключ, который показывается один раз после Create new secret key" ;;
  tunnel_*) fail "введён Tunnel ID. Нужен отдельный Runtime API key с Tunnels Read + Use" ;;
  sk-proj-*) warn "ключ имеет формат sk-proj-; это допустимо, если он создан для нужной Platform organization и в нём включены Tunnels Read + Use. Проверяю фактический запуск tunnel-client." ;;
esac
if [[ "$runtime_key" != sk-* ]]; then
  warn "Ключ не начинается с sk-. Проверьте, что это полный секрет OpenAI, а не Tracking ID или Tunnel ID."
fi

install -o root -g "$SERVICE_USER" -m 0640 /dev/null "$TUNNEL_KEY_FILE"
printf '%s\n' "$runtime_key" >"$TUNNEL_KEY_FILE"
chown root:"$SERVICE_USER" "$TUNNEL_KEY_FILE"
chmod 0640 "$TUNNEL_KEY_FILE"

install -o root -g "$SERVICE_USER" -m 0640 /dev/null "$TUNNEL_HEADER_FILE"
{ printf 'Bearer '; tr -d '\r\n' <"$INTEGRATION_KEY_FILE"; printf '\n'; } >"$TUNNEL_HEADER_FILE"
chown root:"$SERVICE_USER" "$TUNNEL_HEADER_FILE"
chmod 0640 "$TUNNEL_HEADER_FILE"

tmp_env="$(mktemp)"
trap 'rm -f "$tmp_env"' EXIT
awk -v tunnel_id="$tunnel_id" -v key_file="$TUNNEL_KEY_FILE" '
  BEGIN { id_seen=0; key_seen=0 }
  /^CONTROL_PLANE_TUNNEL_ID=/ { print "CONTROL_PLANE_TUNNEL_ID=" tunnel_id; id_seen=1; next }
  /^CONTROL_PLANE_API_KEY=/ { print "CONTROL_PLANE_API_KEY=file:" key_file; key_seen=1; next }
  { print }
  END {
    if (!id_seen) print "CONTROL_PLANE_TUNNEL_ID=" tunnel_id
    if (!key_seen) print "CONTROL_PLANE_API_KEY=file:" key_file
  }
' "$TUNNEL_ENV" >"$tmp_env"
chown root:"$SERVICE_USER" "$tmp_env"
chmod 0640 "$tmp_env"
mv "$tmp_env" "$TUNNEL_ENV"
trap - EXIT

systemctl daemon-reload
systemctl restart "$SERVICE"
stable=0
for ((attempt=0; attempt<15; attempt++)); do
  if systemctl is-active --quiet "$SERVICE"; then
    ((stable += 1))
    if (( stable >= 3 )); then
      ok "Secure MCP Tunnel service: active"
      echo "Теперь в ChatGPT Web обновите подключение и повторите создание плагина."
      exit 0
    fi
  else
    stable=0
  fi
  sleep 2
done

if journalctl -u "$SERVICE" -n 80 --no-pager 2>/dev/null | grep -qi 'control plane API key is malformed'; then
  fail "OpenAI отклонил Runtime API key. Создайте Restricted key с Tunnels Read + Use в той же Platform organization, что и Tunnel, и повторите этот скрипт."
fi
if journalctl -u "$SERVICE" -n 80 --no-pager 2>/dev/null | grep -Eq 'HTTP (401|403)|status(=| ) (401|403)'; then
  fail "Runtime API key получил отказ OpenAI (401/403). Проверьте организацию Tunnel и права Tunnels Read + Use, затем повторите этот скрипт."
fi
fail "tunnel-client не стал active. Проверьте сеть/Xray и повторите: sudo journalctl -u $SERVICE -n 80 --no-pager"
