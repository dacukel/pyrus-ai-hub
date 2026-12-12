#!/usr/bin/env bash
set -Eeuo pipefail

# Keep temporary files and newly created local configuration private during
# the interactive first installation.
umask 077

# Pyrus AI Hub: reproducible first install.
# Secrets are entered interactively and written only to local 600-protected files.

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

fail() { echo "ОШИБКА: $*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || fail "не найдено: $1"; }

if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
  C_BLUE=$'\033[1;34m'
  C_CYAN=$'\033[1;36m'
  C_GREEN=$'\033[1;32m'
  C_YELLOW=$'\033[1;33m'
  C_RED=$'\033[1;31m'
  C_DIM=$'\033[2m'
  C_RESET=$'\033[0m'
else
  C_BLUE="" C_CYAN="" C_GREEN="" C_YELLOW="" C_RED="" C_DIM="" C_RESET=""
fi

banner() {
  printf '\n%s╔══════════════════════════════════════════════════════════════╗%s\n' "$C_BLUE" "$C_RESET"
  printf '%s║                 Pyrus AI Hub — установка                   ║%s\n' "$C_BLUE" "$C_RESET"
  printf '%s║  Pyrus → синхронизация → документы/OCR → ChatGPT (read-only)║%s\n' "$C_BLUE" "$C_RESET"
  printf '%s╚══════════════════════════════════════════════════════════════╝%s\n\n' "$C_BLUE" "$C_RESET"
}
section() { printf '\n%s▶ %s%s\n' "$C_CYAN" "$1" "$C_RESET"; }
info() { printf '%s  • %s%s\n' "$C_DIM" "$*" "$C_RESET"; }
ok() { printf '%s  ✓ %s%s\n' "$C_GREEN" "$*" "$C_RESET"; }
warn() { printf '%s  ! %s%s\n' "$C_YELLOW" "$*" "$C_RESET" >&2; }
step_done() { printf '%s%s%s\n' "$C_GREEN" "$*" "$C_RESET"; }

env_value() {
  local key="$1"
  [[ -f .env ]] || return 0
  awk -v k="$key" 'index($0, k "=") == 1 {print substr($0, length(k) + 2); exit}' .env
}

keep_or_generate() {
  local key="$1" generated="$2" current
  current="$(env_value "$key")"
  if [[ -n "$current" && "$current" != "replace_me" ]]; then
    printf '%s' "$current"
  else
    set_env "$key" "$generated"
    printf '%s' "$generated"
  fi
}

HAD_EXISTING_ENV=0
PROMPT_NOTE="необязательно, Enter — пропустить"
set_env() {
  local key="$1" value="$2" tmp
  tmp="$(mktemp)"
  awk -v k="$key" 'index($0, k "=") == 1 {next} {print}' .env >"$tmp"
  printf '%s=%s\n' "$key" "$value" >>"$tmp"
  chmod 600 "$tmp"
  mv "$tmp" .env
}
generate_b64_key() {
  # AES-256 keys are consumed with base64.b64decode(validate=True). Keep the
  # padding and alphabet intact; stripping '+', '/' or '=' makes the key
  # unusable even though a superficial non-empty check still passes.
  openssl rand -base64 32 | tr -d '\r\n'
}
prompt_required() {
  local label="$1" value
  read -r -p "$label: " value
  [[ -n "$value" ]] || fail "$label обязателен"
  printf '%s' "$value"
}
prompt_secret() {
  local label="$1" value
  read -r -s -p "$label: " value
  echo >&2
  [[ -n "$value" ]] || fail "$label обязателен"
  printf '%s' "$value"
}
prompt_optional() {
  local label="$1" value
  read -r -p "$label ($PROMPT_NOTE): " value
  printf '%s' "$value"
}
prompt_optional_secret() {
  local label="$1" value
  read -r -s -p "$label ($PROMPT_NOTE): " value
  echo >&2
  printf '%s' "$value"
}
validate_tunnel_key_hint() {
  local value="$1"
  case "$value" in
    key_*) fail "введён Tracking ID (key_...). Нужен полный секретный Runtime API key, который показывается один раз после Create new secret key" ;;
    tunnel_*) fail "введён Tunnel ID. Нужен отдельный Runtime API key с Tunnels Read + Use" ;;
    sk-proj-*) warn "ключ имеет формат sk-proj-; это допустимо, если он создан для нужной Platform organization и в нём включены Tunnels Read + Use. Продолжаю фактическую проверку tunnel-client." ;;
  esac
  if [[ "$value" != sk-* ]]; then
    warn "Ключ не начинается с sk-. Проверьте, что это полный секрет OpenAI, а не Tracking ID или Tunnel ID."
  fi
}
wait_for_service_active() {
  local unit="$1" attempt stable=0
  for ((attempt=0; attempt<15; attempt++)); do
    if systemctl is-active --quiet "$unit"; then
      ((stable += 1))
      ((stable >= 3)) && return 0
    else
      stable=0
    fi
    sleep 2
  done
  return 1
}
check_openai_model() {
  local model="$1" status
  [[ -n "$model" ]] || return 0
  # OPENAI_PROXY_URL points from Docker to the host gateway. This check runs
  # on the Ubuntu host, so use the host-side loopback proxy instead.
  if [[ -n "${openai_host_proxy_url:-}" ]]; then
    status="$(curl -sS -o /dev/null -w '%{http_code}' \
      --proxy "$openai_host_proxy_url" \
      -H "Authorization: Bearer $openai_key" \
      "https://api.openai.com/v1/models/$model" || true)"
  else
    status="$(curl -sS -o /dev/null -w '%{http_code}' \
      -H "Authorization: Bearer $openai_key" \
      "https://api.openai.com/v1/models/$model" || true)"
  fi
  if [[ "$status" == "200" ]]; then
    return 0
  fi
  echo "Не удалось подтвердить модель '$model' (HTTP $status)." >&2
  echo "Hub продолжит работать без AI-анализа, если оставить модель пустой." >&2
  return 1
}

