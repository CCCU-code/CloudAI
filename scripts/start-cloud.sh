#!/usr/bin/env bash
set -Eeuo pipefail

project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
python_bin="${PYTHON_BIN:-$project_root/.venv/bin/python}"
host="${HOST:-0.0.0.0}"
port="${PORT:-8008}"

if [[ ! -x "$python_bin" ]]; then
  echo "未找到虚拟环境 Python：$python_bin" >&2
  echo "请先运行 scripts/install-cloud.sh" >&2
  exit 1
fi

mkdir -p "$project_root/data" "$project_root/reports" "$project_root/.secrets"
export PYTHONIOENCODING="${PYTHONIOENCODING:-utf-8}"
export CAMPUS_ALLOWED_HOSTS="${CAMPUS_ALLOWED_HOSTS:-localhost,127.0.0.1}"
export CAMPUS_ALLOWED_ORIGINS="${CAMPUS_ALLOWED_ORIGINS:-}"
export CAMPUS_BM25_SEARCH="${CAMPUS_BM25_SEARCH:-1}"
export CAMPUS_SEMANTIC_SEARCH="${CAMPUS_SEMANTIC_SEARCH:-1}"
export CAMPUS_RERANK_ENABLED="${CAMPUS_RERANK_ENABLED:-1}"
export LLM_MODEL="${LLM_MODEL:-deepseek-chat}"

if [[ -z "${CAMPUS_ALLOWED_ORIGINS//[[:space:]]/}" ]]; then
  echo "请先设置 CAMPUS_ALLOWED_ORIGINS，例如 https://ai.example.com。" >&2
  exit 1
fi

if ! "$python_bin" -c "from app.config import LLM_API_KEY; raise SystemExit(0 if LLM_API_KEY else 1)"; then
  echo "未配置 DeepSeek API Key，请先运行 scripts/configure-cloud-model.sh。" >&2
  exit 1
fi

if [[ "$CAMPUS_SEMANTIC_SEARCH" == "1" ]] && ! "$python_bin" -c "import os,httpx; data=httpx.get(os.environ.get('OLLAMA_URL','http://127.0.0.1:11434') + '/api/tags', timeout=5).json(); model=os.environ.get('EMBED_MODEL','qwen3-embedding:0.6b'); raise SystemExit(0 if any(item.get('name') == model for item in data.get('models', [])) else 1)"; then
  echo "Ollama 中未找到 ${EMBED_MODEL:-qwen3-embedding:0.6b}，请先执行 ollama pull qwen3-embedding:0.6b。" >&2
  exit 1
fi

echo "启动云端 DeepSeek 模式：$host:$port"
echo "本机运行网站、数据库、PDF处理、BM25和Ollama向量检索；DeepSeek云端负责生成回答。"
exec "$python_bin" -m uvicorn app.main:app \
  --host "$host" \
  --port "$port" \
  --proxy-headers \
  --forwarded-allow-ips="${FORWARDED_ALLOW_IPS:-127.0.0.1}"
