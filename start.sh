#!/usr/bin/env bash
# 启动/重启 server-monitor FastAPI 服务（可靠版）
set -e
cd /opt/server-monitor

# 杀掉所有本服务的 uvicorn 进程（用 pgrep 精确匹配，避免 pkill -f 误杀自身）
for pid in $(pgrep -f "^python3 -m uvicorn app.main:app" || true); do
  echo "Stopping pid $pid"
  kill -9 "$pid" 2>/dev/null || true
done
sleep 2

# 确认端口空闲
if ss -tln | grep -q ':8000 '; then
  echo "ERROR: 8000 端口仍被占用"
  ss -tlnp | grep 8000
  exit 1
fi

nohup python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000 > server.log 2>&1 &
echo $! > app.pid
echo "Started server-monitor pid=$(cat app.pid)"
sleep 3

grep -E "Started|Uvicorn|ERROR" server.log || true
