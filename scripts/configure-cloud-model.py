#!/usr/bin/env python3
"""Write the cloud model settings without putting the API key in shell history."""

from __future__ import annotations

import argparse
import getpass
import json
import os
from pathlib import Path


def main() -> int:
    project_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser()
    parser.add_argument("--api-base", default="https://api.deepseek.com")
    parser.add_argument("--model", default="deepseek-chat")
    args = parser.parse_args()

    api_key = getpass.getpass("DeepSeek API Key: ").strip()
    if not api_key:
        raise SystemExit("API Key 不能为空。")

    secrets_dir = project_root / ".secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    runtime_file = secrets_dir / "runtime.json"
    runtime = {}
    if runtime_file.exists():
        runtime = json.loads(runtime_file.read_text(encoding="utf-8"))
        if not isinstance(runtime, dict):
            raise SystemExit("runtime.json 必须是 JSON 对象。")
    runtime.update({
        "LLM_API_BASE": args.api_base.rstrip("/"),
        "LLM_API_KEY": api_key,
        "LLM_MODEL": args.model,
    })
    temporary = runtime_file.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(runtime, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, runtime_file)
    try:
        runtime_file.chmod(0o600)
    except OSError:
        pass
    print(f"已保存云端模型配置：{args.model}")
    print("请重启服务后检查 /api/health。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
