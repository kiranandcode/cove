#!/bin/sh
# Install the agent census as a launchd agent on this Mac: agent-census.py every
# 5 minutes (and at login), logging to /tmp/agent-census.log. Runs the scripts
# from this checkout, so a `git pull` updates them. Idempotent; run it again after
# moving the checkout.
#
#   cove/census/install-macos.sh            install (or reinstall) and start it
#   cove/census/install-macos.sh --remove   stop and remove it
#
# Then prints the hook snippet for ~/.claude/settings.json (not edited here).
set -eu
here=$(cd "$(dirname "$0")" && pwd -P)
label=me.kirancodes.agent-census
plist=$HOME/Library/LaunchAgents/$label.plist
python=/usr/bin/python3   # 3.9+, has zoneinfo; launchd's PATH has no homebrew

launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
if [ "${1:-}" = "--remove" ]; then
  rm -f "$plist"
  echo "removed $label"
  exit 0
fi
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/.local/state/agent-census"
cat > "$plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key>
  <array>
    <string>$python</string>
    <string>$here/agent-census.py</string>
  </array>
  <key>StartInterval</key><integer>300</integer>
  <key>RunAtLoad</key><true/>
  <key>ProcessType</key><string>Background</string>
  <key>LowPriorityIO</key><true/>
  <key>Nice</key><integer>10</integer>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin</string>
  </dict>
  <key>StandardOutPath</key><string>/tmp/agent-census.log</string>
  <key>StandardErrorPath</key><string>/tmp/agent-census.log</string>
</dict>
</plist>
EOF
launchctl bootstrap "gui/$(id -u)" "$plist"
echo "installed $label: $here/agent-census.py every 5 min, log /tmp/agent-census.log"
echo
"$here/hook-snippet.sh"
