#!/usr/bin/env bash
# Multi Agent 框架核心服务：只启动 Hub + DBManager + Coordinator。
# 不启动任何应用（BalanceAI/news/audit/AK-Agents/...）；应用各自独立启动。
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE_ROOT="${MULTI_AGENT_SERVICE_ROOT:-${BALANCEAI_SERVICE_ROOT:-$HOME/data_balance_ai/service}}"
HUB_HOST="${MULTI_AGENT_HUB_HOST:-0.0.0.0}"
HUB_PORT="${MULTI_AGENT_HUB_PORT:-8787}"
HUB_URL="${MULTI_AGENT_HUB_URL:-http://127.0.0.1:$HUB_PORT}"
LOG_DIR="$SERVICE_ROOT/logs"; RUN_DIR="$SERVICE_ROOT/run"
TOKEN_FILE="${MULTI_AGENT_HUB_TOKEN_FILE:-$SERVICE_ROOT/hub.token}"
HUB_DB="$SERVICE_ROOT/hub.db"; DATA_DB="$SERVICE_ROOT/data.db"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}" PYTHONUNBUFFERED=1
mkdir -p "$SERVICE_ROOT" "$LOG_DIR" "$RUN_DIR"; umask 077
PY="${MULTI_AGENT_PYTHON:-$(command -v python3 2>/dev/null || true)}"
for c in "$PY" /data/dsh/home/123/py312/bin/python3.12 "$ROOT/.venv/bin/python3" "$HOME/.venv/bin/python3"; do
  [ -n "$c" ] && [ -x "$c" ] && "$c" -c 'import sqlite3' >/dev/null 2>&1 && { PY="$c"; break; }
done
[ -n "$PY" ] || { echo '找不到可用 Python' >&2; exit 127; }
pidfile(){ printf '%s/%s.pid' "$RUN_DIR" "$1"; }
logfile(){ printf '%s/%s.log' "$LOG_DIR" "$1"; }
running(){ [ -f "$(pidfile "$1")" ] && kill -0 "$(cat "$(pidfile "$1")")" 2>/dev/null; }
start_one(){ local name="$1"; shift; running "$name" && { echo "[skip] $name"; return 0; }; rm -f "$(pidfile "$name")"; nohup "$@" >> "$(logfile "$name")" 2>&1 & echo $! > "$(pidfile "$name")"; sleep 0.5; kill -0 "$(cat "$(pidfile "$name")")" 2>/dev/null || { echo "[fail] $name"; tail -30 "$(logfile "$name")" >&2; return 1; }; echo "[ok] $name pid=$(cat "$(pidfile "$name")")"; }
ensure_token(){ if [ -n "${MULTI_AGENT_HUB_TOKEN:-}" ]; then TOKEN="$MULTI_AGENT_HUB_TOKEN"; elif [ -f "$TOKEN_FILE" ]; then TOKEN="$(cat "$TOKEN_FILE")"; else TOKEN="$("$PY" -c 'import secrets; print(secrets.token_urlsafe(24))')"; printf '%s\n' "$TOKEN" > "$TOKEN_FILE"; chmod 600 "$TOKEN_FILE"; fi; }
wait_health(){ "$PY" - "$HUB_URL" <<'PY'
import sys,time,urllib.request
for _ in range(40):
    try:
        with urllib.request.urlopen(sys.argv[1].rstrip('/')+'/healthz', timeout=1.5) as r:
            if r.status==200: print('Hub healthz ok'); raise SystemExit(0)
    except Exception: time.sleep(0.5)
print('Hub 健康检查失败', file=sys.stderr); raise SystemExit(1)
PY
}
start_core(){ ensure_token; export MULTI_AGENT_HUB_URL="$HUB_URL" MULTI_AGENT_HUB_TOKEN="$TOKEN"; echo "Core: $ROOT"; echo "Service: $SERVICE_ROOT"; start_one hub "$PY" -m multi_agent.cli serve --host "$HUB_HOST" --port "$HUB_PORT" --db "$HUB_DB" --token "$TOKEN"; wait_health; start_one db "$PY" -m multi_agent.cli db --hub "$HUB_URL" --id db-manager --db-path "$DATA_DB" --token "$TOKEN"; sleep 1; start_one coordinator "$PY" -m multi_agent.cli coordinator --hub "$HUB_URL" --id coordinator --db-path "$DATA_DB" --token "$TOKEN"; echo "核心服务已启动（不含任何 App）；Hub: $HUB_URL"; }
stop_core(){ local n pid; for n in coordinator db hub; do p="$(pidfile "$n")"; [ -f "$p" ] || continue; pid="$(cat "$p")"; kill "$pid" 2>/dev/null || true; for _ in 1 2 3 4 5 6 7 8 9 10; do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done; kill -9 "$pid" 2>/dev/null || true; echo "[stopped] $n pid=$pid"; rm -f "$p"; done; }
status_core(){ local n p; for n in hub db coordinator; do p="$(pidfile "$n")"; if [ -f "$p" ] && kill -0 "$(cat "$p")" 2>/dev/null; then echo "$n running pid=$(cat "$p")"; else echo "$n stopped"; fi; done; }
case "${1:-}" in
  start) start_core ;;
  stop) stop_core ;;
  status) status_core ;;
  token) ensure_token; printf '%s\n' "$TOKEN" ;;
  logs) for n in hub db coordinator; do f="$(logfile "$n")"; [ -f "$f" ] && { echo "===== $n ====="; tail -n "${2:-40}" "$f"; }; done ;;
  foreground) start_core; trap 'stop_core; exit 0' INT TERM; while :; do for n in hub db coordinator; do running "$n" || { echo "[foreground] $n exited" >&2; stop_core; exit 1; }; done; sleep 5; done ;;
  *) echo "用法: $0 {start|stop|status|token|logs|foreground}" >&2; exit 2 ;;
esac
