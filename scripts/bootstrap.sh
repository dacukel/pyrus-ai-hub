#!/usr/bin/env bash
set -Eeuo pipefail

umask 077

# One-command bootstrap for a fresh supported Ubuntu VM.
REPO_URL="${PYRUS_HUB_REPO_URL:-https://github.com/dacukel/pyrus-ai-hub.git}"
INSTALL_DIR="${PYRUS_HUB_INSTALL_DIR:-/opt/pyrus-ai-hub}"
REF="${PYRUS_HUB_REF:-main}"

fail() { echo "ОШИБКА: $*" >&2; exit 1; }
if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
  BLUE=$'\033[1;34m'; GREEN=$'\033[1;32m'; YELLOW=$'\033[1;33m'; RESET=$'\033[0m'
else
  BLUE=""; GREEN=""; YELLOW=""; RESET=""
fi
printf '%s\n' "${BLUE}Pyrus AI Hub — безопасный запуск установки${RESET}"
printf '%s\n' "${GREEN}Скачаю выбранную версию, проверю Ubuntu и передам управление понятному установщику.${RESET}"
[[ "$(id -u)" -eq 0 ]] || fail "запустите через sudo"

if [[ "${PYRUS_HUB_SKIP_SYSTEM_DEPS:-0}" != "1" ]]; then
  [[ -r /etc/os-release ]] || fail "не найден /etc/os-release; поддерживается Ubuntu 22.04 или 24.04"
  # shellcheck disable=SC1091
  . /etc/os-release
  [[ "${ID:-}" == "ubuntu" ]] || fail "поддерживается только Ubuntu 22.04 или 24.04"
  case "${VERSION_ID:-}" in
    22.04|24.04) ;;
    *) fail "обнаружена Ubuntu ${VERSION_ID:-unknown}; поддерживаются только 22.04 и 24.04" ;;
  esac
  command -v apt-get >/dev/null 2>&1 || fail "не найден apt-get"
  export DEBIAN_FRONTEND=noninteractive
  echo "Устанавливаю инструменты, необходимые для загрузки Hub..."
  apt-get update
  apt-get install -y ca-certificates curl git
fi

command -v git >/dev/null 2>&1 || fail "не удалось установить git"

if [[ -e "$INSTALL_DIR/.git" ]]; then
  if [[ -n "$(git -C "$INSTALL_DIR" status --porcelain 2>/dev/null)" && "${PYRUS_HUB_ALLOW_OVERWRITE:-0}" != "1" ]]; then
    fail "в $INSTALL_DIR есть локальные изменения. Сохраните их или повторите с PYRUS_HUB_ALLOW_OVERWRITE=1"
  fi
  printf '%sОбновляю Hub до %s...%s\n' "$BLUE" "$REF" "$RESET"
  git -C "$INSTALL_DIR" fetch --depth 1 origin "$REF"
  git -C "$INSTALL_DIR" checkout --detach FETCH_HEAD
else
  [[ ! -e "$INSTALL_DIR" || -z "$(find "$INSTALL_DIR" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null)" ]] || \
    fail "$INSTALL_DIR уже существует и не является пустым Git-каталогом"
  mkdir -p "$(dirname "$INSTALL_DIR")"
  printf '%sСкачиваю Hub из GitHub...%s\n' "$BLUE" "$RESET"
  git clone --depth 1 --branch "$REF" "$REPO_URL" "$INSTALL_DIR"
fi

printf '%sЗапускаю интерактивную настройку...%s\n' "$GREEN" "$RESET"
exec bash "$INSTALL_DIR/scripts/install.sh"
