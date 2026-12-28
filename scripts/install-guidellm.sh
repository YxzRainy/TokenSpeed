#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if [ ! -f vendor/guidellm/pyproject.toml ]; then
  if [ ! -e .git ]; then
    echo '源码包未包含可选的 GuideLLM。请按 README 的高级引擎说明下载 v0.8.1 后重试。' >&2
    exit 1
  fi
  git submodule update --init vendor/guidellm
fi
if [ "$(git -C vendor/guidellm rev-parse HEAD)" != "$(git -C vendor/guidellm rev-parse v0.8.1^{commit})" ]; then
  echo 'GuideLLM 子模块不是固定的 v0.8.1，请先检查本地修改。' >&2
  exit 1
fi
uv venv --python 3.12 .guidellm-venv
uv pip install --python .guidellm-venv/bin/python -e vendor/guidellm 'httpx[socks]>=0.28,<1'
.guidellm-venv/bin/python -c 'from importlib.metadata import version; print("GuideLLM", version("guidellm"), "ready")'
