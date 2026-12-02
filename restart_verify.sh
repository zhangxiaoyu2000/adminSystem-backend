#!/usr/bin/env bash
set -eu
cd /opt/server-monitor

echo "=== restart ==="
bash start.sh

sleep 2
echo "=== health ==="
curl -sS --max-time 5 http://127.0.0.1:8000/health || true
echo

echo "=== llm config (key masked) ==="
python3 -c '
import json
c = json.load(open("config.json"))
for p in c["llm"]["providers"]:
    k = p.get("api_key", "")
    print("%s | enabled=%s | key_len=%d | model=%s" % (
        p.get("name"), p.get("enabled"), len(k), p.get("model")))
'
echo "=== process ==="
ps -o pid,stat,cmd -p "$(cat app.pid)" || true
