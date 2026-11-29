#!/usr/bin/env bash
set -Eeuo pipefail

project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
python_bin="${PYTHON_BIN:-$project_root/.venv/bin/python}"

if [[ ! -x "$python_bin" ]]; then
  echo "未找到虚拟环境 Python：$python_bin" >&2
  exit 1
fi

exec "$python_bin" "$project_root/scripts/configure-cloud-model.py" "$@"
