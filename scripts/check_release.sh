#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

fail() { echo "release check failed: $*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || fail "missing command: $1"; }

need git
need bash

bash -n scripts/bootstrap.sh scripts/install.sh scripts/status.sh scripts/configure_tunnel.sh \
  scripts/setup_xray.sh scripts/configure_xray.sh scripts/renew_gateway_cert.sh
if command -v python3 >/dev/null 2>&1; then
  python3 -m py_compile scripts/render_xray_config.py
fi
# Check both the index (used by CI/release commits) and any local edits.
git diff --cached --check
git diff --check

if git grep -n -I -E '(sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN (RSA |OPENSSH |EC |)PRIVATE KEY-----)' -- ':!uv.lock' ':!tests/**' ':!scripts/check_release.sh' ':!app/services/redaction.py' >/tmp/pyrus-ai-hub-secret-scan.txt; then
  cat /tmp/pyrus-ai-hub-secret-scan.txt >&2
  fail "secret or tenant-specific endpoint pattern found"
fi

# The public branch must stay tenant-neutral. This check is intentionally
# generic: real tenant names, addresses and employee names must never be
# encoded in a release guard or in the product itself.
if git grep -n -I -E '(^|[^[:alnum:]])(10\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}|172\.(1[6-9]|2[0-9]|3[01])\.[0-9]{1,3}\.[0-9]{1,3}|192\.168\.[0-9]{1,3}\.[0-9]{1,3}|/home/[A-Za-z0-9_.-]+)' -- ':!scripts/check_release.sh' ':!tests/**' >/tmp/pyrus-ai-hub-tenant-scan.txt; then
  cat /tmp/pyrus-ai-hub-tenant-scan.txt >&2
  fail "tenant-specific data or internal environment marker found"
fi

if git ls-files | grep -E '\.(docx|xlsx|xlsm|pptx?|pdf)$' >/tmp/pyrus-ai-hub-binary-scan.txt; then
  cat /tmp/pyrus-ai-hub-binary-scan.txt >&2
  fail "internal office document is tracked in the product repository"
fi

test -f README.md || fail "README.md is missing"
test -f config/field_allowlist.yaml || fail "safe empty field allowlist is missing"
test -f docs/assets/architecture.svg || fail "architecture diagram is missing"

echo "release checks passed"
