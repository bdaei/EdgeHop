#!/bin/bash
# Start EdgeHop automatically when you log in to this Mac.
#
#   scripts/autostart-mac.sh            install and start now
#   scripts/autostart-mac.sh --remove   uninstall
#
# EdgeHop is started inside Terminal on purpose: Terminal is the app that
# holds the Accessibility permission. A bare launchd job counts as a separate
# app and is not trusted to post input events.
set -e
LABEL=local.edgehop
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
RUNNER="$HOME/EdgeHop.command"
SCRIPT="$(cd "$(dirname "$0")/.." && pwd)/edgehop_mac.py"

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
if [ "$1" = "--remove" ]; then
    rm -f "$PLIST" "$RUNNER"
    pkill -f edgehop_mac.py 2>/dev/null || true
    echo "EdgeHop will no longer start at login."
    exit 0
fi

[ -f "$SCRIPT" ] || { echo "Cannot find $SCRIPT" >&2; exit 1; }

cat > "$RUNNER" <<RUNNER_EOF
#!/bin/bash
# Started at login by $PLIST. Keeps EdgeHop running.
pgrep -f edgehop_mac.py >/dev/null && exit 0
printf '\033]0;EdgeHop\007'
while true; do /usr/bin/python3 "$SCRIPT" $*; sleep 2; done
RUNNER_EOF
chmod +x "$RUNNER"

mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>/usr/bin/open</string><string>-g</string><string>-a</string><string>Terminal</string><string>$RUNNER</string></array>
  <key>RunAtLoad</key><true/>
</dict></plist>
PLIST_EOF

launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "EdgeHop now starts at login, in a Terminal window titled EdgeHop."
