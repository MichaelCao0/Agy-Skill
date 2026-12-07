#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PORT="${CLUSTER_DASHBOARD_PORT:-8877}"
METRICS_PORT="${CLUSTER_DASHBOARD_TUNNEL_METRICS_PORT:-20248}"
ACTIVE_INTERVAL="${CLUSTER_DASHBOARD_INTERVAL:-15}"
IDLE_INTERVAL="${CLUSTER_DASHBOARD_IDLE_INTERVAL:-60}"
IDLE_AFTER="${CLUSTER_DASHBOARD_IDLE_AFTER:-120}"
MAX_LOG_BYTES="${CLUSTER_DASHBOARD_MAX_LOG_BYTES:-5242880}"
MAX_LOG_BACKUPS="${CLUSTER_DASHBOARD_LOG_BACKUPS:-3}"
TMUX_BIN="$(command -v tmux || echo "$HOME/.pixi/bin/tmux")"
CLOUDFLARED_BIN="$(command -v cloudflared || echo "$HOME/.local/bin/cloudflared")"
BOT_PYTHON="$DIR/.venv/bin/python"
CFG_FILE="${CLUSTER_DASHBOARD_CONFIG:-$HOME/.local/state/cluster-dashboard/config.json}"

detect_namespace() {
  if [[ -n "${KUBE_USER_NAMESPACE:-}" ]]; then
    echo "$KUBE_USER_NAMESPACE"
    return 0
  fi
  local ns
  ns="$(env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u all_proxy -u ALL_PROXY kubectl config view --minify --output 'jsonpath={..namespace}' 2>/dev/null || true)"
  echo "${ns:-default}"
}

NS="$(detect_namespace)"

TMUX_SOCK="cluster-dashboard"
TMUX_WEB="web"
TMUX_TUNNEL="tunnel"
TMUX_FEISHU="feishu"

VAR_DIR="$DIR/var"
LOG_FILE="$VAR_DIR/server.log"
TUNNEL_LOG="$VAR_DIR/tunnel.log"
FEISHU_LOG="$VAR_DIR/feishu.log"
mkdir -p "$VAR_DIR"

read_cfg_field() {
  local key="$1"
  if [[ -f "$CFG_FILE" ]]; then
    python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); v=d.get(sys.argv[2]); print((str(v) if v is not None else "").strip())' "$CFG_FILE" "$key" 2>/dev/null || true
  fi
}

read_path_token() {
  if [[ -n "${CLUSTER_DASHBOARD_PATH_TOKEN:-}" ]]; then
    echo "$CLUSTER_DASHBOARD_PATH_TOKEN"
  else
    read_cfg_field "path_token"
  fi
}

resolve_tunnel_mode() {
  if [[ -n "${CLUSTER_DASHBOARD_TUNNEL_MODE:-}" ]]; then
    echo "$CLUSTER_DASHBOARD_TUNNEL_MODE"
    return 0
  fi
  local mode token ptoken
  mode="$(read_cfg_field "tunnel_mode")"
  if [[ -n "$mode" ]]; then
    echo "$mode"
    return 0
  fi
  token="$(read_cfg_field "tunnel_token")"
  if [[ -n "$token" ]]; then
    echo "named"
    return 0
  fi
  ptoken="$(read_cfg_field "path_token")"
  if [[ -n "$ptoken" ]]; then
    echo "quick"
    return 0
  fi
  echo "off"
}

feishu_configured() {
  local app_id app_secret
  app_id="$(read_cfg_field "app_id")"
  app_secret="$(read_cfg_field "app_secret")"
  [[ -n "$app_id" && -n "$app_secret" ]]
}

rotate_one() {
  local f="$1"
  [[ -f "$f" ]] || return 0
  local size
  size="$(wc -c < "$f" 2>/dev/null || echo 0)"
  if (( size < MAX_LOG_BYTES )); then
    return 0
  fi
  local i
  for (( i = MAX_LOG_BACKUPS; i >= 2; i-- )); do
    local prev=$((i - 1))
    [[ -f "${f}.${prev}" ]] && mv -f "${f}.${prev}" "${f}.${i}"
  done
  mv -f "$f" "${f}.1"
  : > "$f"
}

rotate_log() {
  rotate_one "$LOG_FILE"
  rotate_one "$TUNNEL_LOG"
  rotate_one "$FEISHU_LOG"
}

