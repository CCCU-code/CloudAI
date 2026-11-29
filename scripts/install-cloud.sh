#!/usr/bin/env bash
set -Eeuo pipefail

project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
python_cmd="${PYTHON:-python3}"

if ! command -v "$python_cmd" >/dev/null 2>&1; then
  echo "未找到 $python_cmd，请先安装 Python 3.11 或更高版本。" >&2
  exit 1
fi

"$python_cmd" - <<'PY'
import sys
if sys.version_info < (3, 11):
    raise SystemExit("本项目云端部署需要 Python 3.11 或更高版本。")
PY

"$python_cmd" -m venv "$project_root/.venv"
"$project_root/.venv/bin/python" -m pip install --upgrade pip
"$project_root/.venv/bin/python" -m pip install -r "$project_root/requirements.txt"
mkdir -p "$project_root/data" "$project_root/reports" "$project_root/.secrets"
chmod 700 "$project_root/.secrets"

echo "安装完成。配置 DeepSeek 后运行 scripts/start-cloud.sh。"
