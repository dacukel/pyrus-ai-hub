#!/usr/bin/env bash
set -Eeuo pipefail

# Human-friendly wrapper for changing the local VLESS route after installation.
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec "$ROOT_DIR/scripts/setup_xray.sh"
