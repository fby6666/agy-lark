#!/usr/bin/env bash
set -euo pipefail

TARGET_DIR="${AGY_LARK_HOME:-$HOME/.agy-lark}"
HOOKS_FILE="$HOME/.gemini/config/hooks.json"
LABEL="${AGY_LARK_LABEL:-com.agy-lark.bridge}"
OS_NAME="$(uname -s)"
UID_NUM="$(id -u)"

echo "==> Stopping background service..."
if [[ "$OS_NAME" == "Darwin" ]]; then
  PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
  launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
elif [[ "$OS_NAME" == "Linux" ]]; then
  systemctl --user disable --now agy-lark.service 2>/dev/null || true
  rm -f "$HOME/.config/systemd/user/agy-lark.service"
  systemctl --user daemon-reload 2>/dev/null || true
fi

if [[ -f "$HOOKS_FILE" ]]; then
  echo "==> Removing agy-lark-report entry from $HOOKS_FILE..."
  python3 - "$HOOKS_FILE" <<'PY'
import json, sys
from pathlib import Path

p = Path(sys.argv[1])
try:
    data = json.loads(p.read_text(encoding="utf-8"))
except Exception:
    sys.exit(0)
if isinstance(data, dict) and "agy-lark-report" in data:
    del data["agy-lark-report"]
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
fi

echo "==> Done. Local data/config in $TARGET_DIR was kept (run 'rm -rf $TARGET_DIR' to delete completely)."
