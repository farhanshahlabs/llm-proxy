#!/bin/bash
# Stop and remove the directly installed LocalLLMProxy service (not Docker). Keeps this folder, config/ and the data folder
# (routing settings, request history). Add --purge to delete the data folder too.
set -euo pipefail
case "$(uname -s)" in
  Darwin)
    launchctl bootout "gui/$(id -u)/com.localllm.proxy" 2>/dev/null && echo ">> service stopped" || echo ">> service was not running"
    rm -f "$HOME/Library/LaunchAgents/com.localllm.proxy.plist"
    DATA="$HOME/Library/Application Support/LocalLLMProxy" ;;
  Linux)
    systemctl --user disable --now localllmproxy.service 2>/dev/null && echo ">> service stopped" || echo ">> service was not running"
    rm -f "$HOME/.config/systemd/user/localllmproxy.service"
    systemctl --user daemon-reload 2>/dev/null || true
    DATA="${XDG_DATA_HOME:-$HOME/.local/share}/localllmproxy" ;;
esac
if [ "${1:-}" = "--purge" ]; then rm -rf "$DATA"; echo ">> deleted $DATA"; fi
echo ">> done"