kill_session() {
  local sess="$1"
  if [[ -x "$TMUX_BIN" ]] && "$TMUX_BIN" -L "$TMUX_SOCK" has-session -t "$sess" 2>/dev/null; then
    "$TMUX_BIN" -L "$TMUX_SOCK" kill-session -t "$sess" || true
  fi
}

stop_existing() {
  kill_session "$TMUX_WEB"
  kill_session "$TMUX_TUNNEL"
  kill_session "$TMUX_FEISHU"
  pkill -f "[p]ython3 .*${DIR}/server\.py" 2>/dev/null || true
  pkill -f "${DIR}/feishu_bot\.py" 2>/dev/null || true
  pkill -f "[c]loudflared .*127\.0\.0\.1:(${PORT}|${METRICS_PORT})" 2>/dev/null || true
  sleep 0.6
}

start_web() {
  if [[ -x "$TMUX_BIN" ]] && "$TMUX_BIN" -L "$TMUX_SOCK" has-session -t "$TMUX_WEB" 2>/dev/null; then
    return 0
  fi
  local token
  token="$(read_path_token)"
  local token_arg=""
  if [[ -n "$token" ]]; then
    token_arg="--path-token '$token'"
  fi
  local runner="while true; do '$DIR/daemon.sh' rotate; env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u all_proxy -u ALL_PROXY python3 '$DIR/server.py' --port '$PORT' --namespace '$NS' --interval '$ACTIVE_INTERVAL' --idle-interval '$IDLE_INTERVAL' --idle-after '$IDLE_AFTER' $token_arg >> '$LOG_FILE' 2>&1; echo \"[\$(date -Is)] server exited, restarting in 3s...\" >> '$LOG_FILE' 2>&1; sleep 3; done"
  if [[ -x "$TMUX_BIN" ]]; then
    "$TMUX_BIN" -L "$TMUX_SOCK" new-session -d -s "$TMUX_WEB" -c "$DIR" "/bin/bash -lc $(printf '%q' "$runner")"
  else
    nohup /bin/bash -lc "$runner" >/dev/null 2>&1 &
  fi
}

start_tunnel() {
  local mode
  mode="$(resolve_tunnel_mode)"
  if [[ "$mode" == "off" || "$mode" == "none" || "$mode" == "false" ]]; then
    return 0
  fi
  if [[ ! -x "$CLOUDFLARED_BIN" ]]; then
    echo "WARN: cloudflared not found, skipping tunnel (mode=$mode)" >&2
    return 0
  fi
  if [[ -x "$TMUX_BIN" ]] && "$TMUX_BIN" -L "$TMUX_SOCK" has-session -t "$TMUX_TUNNEL" 2>/dev/null; then
    return 0
  fi
  local runner
  if [[ "$mode" == "named" ]]; then
    local ttoken
    ttoken="$(read_cfg_field "tunnel_token")"
    if [[ -z "$ttoken" ]]; then
      echo "WARN: tunnel_mode=named but tunnel_token is empty in $CFG_FILE, skipping tunnel" >&2
      return 0
    fi
    runner="while true; do TOKEN=\"\$(python3 -c 'import json,sys; print((json.load(open(sys.argv[1])).get(\"tunnel_token\") or \"\").strip())' '$CFG_FILE' 2>/dev/null || true)\"; TUNNEL_TOKEN=\"\$TOKEN\" GODEBUG=http2client=0 '$CLOUDFLARED_BIN' tunnel --no-autoupdate --protocol http2 --metrics '127.0.0.1:${METRICS_PORT}' run >> '$TUNNEL_LOG' 2>&1; echo \"[\$(date -Is)] named tunnel exited, restarting in 15s...\" >> '$TUNNEL_LOG' 2>&1; sleep 15; done"
  else
    runner="while true; do GODEBUG=http2client=0 '$CLOUDFLARED_BIN' tunnel --no-autoupdate --protocol http2 --metrics '127.0.0.1:${METRICS_PORT}' --url 'http://127.0.0.1:${PORT}' >> '$TUNNEL_LOG' 2>&1; echo \"[\$(date -Is)] tunnel exited, restarting in 60s...\" >> '$TUNNEL_LOG' 2>&1; sleep 60; done"
  fi
  if [[ -x "$TMUX_BIN" ]]; then
    "$TMUX_BIN" -L "$TMUX_SOCK" new-session -d -s "$TMUX_TUNNEL" -c "$DIR" "/bin/bash -lc $(printf '%q' "$runner")"
  else
    nohup /bin/bash -lc "$runner" >/dev/null 2>&1 &
  fi
}

