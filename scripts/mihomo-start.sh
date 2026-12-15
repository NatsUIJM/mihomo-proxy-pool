#!/usr/bin/env bash
# Start the dedicated multi-exit mihomo instance (isolated from system proxy clients).
# Default ports: mixed-port 17700, external-controller 127.0.0.1:19090, per-node listeners 21000+i.
set -euo pipefail

DIR="${MIHOMO_DIR:-$HOME/.config/mihomo}"
BIN="${MIHOMO_BIN:-$HOME/bin/mihomo}"
API_PORT="${MIHOMO_API_PORT:-19090}"

mkdir -p "$DIR"

if [ ! -x "$BIN" ]; then
  echo "mihomo binary not found or not executable at: $BIN" >&2
  echo "Download MetaCubeX/mihomo v1.19.32 to $BIN (or set MIHOMO_BIN)." >&2
  exit 1
fi

if curl -sf --max-time 2 "http://127.0.0.1:${API_PORT}/version" >/dev/null 2>&1; then
  echo "mihomo already running on 127.0.0.1:${API_PORT}"
  exit 0
fi

if [ ! -f "$DIR/runtime.yaml" ]; then
  cat > "$DIR/runtime.yaml" <<YAML
mixed-port: 17700
external-controller: 127.0.0.1:${API_PORT}
mode: global
log-level: warning
allow-lan: false
YAML
fi

nohup "$BIN" -d "$DIR" -f "$DIR/runtime.yaml" >> "$DIR/mihomo.log" 2>&1 &
echo $! > "$DIR/mihomo.pid"
sleep 2
echo "PID: $(cat "$DIR/mihomo.pid")"
curl -s --max-time 5 "http://127.0.0.1:${API_PORT}/version" && echo
