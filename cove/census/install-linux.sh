#!/bin/sh
# Install the agent census on a Linux host (aws-dev, the Framework) as a systemd
# --user timer: agent-census.py every 5 minutes, logging to the journal
# (`journalctl --user -u agent-census`). Run it on the host, from a checkout or a
# copy of this directory:
#
#   scp -r cove/census aws-dev:/tmp/census && ssh aws-dev sh /tmp/census/install-linux.sh
#
# It copies the two scripts to ~/.local/share/agent-census/, so the copy it ran
# from can go. Sessions there run inside cove-remote, which the census types into
# with `cove-remote local-send` (build and install it with
# cove/remote/install-linux.sh HOST first). Set COVE_REMOTE=/path/to/cove-remote
# when it is not on PATH or in ~/.local/bin. Idempotent.
#
# For the timer to run while logged out: `loginctl enable-linger $USER` (once,
# may need sudo). --remove stops and removes it.
set -eu
here=$(cd "$(dirname "$0")" && pwd -P)
dest=$HOME/.local/share/agent-census
units=$HOME/.config/systemd/user

if [ "${1:-}" = "--remove" ]; then
  systemctl --user disable --now agent-census.timer 2>/dev/null || true
  rm -f "$units/agent-census.service" "$units/agent-census.timer"
  systemctl --user daemon-reload
  echo "removed agent-census"
  exit 0
fi
python=$(command -v python3)
remote=${COVE_REMOTE:-$(command -v cove-remote || true)}
mkdir -p "$dest" "$units" "$HOME/.local/state/agent-census"
cp "$here/agent-census.py" "$here/agent-budget-hook.py" "$here/hook-snippet.sh" "$dest/"
chmod +x "$dest"/*.py "$dest/hook-snippet.sh"
cat > "$units/agent-census.service" <<EOF
[Unit]
Description=Agent census: report agent sessions to the dashboard, wake limited ones

[Service]
Type=oneshot
ExecStart=$python $dest/agent-census.py
Nice=10
${remote:+Environment=COVE_REMOTE=$remote}
EOF
cat > "$units/agent-census.timer" <<EOF
[Unit]
Description=Agent census every 5 minutes

[Timer]
OnBootSec=1min
OnUnitActiveSec=5min
AccuracySec=30s

[Install]
WantedBy=timers.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now agent-census.timer
echo "installed agent-census.timer: $dest/agent-census.py every 5 min (journalctl --user -u agent-census)"
[ -n "$remote" ] || echo "warning: no cove-remote found; wakes will fail until COVE_REMOTE is set (rerun with it)"
echo
"$dest/hook-snippet.sh"