start_feishu() {
  if [[ ! -f "$CFG_FILE" || ! -x "$BOT_PYTHON" || ! -f "$DIR/feishu_bot.py" ]]; then
    return 0
  fi
  if ! feishu_configured; then
    return 0
  fi
  if [[ -x "$TMUX_BIN" ]] && "$TMUX_BIN" -L "$TMUX_SOCK" has-session -t "$TMUX_FEISHU" 2>/dev/null; then
    return 0
  fi
  local runner="while true; do '$BOT_PYTHON' '$DIR/feishu_bot.py' --config '$CFG_FILE' --dashboard-url 'http://127.0.0.1:${PORT}' --tunnel-metrics-url 'http://127.0.0.1:${METRICS_PORT}' >> '$FEISHU_LOG' 2>&1; echo \"[\$(date -Is)] feishu_bot exited, restarting in 5s...\" >> '$FEISHU_LOG' 2>&1; sleep 5; done"
  if [[ -x "$TMUX_BIN" ]]; then
    "$TMUX_BIN" -L "$TMUX_SOCK" new-session -d -s "$TMUX_FEISHU" -c "$DIR" "/bin/bash -lc $(printf '%q' "$runner")"
  else
    nohup /bin/bash -lc "$runner" >/dev/null 2>&1 &
  fi
}

start_daemon() {
  rotate_log
  start_web
  start_tunnel
  start_feishu
  sleep 2
  status_daemon
}

status_daemon() {
  local pid tpid fpid mode host fixed token pub_url
  pid="$(pgrep -f "python3 .*${DIR}/server\.py" | head -n 1 || true)"
  tpid="$(pgrep -f "cloudflared .*127\.0\.0\.1:(${PORT}|${METRICS_PORT})" | head -n 1 || true)"
  fpid="$(pgrep -f "${DIR}/feishu_bot\.py" | head -n 1 || true)"
  mode="$(resolve_tunnel_mode)"

  if [[ -n "$pid" ]]; then
    echo "$pid" > "$VAR_DIR/server.pid"
    echo "WEB:    RUNNING (pid=$pid, ns=$NS, url=http://127.0.0.1:$PORT)"
  else
    echo "WEB:    STOPPED"
  fi

  if [[ -n "$tpid" ]]; then
    token="$(read_path_token)"
    fixed="$(read_cfg_field "public_base_url")"
    fixed="${fixed%/}"
    if [[ -n "$fixed" ]]; then
      if [[ -n "$token" ]]; then
        pub_url="${fixed}/d/${token}/"
      else
        pub_url="${fixed}/"
      fi
      echo "TUNNEL: RUNNING (pid=$tpid, mode=$mode, url=$pub_url)"
    else
      host="$(curl --noproxy '*' -fsS --max-time 2 "http://127.0.0.1:${METRICS_PORT}/quicktunnel" 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin).get("hostname",""))' 2>/dev/null || true)"
      if [[ -n "$host" ]]; then
        if [[ -n "$token" ]]; then
          pub_url="https://${host}/d/${token}/"
        else
          pub_url="https://${host}/"
        fi
        echo "TUNNEL: RUNNING (pid=$tpid, mode=$mode, url=$pub_url)"
      else
        echo "TUNNEL: RUNNING (pid=$tpid, mode=$mode, url=connecting...)"
      fi
    fi
  else
    echo "TUNNEL: STOPPED (mode=$mode)"
  fi

  if [[ -n "$fpid" ]]; then
    echo "FEISHU: RUNNING (pid=$fpid, log=$FEISHU_LOG)"
  else
    echo "FEISHU: STOPPED (optional)"
  fi

  [[ -n "$pid" ]]
}

case "${1:-start}" in
  start)   start_daemon ;;
  stop)    stop_existing; echo "STOPPED" ;;
  restart) stop_existing; start_daemon ;;
  status)  status_daemon ;;
  rotate)  rotate_log ;;
  *) echo "Usage: $0 {start|stop|restart|status|rotate}" >&2; exit 2 ;;
esac
