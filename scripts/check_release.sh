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

secret_pattern='(sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN (RSA |OPENSSH |EC |)PRIVATE KEY-----|vless://[^[:space:]]+@|key_[A-Za-z0-9_-]{12,}|tunnel_[A-Za-z0-9_-]{20,})'
if git grep -n -I -E "$secret_pattern" -- ':!uv.lock' ':!tests/**' ':!scripts/check_release.sh' ':!app/services/redaction.py' >/tmp/pyrus-ai-hub-secret-scan.txt; then
  echo "Файлы с потенциальными секретами (содержимое скрыто):" >&2
  cut -d: -f1,2 /tmp/pyrus-ai-hub-secret-scan.txt >&2
  fail "secret or tenant-specific endpoint pattern found"
fi

# A secret removed in the latest commit is still public in Git history.  CI
# checks every reachable commit as well; only file/line coordinates are shown
# on failure, never the matched content.
: > /tmp/pyrus-ai-hub-history-secret-scan.txt
while IFS= read -r commit; do
  if git grep -n -I -E "$secret_pattern" "$commit" -- ':!uv.lock' ':!tests/**' ':!scripts/check_release.sh' ':!app/services/redaction.py' >>/tmp/pyrus-ai-hub-history-secret-scan.txt; then
    :
  fi
done < <(git rev-list --all)
if [[ -s /tmp/pyrus-ai-hub-history-secret-scan.txt ]]; then
  echo "История Git содержит потенциальные секреты (содержимое скрыто):" >&2
  cut -d: -f1,2,3 /tmp/pyrus-ai-hub-history-secret-scan.txt >&2
  fail "secret or tenant-specific endpoint pattern found in Git history"
fi

# Keep the Web UI, operational API and metrics local-only. This is a
# regression guard for the default deployment boundary.
grep -Fq '      - "127.0.0.1:8080:8080"' docker-compose.yml || \
  fail "the API port must be bound to loopback by default"
if grep -Fq '      - "8080:8080"' docker-compose.yml; then
  fail "the API must not be published on all host interfaces"
fi

# The public branch must stay tenant-neutral. This check is intentionally
# generic: real tenant names, addresses and employee names must never be
# encoded in a release guard or in the product itself.
if git grep -n -I -E '(^|[^[:alnum:]])(10\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}|172\.(1[6-9]|2[0-9]|3[01])\.[0-9]{1,3}\.[0-9]{1,3}|192\.168\.[0-9]{1,3}\.[0-9]{1,3}|/home/[A-Za-z0-9_.-]+)' -- ':!scripts/check_release.sh' ':!tests/**' >/tmp/pyrus-ai-hub-tenant-scan.txt; then
  echo "Файлы с потенциальными внутренними адресами (содержимое скрыто):" >&2
  cut -d: -f1,2 /tmp/pyrus-ai-hub-tenant-scan.txt >&2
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
