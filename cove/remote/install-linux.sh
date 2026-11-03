#!/bin/sh
# Build cove-remote for a Linux host and install it there at the same path as
# this checkout's bin/cove-remote (the path the Mac's attach runs over ssh).
#
#   cove/remote/install-linux.sh aws-dev
#   cove/remote/install-linux.sh vibux /home/kirancodes/.local/bin/cove-remote
#
# A second argument is the path on the host, for a host whose home is not at
# the Mac's path; it is then recorded as the host's `bin` setting in
# ~/.config/cove-remote/hosts so attach, ls and kill run it there.
#
# Then re-execs the host's running session daemons in place on the new
# binary (`cove-remote local-upgrade`): their programs never notice and their
# clients reconnect at the byte they reached. Daemons older than the view
# protocol can't do that and are left alone (it says so); `cove-remote
# upgrade HOST --shim SESSION` fronts one so it can be viewed and upgraded.
# A host running `cove-remote windows` as a user service gets it restarted.
#
# Also installs kitty's terminfo as ~/.terminfo/x/xterm-kitty on the host, in
# case the host has no kitty checkout next to the binary.
set -eu
host=${1:?usage: install-linux.sh HOST [DEST]}
here=$(cd "$(dirname "$0")" && pwd -P)
bindir=$(cd "$here/../bin" && pwd -P)
case $(ssh -o BatchMode=yes "$host" uname -m) in
x86_64) arch=amd64 ;;
aarch64 | arm64) arch=arm64 ;;
*) echo "install-linux.sh: unknown arch on $host" >&2; exit 1 ;;
esac
out="$bindir/cove-remote-linux-$arch"
(cd "$here" && GOOS=linux GOARCH=$arch CGO_ENABLED=0 go build -o "$out" .)
dest=${2:-$bindir/cove-remote}
destdir=$(dirname "$dest")
ssh -o BatchMode=yes "$host" "mkdir -p '$destdir' ~/.terminfo/x"
if [ -n "${2:-}" ]; then
  hosts=~/.config/cove-remote/hosts
  mkdir -p "$(dirname "$hosts")"; touch "$hosts"
  grep -v -E "^$host[[:space:]]+bin[[:space:]]" "$hosts" > "$hosts.new" || true
  printf '%s  bin  %s\n' "$host" "$dest" >> "$hosts.new"
  mv -f "$hosts.new" "$hosts"
fi
# Replace by rename: running session daemons keep their old binary.
scp -q "$out" "$host:$dest.new"
scp -q "$here/../../terminfo/x/xterm-kitty" "$host:.terminfo/x/xterm-kitty"
ssh -o BatchMode=yes "$host" "chmod +x '$dest.new' && mv -f '$dest.new' '$dest' && '$dest' local-ls >/dev/null"
echo "installed $out as $host:$dest"
ssh -o BatchMode=yes "$host" "'$dest' local-upgrade; systemctl --user try-restart cove-remote-windows 2>/dev/null || true"
