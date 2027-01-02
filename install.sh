#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_DIR="${AGY_LARK_HOME:-$HOME/.agy-lark}"
HOOKS_FILE="$HOME/.gemini/config/hooks.json"
if [[ -n "${AGY_LARK_LABEL:-}" ]]; then
  LABEL="$AGY_LARK_LABEL"
elif [[ -f "$HOME/Library/LaunchAgents/com.boyufeng.agy-lark.plist" && ! -f "$HOME/Library/LaunchAgents/com.agy-lark.bridge.plist" ]]; then
  LABEL="com.boyufeng.agy-lark"
else
  LABEL="com.agy-lark.bridge"
fi
OS_NAME="$(uname -s)"

FORCE_CONFIG=0
SKIP_SERVICE=0
for arg in "$@"; do
  case "$arg" in
    --force-config) FORCE_CONFIG=1 ;;
    --no-service) SKIP_SERVICE=1 ;;
    -h|--help)
      echo "Usage: ./install.sh [--force-config] [--no-service]"
      exit 0
      ;;
  esac
done

echo "==> Checking prerequisites..."
AGY_BIN="$(command -v agy || true)"
LARK_BIN="$(command -v lark-cli || true)"
PY_BIN="$(command -v python3 || true)"

if [[ -z "$PY_BIN" ]]; then
  echo "ERROR: python3 not found." >&2
  exit 1
fi
if [[ -z "$AGY_BIN" ]]; then
  echo "ERROR: 'agy' (Antigravity CLI) not found in PATH." >&2
  exit 1
fi
if [[ -z "$LARK_BIN" ]]; then
  echo "ERROR: 'lark-cli' not found in PATH. Install via: brew install larksuite/tap/lark-cli (or npm i -g @larksuite/cli)" >&2
  exit 1
fi

echo "    agy      : $AGY_BIN"
echo "    lark-cli : $LARK_BIN"
echo "    python3  : $PY_BIN"

echo "==> Checking lark-cli auth status..."
AUTH_JSON="$("$LARK_BIN" auth status 2>&1 || true)"
OPEN_ID="$("$PY_BIN" - "$AUTH_JSON" <<'PY'
import json, sys
try:
    data = json.loads(sys.argv[1])
    uid = (data.get("identities") or {}).get("user", {}).get("openId", "")
    bot_ok = (data.get("identities") or {}).get("bot", {}).get("available", False)
    print(f"{uid}|{'1' if bot_ok else '0'}")
except Exception:
    print("|0")
PY
)"
USER_OPEN_ID="${OPEN_ID%%|*}"
BOT_OK="${OPEN_ID##*|}"

if [[ "$BOT_OK" != "1" ]]; then
  echo "WARNING: lark-cli bot identity is not ready."
  echo "         Run: lark-cli config init --new  (and enable bot + im.message.receive_v1)"
fi
if [[ -z "$USER_OPEN_ID" ]]; then
  echo "WARNING: Could not auto-detect your Feishu open_id from 'lark-cli auth status'."
  echo "         Edit $TARGET_DIR/config.json after install and fill in allowed_open_ids / notify_open_id."
  USER_OPEN_ID="ou_REPLACE_WITH_YOUR_OPEN_ID"
else
  echo "    open_id  : $USER_OPEN_ID (auto-detected)"
fi

echo "==> Installing scripts into $TARGET_DIR..."
mkdir -p "$TARGET_DIR/logs" "$TARGET_DIR/pdfs"
chmod 700 "$TARGET_DIR"
for f in common.py feishu_media.py stop_hook.py pre_tool_hook.py bridge.py watchdog_probe.py wake_session.py init_mission.py agy-lark; do
  cp "$REPO_DIR/src/$f" "$TARGET_DIR/$f"
done
chmod +x "$TARGET_DIR/stop_hook.py" "$TARGET_DIR/pre_tool_hook.py" "$TARGET_DIR/bridge.py" \
  "$TARGET_DIR/feishu_media.py" "$TARGET_DIR/watchdog_probe.py" "$TARGET_DIR/wake_session.py" \
  "$TARGET_DIR/init_mission.py" "$TARGET_DIR/agy-lark"

"$PY_BIN" -m py_compile "$TARGET_DIR/common.py" "$TARGET_DIR/feishu_media.py" \
  "$TARGET_DIR/stop_hook.py" "$TARGET_DIR/pre_tool_hook.py" "$TARGET_DIR/bridge.py" \
  "$TARGET_DIR/watchdog_probe.py" "$TARGET_DIR/wake_session.py" "$TARGET_DIR/init_mission.py"

if [[ ! -f "$TARGET_DIR/config.json" || "$FORCE_CONFIG" == "1" ]]; then
  echo "==> Writing $TARGET_DIR/config.json..."
  "$PY_BIN" - "$TARGET_DIR/config.json" "$USER_OPEN_ID" "$AGY_BIN" "$LARK_BIN" "$HOME" <<'PY'
import json, sys
from pathlib import Path

