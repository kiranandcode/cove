#!/usr/bin/env bash
# Start (or restart) the remote-termling relay + auto-viewer, if wwid is
# installed. Idempotent — safe to call on every Cove launch. Both depend on
# cove-kitty (not Godot), so they keep running across Godot reloads. The relay
# publishes THIS machine's termlings; the auto-viewer mirrors every sync peer's
# termlings back as read-only shadows. No-op (not an error) when wwid is absent.
set -uo pipefail

APP="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# The autopilot watcher (cove-autopilot.py): opens a termling for each agent the
# devbox's autopilot starts. One instance (it holds a lock), so starting it on
# every launch is safe; like the relay it needs only kitty, not Godot.
nohup python3 "$APP/cove-autopilot.py" >>/tmp/cove-autopilot.log 2>&1 &
# The agent census (census/agent-census.py): reports this Mac's agent sessions to
# the dashboard every 5 min and types re-wakes into termlings. Started here, not by
# launchd, because launchd jobs can't read ~/Documents. One instance (loop lock).
nohup python3 "$APP/census/agent-census.py" --loop 300 >>/tmp/agent-census.log 2>&1 &
if ! command -v wwid >/dev/null 2>&1; then
    echo "cove: wwid not installed — remote termlings off (build what-was-I-doing)" >&2
    exit 0
fi
WWID="$(command -v wwid)"

pkill -f cove-relay.sh 2>/dev/null || true
# Replace legacy auto-viewers on upgrade. Current viewers arbitrate startup
# with flock and can finish an in-flight launch across a Cove restart.
if [ -f "${KITTY_COVE_DIR:-/tmp/cove}/remote-auto.pid" ]; then
    pkill -f cove-remote-auto.sh 2>/dev/null || true
fi
sleep 0.3

WWID="$WWID" nohup "$APP/cove-relay.sh"       >/tmp/cove-relay.log 2>&1 &
WWID="$WWID" nohup "$APP/cove-remote-auto.sh"  >/tmp/cove-remote-auto.log 2>&1 &
echo "cove: remote termlings up — relay + auto-viewer (peers mirrored as shadows)"
