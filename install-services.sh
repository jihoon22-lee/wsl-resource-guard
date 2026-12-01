#!/usr/bin/env bash
set -euo pipefail
SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ ${EUID} -ne 0 ]]; then
  if [[ ! -f "$SOURCE_DIR/wsl_resource_guard/web/dist/index.html" && -f "$SOURCE_DIR/frontend/package.json" ]]; then
    if command -v pnpm >/dev/null 2>&1; then
      echo "Building frontend bundle into wsl_resource_guard/web/dist/ ..."
      (cd "$SOURCE_DIR/frontend" && pnpm install --frozen-lockfile && pnpm build)
    elif command -v npm >/dev/null 2>&1; then
      echo "Building frontend bundle with npm ..."
      (cd "$SOURCE_DIR/frontend" && npm install && npm run build)
    else
      echo "Warning: frontend/ exists but pnpm/npm not found; dashboard will show fallback page until built." >&2
    fi
  fi
  exec sudo /bin/bash "$SOURCE_DIR/install-services.sh" --owner "$(id -un)" "$@"
fi
readonly SOURCE_DIR
cd "$SOURCE_DIR"
exec /usr/bin/python3 -m wsl_resource_guard.service_install "$@"
