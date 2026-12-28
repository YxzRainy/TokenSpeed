#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if ! command -v uv >/dev/null 2>&1; then
  echo '请先安装 uv：https://docs.astral.sh/uv/getting-started/installation/' >&2
  exit 1
fi
if ! command -v npm >/dev/null 2>&1; then
  echo '请先安装 Node.js 22：https://nodejs.org/' >&2
  exit 1
fi
uv sync --locked
if [ ! -d frontend/node_modules ]; then
  npm --prefix frontend ci
fi
npm --prefix frontend run build
exec uv run --locked tokenspeed "$@"
