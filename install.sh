#!/bin/bash
# Direct install: run LocalLLMProxy as a background service on this machine (macOS: launchd, Linux: systemd --user).
# For Docker use docker-compose.yml instead (see README.md). Safe to re-run: it updates in place and restarts.
# Needs only python3 (3.9+); no packages, no internet at runtime. Optional: the cloud features (paid models behind
# the privacy gatekeeper) need the `cryptography` package; PDF attachments need poppler (pdftoppm, pdftotext).
#
#   ./install.sh                 # port from config/config.json (8000 by default)
#   ./install.sh --port 8080     # serve on another port
#
# Runs app/proxy.py from this folder. Routing settings changed on the dashboard are saved in the data folder:
#   macOS: ~/Library/Application Support/LocalLLMProxy     Linux: ~/.local/share/localllmproxy
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
PORT=""
while [ $# -gt 0 ]; do
  case "$1" in
    --port) PORT="$2"; shift 2 ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "unknown option: $1"; exit 1 ;;
  esac
done
say() { printf '\n>> %s\n' "$*"; }
die() { printf '\n!! %s\n' "$*" >&2; exit 1; }

PY="$(command -v python3 || true)"
[ -x /usr/bin/python3 ] && PY=/usr/bin/python3
[ -n "$PY" ] && "$PY" -c 'import sys; assert sys.version_info >= (3, 9)' 2>/dev/null \
  || die "Needs python3 3.9 or newer (macOS: xcode-select --install; Linux: install python3 from your package manager)."

CFG="$DIR/config/config.json"
mkdir -p "$DIR/config"
# Old (pre-3.0) direct installs kept config.json next to proxy.py: move it into config/.
if [ ! -f "$CFG" ] && [ -f "$DIR/config.json" ]; then mv "$DIR/config.json" "$CFG"; say "Moved config.json to config/config.json"; fi
[ -f "$CFG" ] || { printf '{\n  "listen_port": 8000\n}\n' > "$CFG"; say "Created config/config.json. Add your machines on the dashboard (or see config/config.example.json)."; }
if [ -n "$PORT" ]; then
  "$PY" - "$CFG" "$PORT" <<'EOF'
import json, sys
p, port = sys.argv[1], int(sys.argv[2])
c = json.load(open(p)); c["listen_port"] = port; json.dump(c, open(p, "w"), indent=2)
EOF
fi
PORT="$("$PY" -c "import json;print(json.load(open('$CFG')).get('listen_port', 8000))")"

if ! "$PY" -c 'import cryptography' 2>/dev/null; then
  say "Note: cloud models stay off until you install the cryptography package for $PY:
   $PY -m pip install --user cryptography      and set PROXY_VAULT_KEY + an admin key (see docs/CLOUD.md)"
fi
command -v pdftoppm >/dev/null || say "Note: PDF attachments need poppler (macOS: brew install poppler; Debian/Ubuntu: apt install poppler-utils)"

say "Running the tests (fake machines, 10 to 20 minutes)"
( cd "$DIR/app" && LLMPROXY_TEST_BROWSER=none "$PY" -W ignore -m unittest discover -s tests 2>&1 | tail -3 ) | tee /dev/stderr | grep -q "^OK" \
  || die "Tests failed: not installing. Details: cd \"$DIR/app\" && $PY -m unittest discover -s tests -v"

case "$(uname -s)" in
  Darwin)
    LABEL=com.localllm.proxy
    PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
    LOGS="$HOME/Library/Logs/LocalLLMProxy"
    mkdir -p "$LOGS" "$HOME/Library/LaunchAgents"
    cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>$LABEL</string>
    <key>ProgramArguments</key><array><string>$PY</string><string>$DIR/app/proxy.py</string></array>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>StandardOutPath</key><string>$LOGS/proxy.log</string>
    <key>StandardErrorPath</key><string>$LOGS/proxy.log</string>
</dict>
</plist>
EOF
    launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$PLIST"
    STOP="launchctl bootout gui/\$(id -u)/$LABEL"
    ;;
  Linux)
    command -v systemctl >/dev/null || die "systemd not found. Run it yourself instead:  $PY $DIR/app/proxy.py"
    UNIT="$HOME/.config/systemd/user/localllmproxy.service"
    mkdir -p "$(dirname "$UNIT")"
    cat > "$UNIT" <<EOF
[Unit]
Description=LocalLLMProxy (routes requests to local LLM machines)
After=network-online.target

[Service]
ExecStart=$PY $DIR/app/proxy.py
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
EOF
    systemctl --user daemon-reload
    systemctl --user enable --now localllmproxy.service
    systemctl --user restart localllmproxy.service
    # keep running after logout / start at boot without a login
    loginctl enable-linger "$USER" 2>/dev/null || echo "   (to start at boot without logging in: sudo loginctl enable-linger $USER)"
    STOP="systemctl --user stop localllmproxy"
    ;;
  *) die "Unsupported OS. Run it yourself:  $PY $DIR/app/proxy.py" ;;
esac

say "Waiting for the proxy"
for _ in $(seq 1 30); do
  if curl -s -o /dev/null "localhost:$PORT/api/state"; then
    HOST="$(hostname -s 2>/dev/null || hostname)"
    case "$(uname -s)" in Darwin) DATA="$HOME/Library/Application Support/LocalLLMProxy" ;; *) DATA="${XDG_DATA_HOME:-$HOME/.local/share}/localllmproxy" ;; esac
    KEYNOTE="the admin_key in config/config.json"
    if [ -f "$DATA/admin_key" ] && ! "$PY" -c "import json,sys;sys.exit(not json.load(open('$CFG')).get('admin_key'))"; then KEYNOTE="cat \"$DATA/admin_key\""; fi
    say "LocalLLMProxy is running
   Dashboard:  http://localhost:$PORT/dashboard
   Admin key:  $KEYNOTE   (to sign in on the dashboard)
   Chat:       http://localhost:$PORT/
   API:        http://$HOST.local:$PORT/v1   (point your apps here; leave out \"model\" to use the default chain)
   Stop:       $STOP"
    exit 0
  fi
  sleep 1
done
die "The proxy did not start. Check the log (macOS: ~/Library/Logs/LocalLLMProxy/proxy.log, Linux: journalctl --user -u localllmproxy)."