out_path, open_id, agy_bin, lark_bin, home = sys.argv[1:6]
scan_roots = [str(Path(home) / d) for d in ("Documents", "Projects", "Code", "workspace") if (Path(home) / d).is_dir()]
if not scan_roots:
    scan_roots = [home]

cfg = {
    "allowed_open_ids": [open_id],
    "notify_open_id": open_id,
    "default_project": "",
    "projects": {},
    "project_scan_roots": scan_roots,
    "agy_bin": agy_bin,
    "lark_bin": lark_bin,
    "default_perm_mode": "turbo",
    "default_approve_mode": "auto",
    "default_report_mode": "smart",
    "default_notify_mode": "tasks",
    "timezone_offset_hours": 8,
    "quiet_hours": {"enabled": True, "start_hour": 0, "end_hour": 8},
    "smart_pdf_threshold_chars": 680,
    "smart_pdf_threshold_lines": 12,
    "headless_heartbeat_sec": 45,
    "approval_timeout_sec": 285,
    "stop_hook_min_tool_calls": 1,
    "stop_hook_min_duration_sec": 15,
    "task_timeout_sec": 1800,
    "max_reply_chars": 3600,
}
with open(out_path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
    f.write("\n")
PY
else
  echo "==> Preserving existing $TARGET_DIR/config.json (pass --force-config to overwrite)"
fi
chmod 600 "$TARGET_DIR/config.json" 2>/dev/null || true
chmod 600 "$TARGET_DIR/state.db" "$TARGET_DIR/state.db-wal" "$TARGET_DIR/state.db-shm" 2>/dev/null || true

echo "==> Merging Antigravity global hooks (PreToolUse + Stop) into $HOOKS_FILE..."
mkdir -p "$(dirname "$HOOKS_FILE")"
"$PY_BIN" - "$HOOKS_FILE" "$PY_BIN" "$TARGET_DIR/stop_hook.py" "$TARGET_DIR/pre_tool_hook.py" <<'PY'
import json, sys
from pathlib import Path

hooks_path = Path(sys.argv[1])
py_bin, stop_hook, pre_hook = sys.argv[2], sys.argv[3], sys.argv[4]

data = {}
if hooks_path.is_file():
    try:
        data = json.loads(hooks_path.read_text(encoding="utf-8")) or {}
    except Exception:
        backup = hooks_path.with_suffix(".json.bak")
        backup.write_text(hooks_path.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"    Backed up invalid existing hooks.json to {backup}")
        data = {}

data["agy-lark-report"] = {
    "PreToolUse": [
        {
            "matcher": "run_command|write_file|edit_file",
            "hooks": [
                {
                    "type": "command",
                    "command": f"{py_bin} {pre_hook}",
                    "timeout": 300,
                }
            ],
        }
    ],
    "Stop": [
        {
            "type": "command",
            "command": f"{py_bin} {stop_hook}",
            "timeout": 35,
        }
    ],
}
hooks_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY

if [[ "$SKIP_SERVICE" == "1" ]]; then
  echo "==> Skipping background service installation (--no-service)."
  exit 0
fi

if [[ "$OS_NAME" == "Darwin" ]]; then
  UID_NUM="$(id -u)"
  for ALT_LABEL in com.boyufeng.agy-lark com.agy-lark.bridge; do
    if [[ "$ALT_LABEL" != "$LABEL" ]]; then
      launchctl bootout "gui/$UID_NUM/$ALT_LABEL" 2>/dev/null || true
    fi
  done
  PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
  echo "==> Installing macOS LaunchAgent: $PLIST"
  mkdir -p "$HOME/Library/LaunchAgents"
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PY_BIN</string>
    <string>$TARGET_DIR/bridge.py</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>HOME</key>
    <string>$HOME</string>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>5</integer>
  <key>StandardOutPath</key>
  <string>$TARGET_DIR/logs/launchd.out.log</string>
  <key>StandardErrorPath</key>
  <string>$TARGET_DIR/logs/launchd.err.log</string>
</dict>
</plist>
EOF
  AGY_LARK_LABEL="$LABEL" "$TARGET_DIR/agy-lark" restart
elif [[ "$OS_NAME" == "Linux" ]]; then
  UNIT_DIR="$HOME/.config/systemd/user"
  UNIT_FILE="$UNIT_DIR/agy-lark.service"
  echo "==> Installing Linux systemd user unit: $UNIT_FILE"
  mkdir -p "$UNIT_DIR"
  cat > "$UNIT_FILE" <<EOF
[Unit]
Description=Antigravity <-> Feishu/Lark Two-Way Bridge
After=network-online.target

[Service]
Type=simple
ExecStart=$PY_BIN $TARGET_DIR/bridge.py
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1
Environment=PATH=/usr/local/bin:/usr/bin:/bin

[Install]
WantedBy=default.target
EOF
  systemctl --user daemon-reload
  systemctl --user enable --now agy-lark.service
fi

echo ""
echo "✅ agy-lark installed successfully!"
echo "   Check status : $TARGET_DIR/agy-lark status"
echo "   View logs    : $TARGET_DIR/agy-lark logs"
echo "   In Feishu    : DM your bot with /status or /projects"
