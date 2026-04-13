#!/usr/bin/env bash
# 必须使用项目 venv 中的 Python，否则缺少依赖会导致服务无法启动、浏览器无法访问。
set -e
cd "$(dirname "$0")"
ROOT="$(pwd)"
PY="${ROOT}/.venv/bin/python"
if [[ ! -x "$PY" ]]; then
  echo "未找到 .venv，请先执行: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2
  exit 1
fi
exec "$PY" -m uvicorn data_hunter.api.app:app --host 0.0.0.0 --port 8765 "$@"
