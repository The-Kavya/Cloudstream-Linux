#!/usr/bin/env bash
set -euo pipefail
APP_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
export PYTHONPATH="$APP_DIR/ui"
exec python3 "$APP_DIR/ui/app.py" "$@"
