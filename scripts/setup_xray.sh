#!/usr/bin/env bash
set -Eeuo pipefail

umask 077

# Installs an isolated Xray service for Hub's outbound OpenAI/tunnel traffic.
# The VLESS URI is read from stdin and is never echoed or stored in Git.

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
XRAY_MIN_VERSION="26.11.9"
XRAY_VERSION="${PYRUS_HUB_XRAY_VERSION:-v26.11.9}"
CONFIG_DIR="/etc/pyrus-ai-hub-xray"
CONFIG_PATH="$CONFIG_DIR/client.json"
PROXY_ENV_PATH="$CONFIG_DIR/proxy.env"
UNIT_PATH="/etc/systemd/system/pyrus-ai-hub-xray.service"

fail() { echo "ОШИБКА: $*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || fail "не найдено: $1"; }

[[ "$(id -u)" -eq 0 ]] || fail "запустите Xray-настройку через sudo или от root"
need curl
need python3
need systemctl

XRAY_VERSION="${XRAY_VERSION#v}"
[[ "$XRAY_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || \
  fail "неверная версия Xray: $XRAY_VERSION"
if [[ "$(printf '%s\n' "$XRAY_MIN_VERSION" "$XRAY_VERSION" | sort -V | head -1)" != "$XRAY_MIN_VERSION" ]]; then
  fail "нужен Xray не ниже v$XRAY_MIN_VERSION"
fi

installed_version=""
had_system_xray_service=0
if [[ -f /etc/systemd/system/xray.service || -f /lib/systemd/system/xray.service ]]; then
  had_system_xray_service=1
fi
if [[ -x /usr/local/bin/xray ]]; then
  installed_version="$('/usr/local/bin/xray' version 2>/dev/null | grep -oE '([0-9]+\.){2}[0-9]+' | head -1 || true)"
fi
if [[ -z "$installed_version" ]] || [[ "$(printf '%s\n' "$installed_version" "$XRAY_MIN_VERSION" | sort -V | head -1)" != "$XRAY_MIN_VERSION" ]]; then
  if [[ -f /etc/systemd/system/xray.service || -f /lib/systemd/system/xray.service ]]; then
    fail "на VM уже есть отдельная xray.service; установщик не будет её заменять"
  fi
  installer="$(mktemp)"
  trap 'rm -f "$installer"' EXIT
  curl -fsSL https://github.com/XTLS/Xray-install/raw/main/install-release.sh -o "$installer"
  bash "$installer" install --version "v$XRAY_VERSION" --without-geodata --manually-restart-later
  if [[ "$had_system_xray_service" -eq 0 ]]; then
    systemctl disable --now xray.service >/dev/null 2>&1 || true
  fi
fi
[[ -x /usr/local/bin/xray ]] || fail "Xray не установлен"

getent passwd xray >/dev/null 2>&1 || \
  useradd --system --no-create-home --shell /usr/sbin/nologin xray
install -d -o root -g xray -m 0750 "$CONFIG_DIR"
if [[ -t 0 ]]; then
  read -r -s -p "VLESS Reality-ссылка (ввод скрыт): " vless_uri
  echo >&2
else
  vless_uri="$(cat)"
fi
[[ -n "${vless_uri//[[:space:]]/}" ]] || fail "VLESS-ссылка не передана"

printf '%s' "$vless_uri" | python3 "$ROOT_DIR/scripts/render_xray_config.py" \
  --config "$CONFIG_PATH" --env "$PROXY_ENV_PATH" >/dev/null

chown root:xray "$CONFIG_PATH"
chmod 0640 "$CONFIG_PATH"
chown root:root "$PROXY_ENV_PATH"
chmod 0600 "$PROXY_ENV_PATH"

install -o root -g root -m 0644 "$ROOT_DIR/deploy/pyrus-ai-hub-xray.service" "$UNIT_PATH"
/usr/local/bin/xray run -test -config "$CONFIG_PATH"
systemctl daemon-reload
systemctl enable pyrus-ai-hub-xray.service
# Re-rendering creates fresh local proxy credentials. A plain `enable --now`
# does not restart an already running service, which would leave the daemon
# using the previous credentials and make the new proxy.env return HTTP 407.
systemctl restart pyrus-ai-hub-xray.service
systemctl is-active --quiet pyrus-ai-hub-xray.service || \
  fail "служба pyrus-ai-hub-xray не запустилась"

set -a
# shellcheck disable=SC1090
. "$PROXY_ENV_PATH"
set +a
route_status="000"
for _attempt in $(seq 1 30); do
  route_status="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 5 \
    --proxy "$TUNNEL_PROXY_URL" https://api.openai.com/v1/models || true)"
  [[ "$route_status" != "000" && "$route_status" != "407" ]] && break
  sleep 1
done
[[ "$route_status" != "000" ]] || fail "Xray service активна, но локальный HTTP-прокси 127.0.0.1:10809 не отвечает; проверьте journalctl -u pyrus-ai-hub-xray.service"
[[ "$route_status" != "407" ]] || fail "локальный HTTP-прокси Xray вернул 407: credentials не применились; проверьте journalctl -u pyrus-ai-hub-xray.service"
echo "Xray установлен: v$('/usr/local/bin/xray' version | grep -oE '([0-9]+\.){2}[0-9]+' | head -1)"
echo "Xray service: active"
echo "OpenAI route probe HTTP: ${route_status:-000} (401/403 также подтверждают, что прокси отвечает)"
echo "Прокси-параметры сохранены в $PROXY_ENV_PATH"