[[ "$(id -u)" -eq 0 ]] || fail "запустите установщик через sudo или от root"

install_host_dependencies() {
  [[ "${PYRUS_HUB_SKIP_SYSTEM_DEPS:-0}" == "1" ]] && return 0

  [[ -r /etc/os-release ]] || fail "не найден /etc/os-release; поддерживается Ubuntu 22.04 или 24.04"
  # shellcheck disable=SC1091
  . /etc/os-release
  [[ "${ID:-}" == "ubuntu" ]] || fail "поддерживается только Ubuntu 22.04 или 24.04"
  case "${VERSION_ID:-}" in
    22.04|24.04) ;;
    *) fail "обнаружена Ubuntu ${VERSION_ID:-unknown}; поддерживаются только 22.04 и 24.04" ;;
  esac
  command -v apt-get >/dev/null 2>&1 || fail "не найден apt-get"

  echo "Проверяю системные зависимости Ubuntu..."
  export DEBIAN_FRONTEND=noninteractive
  apt-get update
  apt-get install -y ca-certificates curl git openssl python3 unzip

  if ! command -v docker >/dev/null 2>&1; then
    echo "Устанавливаю Docker Engine..."
    apt-get install -y docker.io
  fi

  if ! docker compose version >/dev/null 2>&1; then
    echo "Устанавливаю Docker Compose v2..."
    if apt-cache show docker-compose-v2 >/dev/null 2>&1; then
      apt-get install -y docker-compose-v2
    elif apt-cache show docker-compose-plugin >/dev/null 2>&1; then
      apt-get install -y docker-compose-plugin
    else
      # Ubuntu repositories do not expose the Compose package on every mirror.
      # Add Docker's official repository only for this missing prerequisite.
      install -m 0755 -d /etc/apt/keyrings
      curl -fsSL https://download.docker.com/linux/ubuntu/gpg \
        -o /etc/apt/keyrings/docker.asc
      chmod a+r /etc/apt/keyrings/docker.asc
      . /etc/os-release
      printf 'deb [arch=%s signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu %s stable\n' \
        "$(dpkg --print-architecture)" "${VERSION_CODENAME}" \
        > /etc/apt/sources.list.d/docker.list
      apt-get update
      apt-get install -y docker-compose-plugin
    fi
  fi

  systemctl enable --now docker
}

banner
section "Шаг 1/6 — проверка системы"
install_host_dependencies
need docker
docker compose version >/dev/null 2>&1 || fail "не удалось установить Docker Compose v2"
need openssl
need curl
need python3
ok "Ubuntu, Docker, Compose, curl, OpenSSL и Python доступны"

