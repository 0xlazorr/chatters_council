#!/usr/bin/env bash
set -euo pipefail

SERVICE_NAME="chatters-council"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"

if [ -x "$REPO_DIR/venv/bin/python" ]; then
    PYTHON_BIN="$REPO_DIR/venv/bin/python"
elif [ -x "$REPO_DIR/.venv/bin/python" ]; then
    PYTHON_BIN="$REPO_DIR/.venv/bin/python"
else
    PYTHON_BIN="$(command -v python3)"
fi

ACTION="${1:-install}"
OS_NAME="$(uname -s)"

if [ "$OS_NAME" = "Linux" ]; then
    UNIT_DIR="$HOME/.config/systemd/user"
    UNIT_FILE="$UNIT_DIR/${SERVICE_NAME}.service"

    case "$ACTION" in
        install)
            mkdir -p "$UNIT_DIR"
            cat > "$UNIT_FILE" <<EOF
[Unit]
Description=Chatters Council Multi-Agent Telegram Service (Owner Self-Hosted)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$REPO_DIR
ExecStart=$PYTHON_BIN $REPO_DIR/server.py
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
EOF
            systemctl --user daemon-reload
            systemctl --user enable --now "${SERVICE_NAME}.service"
            echo "Installed and started systemd user service: ${SERVICE_NAME}.service"
            echo "To keep the service running after logout, run: loginctl enable-linger \"\$USER\""
            ;;
        --status|status)
            systemctl --user status "${SERVICE_NAME}.service" --no-pager
            ;;
        --uninstall|uninstall)
            systemctl --user disable --now "${SERVICE_NAME}.service" || true
            rm -f "$UNIT_FILE"
            systemctl --user daemon-reload
            echo "Removed ${SERVICE_NAME}.service"
            ;;
        *)
            echo "Usage: $0 [install|--status|--uninstall]"
            exit 1
            ;;
    esac
elif [ "$OS_NAME" = "Darwin" ]; then
    PLIST_DIR="$HOME/Library/LaunchAgents"
    PLIST_FILE="$PLIST_DIR/com.0xlazorr.${SERVICE_NAME}.plist"
    LOG_DIR="$REPO_DIR/logs"

    case "$ACTION" in
        install)
            mkdir -p "$PLIST_DIR" "$LOG_DIR"
            cat > "$PLIST_FILE" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.0xlazorr.${SERVICE_NAME}</string>
    <key>ProgramArguments</key>
    <array>
        <string>${PYTHON_BIN}</string>
        <string>${REPO_DIR}/server.py</string>
    </array>
    <key>WorkingDirectory</key>
    <string>${REPO_DIR}</string>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>${LOG_DIR}/service.out.log</string>
    <key>StandardErrorPath</key>
    <string>${LOG_DIR}/service.err.log</string>
</dict>
</plist>
EOF
            launchctl unload "$PLIST_FILE" 2>/dev/null || true
            launchctl load -w "$PLIST_FILE"
            echo "Installed and started LaunchAgent: com.0xlazorr.${SERVICE_NAME}"
            ;;
        --status|status)
            launchctl list | grep "com.0xlazorr.${SERVICE_NAME}" || echo "Service not loaded"
            ;;
        --uninstall|uninstall)
            launchctl unload -w "$PLIST_FILE" 2>/dev/null || true
            rm -f "$PLIST_FILE"
            echo "Removed LaunchAgent: com.0xlazorr.${SERVICE_NAME}"
            ;;
        *)
            echo "Usage: $0 [install|--status|--uninstall]"
            exit 1
            ;;
    esac
else
    echo "Unsupported OS: $OS_NAME. Run ./start.sh directly."
    exit 1
fi
