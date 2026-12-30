#!/usr/bin/env bash
# 守护循环: main.py 退出后自动重启, 指数退避 (5s -> 300s 上限)。
# 若进程稳定运行超过 60 秒后退出, 退避重置为 5 秒。
set -u
cd "$(dirname "$0")"

PYTHON_BIN="${PYTHON_BIN:-python3}"
command -v "$PYTHON_BIN" >/dev/null 2>&1 || PYTHON_BIN="python"

delay=5
max_delay=300
while true; do
  start=$(date +%s)
  echo "[run.sh] $(date '+%F %T') 启动: $PYTHON_BIN main.py"
  "$PYTHON_BIN" main.py
  code=$?
  elapsed=$(( $(date +%s) - start ))
  echo "[run.sh] $(date '+%F %T') main.py 退出 code=$code 运行=${elapsed}s"
  if [ "$elapsed" -ge 60 ]; then
    delay=5
  fi
  echo "[run.sh] ${delay}s 后重启..."
  sleep "$delay"
  delay=$(( delay * 2 ))
  if [ "$delay" -gt "$max_delay" ]; then
    delay=$max_delay
  fi
done