install_tunnel_client() {
  if command -v tunnel-client >/dev/null 2>&1; then
    echo "tunnel-client уже установлен: $(tunnel-client --version 2>/dev/null | head -1 || true)"
    return 0
  fi
  local host_arch
  host_arch="$(dpkg --print-architecture 2>/dev/null || true)"
  [[ "$host_arch" == "amd64" ]] || fail "автоматическая установка tunnel-client сейчас поддерживает только Ubuntu amd64/x86_64; на ARM64 нужен заранее установленный совместимый tunnel-client или публичный HTTPS MCP endpoint"
  need unzip
  local tmpdir release_tag asset archive sums expected actual extracted binary
  tmpdir="$(mktemp -d)"
  trap 'rm -rf "$tmpdir"' RETURN
  release_tag="$(curl -fsSL -H 'User-Agent: pyrus-ai-hub-installer' \
    https://api.github.com/repos/openai/tunnel-client/releases/latest | \
    python3 -c 'import json,sys; print(json.load(sys.stdin)["tag_name"])')"
  [[ "$release_tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || \
    fail "GitHub вернул неподдерживаемую версию tunnel-client"
  asset="tunnel-client-${release_tag}-linux-amd64.zip"
  archive="$tmpdir/$asset"
  sums="$tmpdir/SHA256SUMS.txt"
  curl -fsSL "https://github.com/openai/tunnel-client/releases/download/$release_tag/$asset" -o "$archive"
  curl -fsSL "https://github.com/openai/tunnel-client/releases/download/$release_tag/SHA256SUMS.txt" -o "$sums"
  expected="$(awk -v file="$asset" '$2 == file || $2 == "*" file {print $1; exit}' "$sums")"
  actual="$(sha256sum "$archive" | awk '{print $1}')"
  [[ -n "$expected" && "$expected" == "$actual" ]] || \
    fail "не совпала SHA-256 tunnel-client"
  extracted="$tmpdir/extracted"
  mkdir -p "$extracted"
  unzip -q "$archive" -d "$extracted"
  binary="$(find "$extracted" -type f -name tunnel-client -print -quit)"
  [[ -n "$binary" ]] || fail "в архиве tunnel-client не найден исполняемый файл"
  install -o root -g root -m 0755 "$binary" /usr/local/bin/tunnel-client
  echo "Установлен tunnel-client: $(/usr/local/bin/tunnel-client --version 2>/dev/null | head -1 || true)"
}

[[ -f docker-compose.yml && -f .env.example ]] || fail "запускайте из корня репозитория"
if [[ -f .env ]]; then
  HAD_EXISTING_ENV=1
  PROMPT_NOTE="Enter — сохранить текущее значение; для первого заполнения можно пропустить"
else
  cp .env.example .env
fi
chmod 600 .env

section "Шаг 2/6 — данные подключения"
info "Pyrus email и security key нужны только для чтения разрешённых форм и задач."
info "OpenAI API key нужен только для необязательного AI-анализа; синхронизация работает без него."
info "Все секреты вводятся скрыто, не печатаются и сохраняются только на этой VM."

existing_pyrus_login="$(env_value PYRUS_LOGIN)"
existing_pyrus_key="$(env_value PYRUS_SECURITY_KEY)"
existing_openai_key="$(env_value OPENAI_API_KEY)"
pyrus_login_input="$(prompt_optional 'Pyrus email/login')"
pyrus_key_input="$(prompt_optional_secret 'Pyrus security key/API key')"
pyrus_login="${pyrus_login_input:-$existing_pyrus_login}"
pyrus_key="${pyrus_key_input:-$existing_pyrus_key}"
if [[ -n "$pyrus_login" && -z "$pyrus_key" ]] || [[ -z "$pyrus_login" && -n "$pyrus_key" ]]; then
  warn "Для Pyrus нужны email и key вместе. Оставляю оба поля пустыми; их можно добавить позже."
  pyrus_login=""
  pyrus_key=""
fi
openai_key_input="$(prompt_optional_secret 'OpenAI API key')"
openai_key="${openai_key_input:-$existing_openai_key}"

section "Шаг 3/6 — сеть OpenAI (необязательно)"
info "VLESS нужен только если VM не открывает api.openai.com напрямую."
info "Он не используется для Pyrus, PostgreSQL или Redis. Можно нажать Enter."
vless_uri="$(prompt_optional_secret 'VLESS Reality-ссылка для OpenAI и Secure MCP Tunnel')"
openai_proxy_url=""
openai_host_proxy_url=""
if [[ -n "$vless_uri" ]]; then
  info "Устанавливаю Xray и проверяю маршрут..."
  printf '%s' "$vless_uri" | "$ROOT_DIR/scripts/setup_xray.sh"
  # shellcheck disable=SC1091
  . /etc/pyrus-ai-hub-xray/proxy.env
  openai_proxy_url="$OPENAI_PROXY_URL"
  openai_host_proxy_url="${TUNNEL_PROXY_URL:-$openai_proxy_url}"
  ok "Xray установлен, маршрут OpenAI проверен"
elif [[ -f /etc/pyrus-ai-hub-xray/proxy.env ]]; then
  # Безопасный повторный запуск: не отключаем ранее настроенный маршрут.
  # shellcheck disable=SC1091
  . /etc/pyrus-ai-hub-xray/proxy.env
  openai_proxy_url="${OPENAI_PROXY_URL:-}"
  openai_host_proxy_url="${TUNNEL_PROXY_URL:-$openai_proxy_url}"
  [[ -n "$openai_proxy_url" ]] && ok "Сохраняю ранее настроенный Xray-маршрут"
fi

openai_bulk_model=""
openai_escalation_model=""
if [[ -n "$openai_key" ]]; then
  info "ID моделей необязательны. Если не знаете доступную модель, нажмите Enter в обоих полях."
  info "Tunnel ID не является ID модели и сюда не вводится."
  existing_bulk_model="$(env_value OPENAI_BULK_MODEL)"
  existing_escalation_model="$(env_value OPENAI_ESCALATION_MODEL)"
  # Проверяем модели после настройки VLESS: при ограниченном прямом доступе
  # запрос к каталогу OpenAI тоже должен идти тем же маршрутом.
  bulk_model_input="$(prompt_optional 'ID модели для массового анализа')"
  escalation_model_input="$(prompt_optional 'ID модели для эскалации')"
  openai_bulk_model="${bulk_model_input:-$existing_bulk_model}"
  openai_escalation_model="${escalation_model_input:-$existing_escalation_model}"
  if [[ -n "$openai_bulk_model" ]] && ! check_openai_model "$openai_bulk_model"; then
    if [[ "$(prompt_optional 'Оставить эту непроверенную модель? [y/N]')" != [yY]* ]]; then
      openai_bulk_model=""
    fi
  fi
  if [[ -n "$openai_escalation_model" ]] && ! check_openai_model "$openai_escalation_model"; then
    if [[ "$(prompt_optional 'Оставить эту непроверенную модель? [y/N]')" != [yY]* ]]; then
      openai_escalation_model=""
    fi
  fi
fi

section "Шаг 4/6 — подключение ChatGPT через Secure MCP Tunnel"
info "Tunnel ID берётся в Platform OpenAI → Tunnels. Runtime API key создаётся в Organization → API keys."
info "Для ключа выберите Restricted и права Tunnels Read + Use. Префикс sk-proj- сам по себе не является ошибкой: важны полная строка секрета, нужная организация и права Tunnels Read + Use. Tracking ID и Admin API key не подходят."
info "Подробная инструкция с иллюстрациями: docs/OPENAI_TUNNEL_SETUP_RU.md"
info "Вставляйте полный секретный ключ OpenAI (обычно начинается с sk-). Во время ввода символы не отображаются."
info "key_... — это Tracking ID, tunnel_... — это Tunnel ID; оба значения сюда не подходят."
existing_tunnel_id=""
if [[ -f /etc/pyrus-ai-hub/mcp-tunnel.env ]]; then
  existing_tunnel_id="$(awk -F= '/^CONTROL_PLANE_TUNNEL_ID=/{print $2; exit}' /etc/pyrus-ai-hub/mcp-tunnel.env 2>/dev/null || true)"
fi
read -r -p "OpenAI Secure MCP Tunnel ID (Enter — сохранить текущее/пропустить): " tunnel_id_input
tunnel_id="${tunnel_id_input:-$existing_tunnel_id}"
tunnel_key=""
configure_tunnel=0
if [[ -n "$tunnel_id_input" ]]; then
  configure_tunnel=1
  tunnel_key="$(prompt_secret 'OpenAI Tunnel runtime API key (Tunnels Read + Use)')"
  validate_tunnel_key_hint "$tunnel_key"
fi
artifact_url_input="$(prompt_optional 'Публичный HTTPS URL для /artifacts/; нужен для выдачи оригинальных файлов ChatGPT')"
artifact_url="${artifact_url_input:-$(env_value PUBLIC_ARTIFACT_BASE_URL)}"

section "Шаг 5/6 — безопасные локальные ключи"
info "При повторном запуске существующие пароли БД и ключи шифрования сохраняются."

db_password="$(keep_or_generate POSTGRES_PASSWORD "$(openssl rand -hex 24)")"
session_secret="$(keep_or_generate SESSION_SECRET "$(openssl rand -base64 48 | tr -d '=+/\n' | cut -c1-64)")"
integration_secret="$(keep_or_generate INTEGRATION_API_KEY "$(openssl rand -base64 48 | tr -d '=+/\n' | cut -c1-64)")"
mcp_token="$(keep_or_generate MCP_INTERNAL_TOKEN "$(openssl rand -base64 48 | tr -d '=+/\n' | cut -c1-64)")"
pepper="$(keep_or_generate API_KEY_HASH_PEPPER "$(openssl rand -base64 48 | tr -d '=+/\n' | cut -c1-64)")"
raw_key="$(keep_or_generate RAW_PAYLOAD_ENCRYPTION_KEY "$(generate_b64_key)")"
doc_key="$(keep_or_generate DOCUMENT_ENCRYPTION_KEY "$(generate_b64_key)")"
auth_key="$(keep_or_generate AUTH_TOKEN_ENCRYPTION_KEY "$(generate_b64_key)")"
mcp_v2_token="$(keep_or_generate MCP_V2_INTERNAL_TOKEN "$(openssl rand -base64 48 | tr -d '=+/\n' | cut -c1-64)")"
set_env APP_ENV production
# The web UI/API is bound to loopback by docker-compose. A remote UI requires
# an explicitly configured HTTPS reverse proxy; MCP through Secure Tunnel does
# not require exposing port 8080.
set_env APP_BASE_URL "http://127.0.0.1:8080"
# Production configuration requires Secure cookies.  The installer keeps this
# invariant explicit; expose the UI through HTTPS before using browser login.
set_env SESSION_COOKIE_SECURE true
set_env PUBLIC_ARTIFACT_BASE_URL "$artifact_url"
set_env SESSION_SECRET "$session_secret"
set_env INTEGRATION_API_KEY "$integration_secret"
set_env MCP_INTERNAL_TOKEN "$mcp_token"
set_env MCP_V2_INTERNAL_TOKEN "$mcp_v2_token"
set_env API_KEY_HASH_PEPPER "$pepper"
set_env POSTGRES_PASSWORD "$db_password"
set_env DATABASE_URL "postgresql+psycopg://pyrus_ai:${db_password}@postgres:5432/pyrus_ai"
set_env PYRUS_LOGIN "$pyrus_login"
set_env PYRUS_SECURITY_KEY "$pyrus_key"
set_env OPENAI_API_KEY "$openai_key"
set_env OPENAI_PROXY_URL "$openai_proxy_url"
set_env OPENAI_BULK_MODEL "$openai_bulk_model"
set_env OPENAI_ESCALATION_MODEL "$openai_escalation_model"
set_env READ_ONLY_MODE true
set_env ENABLE_WRITEBACK false
set_env ENABLE_ATTACHMENTS true
set_env ENABLE_MCP true
set_env ENABLE_MCP_V2 true
set_env MCP_V2_AUTH_MODE api_key
set_env MCP_V2_SERVER_HOST 0.0.0.0
set_env MCP_V2_SERVER_PORT 8092
set_env STORE_RAW_PYRUS_PAYLOAD true
set_env RAW_PAYLOAD_ENCRYPTION_KEY "$raw_key"
set_env DOCUMENT_ENCRYPTION_KEY "$doc_key"
set_env AUTH_TOKEN_ENCRYPTION_KEY "$auth_key"
set_env DOCUMENT_STORAGE_DIR /var/lib/pyrus-ai-hub/documents
set_env OCR_ENABLED true
set_env MALWARE_SCAN_REQUIRED true
set_env CLAMD_HOST clamav
set_env CLAMD_PORT 3310
set_env PYRUS_TASK_URL_TEMPLATE 'https://pyrus.com/t#id{pyrus_task_id}'
set_env MCP_SERVER_HOST 0.0.0.0
set_env MCP_V2_SERVER_HOST 0.0.0.0
set_env LOG_INCLUDE_TASK_CONTENT false

# Keep the running build identifiable from the first installation.  Compose
# passes these values into the image as build args; without them a fresh
# GitHub install reported server_version/build_commit=unknown even when it
# came from a concrete repository revision.
export GIT_COMMIT="$(git rev-parse --short HEAD 2>/dev/null || printf 'source')"
export BUILD_TIMESTAMP="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
export APP_VERSION="$(git describe --tags --always 2>/dev/null || printf '%s' "$GIT_COMMIT")"

section "Шаг 6/6 — сборка, миграции и запуск"
info "Собираю Docker-образы и запускаю API, синхронизацию, OCR, MCP и документный контур."
docker compose build api worker worker_documents worker_ocr worker_ai worker_finance beat mcp mcp_v2
docker compose --profile mcp_v2 up -d
docker compose exec -T api alembic upgrade head
ok "Docker-образы запущены, схема БД обновлена"

mkdir -p /etc/pyrus-ai-hub
chmod 700 /etc/pyrus-ai-hub
key_file=/etc/pyrus-ai-hub/chatgpt-integration.key
# The API image is intentionally non-root.  The destination is a root-owned
# 0700 host directory, so only this one-shot file-writing command runs as root
# inside the container; the service containers keep their normal user.
if [[ -s "$key_file" ]]; then
  ok "Существующий read-only MCP-ключ сохранён"
else
  docker compose run --rm -T --user 0:0 -v /etc/pyrus-ai-hub:/installer-secrets api \
    python -m app.cli create-integration-key \
    --name chatgpt-owner \
    --role owner_full \
    --preset owner_full_read_only \
    --service-principal chatgpt \
    --created-by installer \
    --save-to-file /installer-secrets/chatgpt-integration.key \
    >/dev/null
  chmod 600 "$key_file"
  ok "Создан новый read-only MCP-ключ (он не выводится)"
fi

if [[ "$configure_tunnel" -eq 1 ]]; then
  tunnel_service_user=pyrus-ai-hub-tunnel
  tunnel_service_dir=/var/lib/pyrus-ai-hub-tunnel
  tunnel_env=/etc/pyrus-ai-hub/mcp-tunnel.env
  tunnel_secret_dir=/etc/pyrus-ai-hub-tunnel
  tunnel_key_file=$tunnel_secret_dir/tunnel-runtime.key
  if ! id "$tunnel_service_user" >/dev/null 2>&1; then
    useradd --system --home-dir "$tunnel_service_dir" --create-home \
      --shell /usr/sbin/nologin "$tunnel_service_user"
  fi
  install -d -o "$tunnel_service_user" -g "$tunnel_service_user" -m 0700 "$tunnel_service_dir"
  install -d -o root -g "$tunnel_service_user" -m 0750 "$tunnel_secret_dir"
  install -o root -g "$tunnel_service_user" -m 0640 /dev/null "$tunnel_key_file"
  printf '%s\n' "$tunnel_key" >"$tunnel_key_file"
  chmod 0640 "$tunnel_key_file"
  tunnel_header=$tunnel_secret_dir/mcp-header
  install -o root -g "$tunnel_service_user" -m 0640 /dev/null "$tunnel_header"
  { printf 'Bearer '; tr -d '\r\n' <"$key_file"; printf '\n'; } >"$tunnel_header"
  chown root:"$tunnel_service_user" "$tunnel_header"
  chmod 0640 "$tunnel_header"
  install_tunnel_client
  tunnel_proxy_line=""
  if [[ -n "$openai_proxy_url" ]]; then
    tunnel_proxy_line="CONTROL_PLANE_HTTP_PROXY=$TUNNEL_PROXY_URL"
  fi
  cat > /etc/pyrus-ai-hub/mcp-tunnel.env <<EOF
CONTROL_PLANE_TUNNEL_ID=$tunnel_id
CONTROL_PLANE_API_KEY=file:$tunnel_key_file
MCP_SERVER_URL=http://127.0.0.1:8092/mcp
MCP_EXTRA_HEADERS=Authorization: file:$tunnel_header
MCP_DISCOVERY_EXTRA_HEADERS=Authorization: file:$tunnel_header
MCP_OAUTH_DISCOVERY=disabled
HEALTH_LISTEN_ADDR=127.0.0.1:8093
HARPOON_ALLOW_PLAINTEXT_HTTP=true
$tunnel_proxy_line
LOG_LEVEL=info
LOG_FORMAT=struct-text
EOF
  chown root:"$tunnel_service_user" /etc/pyrus-ai-hub/mcp-tunnel.env
  chmod 0640 /etc/pyrus-ai-hub/mcp-tunnel.env
  install -o root -g root -m 0644 \
    "$ROOT_DIR/deploy/pyrus-ai-hub-mcp-tunnel.service" \
    /etc/systemd/system/pyrus-ai-hub-mcp-tunnel.service
  systemctl daemon-reload
  systemctl enable --now pyrus-ai-hub-mcp-tunnel.service
  if wait_for_service_active pyrus-ai-hub-mcp-tunnel.service; then
    ok "Secure MCP Tunnel service: active"
  else
    tunnel_log="$(journalctl -u pyrus-ai-hub-mcp-tunnel.service -n 80 --no-pager 2>/dev/null || true)"
    systemctl stop pyrus-ai-hub-mcp-tunnel.service || true
    if grep -qi 'control plane API key is malformed' <<<"$tunnel_log"; then
      warn "OpenAI отклонил Runtime API key. Нужен Restricted key с Tunnels Read + Use в той же Platform organization, что и Tunnel."
    elif grep -Eq 'HTTP (401|403)|status(=| ) (401|403)' <<<"$tunnel_log"; then
      warn "Runtime API key получил отказ OpenAI (401/403). Проверьте организацию Tunnel и права Tunnels Read + Use."
    else
      warn "tunnel-client не стал active. Проверьте сеть/Xray и журнал командой:"
      echo "  sudo journalctl -u pyrus-ai-hub-mcp-tunnel.service -n 80 --no-pager" >&2
    fi
    warn "Hub и синхронизация установлены; исправить только Tunnel можно командой:"
    echo "  sudo $ROOT_DIR/scripts/configure_tunnel.sh" >&2
  fi
elif [[ -n "$existing_tunnel_id" ]]; then
  ok "Существующая конфигурация Secure MCP Tunnel сохранена"
fi

cat > /etc/systemd/system/pyrus-ai-hub.service <<EOF
[Unit]
Description=Pyrus AI Hub Compose stack
Requires=docker.service
After=docker.service network-online.target pyrus-ai-hub-xray.service
Wants=network-online.target
[Service]
Type=oneshot
WorkingDirectory=$ROOT_DIR
ExecStart=/usr/bin/docker compose --profile mcp_v2 up -d
ExecStop=/usr/bin/docker compose --profile mcp_v2 stop
RemainAfterExit=yes
TimeoutStartSec=0
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now pyrus-ai-hub.service

section "Проверка и первичная настройка"
curl --fail --silent --show-error http://127.0.0.1:8080/healthz >/dev/null
curl --fail --silent --show-error http://127.0.0.1:8080/readyz >/dev/null
ok "Health API и готовность Hub подтверждены"

if [[ -n "$pyrus_login" && -n "$pyrus_key" ]]; then
  info "Проверяю Pyrus и обнаруживаю доступные формы (без записи в Pyrus)..."
  if docker compose exec -T api python -m app.cli test-pyrus; then
    docker compose exec -T api python -m app.cli discover-pyrus || \
      warn "Формы не удалось обнаружить автоматически; повторите команду вручную."
    docker compose exec -T api python -m app.cli classify-sources || \
      warn "Классификация источников отложена; повторите её после проверки доступа."
    ok "Pyrus подключён в read-only режиме; источники подготовлены к разрешению"
  else
    warn "Pyrus пока не отвечает. Синхронизация начнётся после исправления данных и повторного запуска status."
  fi
else
  warn "Данные Pyrus пропущены; сервисы установлены, синхронизация начнётся после их добавления."
fi

printf '\n%sУстановка завершена%s\n' "$C_GREEN" "$C_RESET"
info "Ключ MCP сохранён локально: $key_file (сам ключ не показывается)."
printf '\n%sЧто делать дальше:%s\n' "$C_BLUE" "$C_RESET"
printf '  %s1.%s Проверить Hub и очередь: %s%s/scripts/status.sh%s\n' "$C_CYAN" "$C_RESET" "$C_CYAN" "$ROOT_DIR" "$C_RESET"
printf '  %s2.%s Если Pyrus подключён — посмотреть формы и включить нужную:\n' "$C_CYAN" "$C_RESET"
printf '     cd %s%s%s && docker compose exec -T api python -m app.cli list-sources\n' "$C_CYAN" "$ROOT_DIR" "$C_RESET"
printf '     docker compose exec -T api python -m app.cli enable-source --source-id <ID>\n'
printf '  %s3.%s Дождаться первого прохода: pending — это очередь, failed — ошибка для проверки.\n' "$C_CYAN" "$C_RESET"
printf '  %s4.%s Подключить Tunnel в ChatGPT Web; пошаговая инструкция есть в README репозитория.\n' "$C_CYAN" "$C_RESET"
printf '  %s5.%s В ChatGPT первым запросом выполнить get_connection_info и get_sync_coverage.\n' "$C_CYAN" "$C_RESET"
info "Проверить сервисы, очередь документов и подключение ChatGPT:"
printf '  %s%s/scripts/status.sh%s\n' "$C_CYAN" "$ROOT_DIR" "$C_RESET"
printf '  %s%s/scripts/status.sh --json%s\n' "$C_CYAN" "$ROOT_DIR" "$C_RESET"
printf '\n%sЕсли какие-то поля были пропущены%s:\n' "$C_YELLOW" "$C_RESET"
printf '  Общие параметры (Pyrus, OpenAI, модели, HTTPS /artifacts): %s%s%s\n' "$C_CYAN" "$ROOT_DIR/.env" "$C_RESET"
printf '  После изменения .env: %ssudo systemctl restart pyrus-ai-hub.service%s\n' "$C_CYAN" "$C_RESET"
if [[ -z "$pyrus_login" || -z "$pyrus_key" ]]; then
  printf '  Pyrus: заполните PYRUS_LOGIN и PYRUS_SECURITY_KEY, затем повторите test-pyrus/discover-pyrus.\n'
fi
if [[ -z "$openai_key" ]]; then
  printf '  OpenAI API key: заполните OPENAI_API_KEY; без него синхронизация и MCP останутся доступны, AI-анализ будет ждать настройки.\n'
fi
if [[ -z "$openai_bulk_model" || -z "$openai_escalation_model" ]]; then
  printf '  Модели: заполните OPENAI_BULK_MODEL и/или OPENAI_ESCALATION_MODEL только ID моделей, доступных вашему проекту.\n'
fi
if [[ -z "$tunnel_id" ]]; then
  printf '  Secure MCP Tunnel: повторите %ssudo %s/scripts/install.sh%s и заполните шаг 4 (Tunnel ID + Runtime API key).\n' "$C_CYAN" "$ROOT_DIR" "$C_RESET"
else
  printf '  Если Tunnel не active: %ssudo %s/scripts/configure_tunnel.sh%s (без пересборки Hub).\n' "$C_CYAN" "$ROOT_DIR" "$C_RESET"
fi
if [[ ! -f /etc/pyrus-ai-hub-xray/proxy.env ]]; then
  printf '  VLESS/Xray: выполните %ssudo %s/scripts/configure_xray.sh%s и вставьте ссылку скрытым вводом.\n' "$C_CYAN" "$ROOT_DIR" "$C_RESET"
fi
printf '  Затем: %s%s/scripts/status.sh%s\n' "$C_CYAN" "$ROOT_DIR" "$C_RESET"
printf '\n%sДля подключения ChatGPT используйте Tunnel ID из Platform OpenAI → Tunnels.%s\n' "$C_DIM" "$C_RESET"
if [[ -n "$tunnel_id" ]]; then
  printf '  Tunnel ID: %s\n' "$tunnel_id"
else
  printf '  Tunnel ID: пока не настроен\n'
fi
printf '  MCP внутри VM: http://127.0.0.1:8092/mcp\n'
printf '  /artifacts/: %s\n' "${artifact_url:-не настроен}"
printf '%sRuntime API key туннеля не выводится; локальный MCP API key также не выводится.%s\n' "$C_DIM" "$C_RESET"
printf '%sПосле подключения первым запросом выполните: get_connection_info и get_sync_coverage.%s\n\n' "$C_DIM" "$C_RESET"
