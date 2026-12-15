#!/bin/sh
# Hyperdrive: type fast and messy, run many agents in parallel. Starts its own daemon.
exec "${GODOT:-/Applications/Godot.app/Contents/MacOS/Godot}" --path "$(dirname "$0")" "$@" >/tmp/cove-hyperdrive-window.log 2>&1
