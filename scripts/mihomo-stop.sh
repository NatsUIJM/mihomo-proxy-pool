#!/usr/bin/env bash
set -euo pipefail

DIR="${MIHOMO_DIR:-$HOME/.config/mihomo}"
if [ -f "$DIR/mihomo.pid" ]; then
  PID="$(cat "$DIR/mihomo.pid")"
  if kill -0 "$PID" 2>/dev/null; then
    kill "$PID"
    echo "Stopped mihomo PID $PID"
  else
    echo "PID $PID is not running"
  fi
  rm -f "$DIR/mihomo.pid"
else
  echo "No PID file found at $DIR/mihomo.pid" >&2
  exit 1
fi
