#!/usr/bin/env bash
# Build cove/bin/abduco: abduco 0.6 with abduco-no-altscreen.patch,
# abduco-attach-repaint.patch, abduco-socket-robust.patch and
# abduco-no-deadlock.patch applied.
# Stock abduco switches kitty to the alternate screen on every attach, which has
# no scrollback, so the wheel did nothing in codex/shell termlings. The patched
# client stays on the main screen; kitty then scrolls its scrollback as normal.
# On attach the patched client also pulses the size (one row fewer, then the
# real size) so a reattached idle TUI repaints instead of staying blank.
# abduco-socket-robust.patch: a client (attach, -A, and the plain listing, which
# connects to every session) unlinked a LIVE session's socket on one ECONNREFUSED,
# which macOS returns when the 5-deep listen backlog is momentarily full; the
# session then vanished from `abduco` and kitty reloads (2026-11-18). It retries
# for a second before unlinking, and the server's backlog is 128.
# abduco-no-deadlock.patch: server and client wrote input with blocking writes, so
# when a raw-mode program (codex) stopped reading input while blocked writing
# output, the server blocked writing input to the pty, stopped reading output,
# and the termling froze for good, keys and scrolling included (2026-11-19). Both
# now queue input and write it only when there is room, and always read output.
# The binary is arm64 macOS and syncs to the pro with the rest of cove/.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
brew fetch --build-from-source abduco >/dev/null
TARBALL="$(brew --cache --build-from-source abduco)"
SRC="$(mktemp -d)"
trap 'rm -rf "$SRC"' EXIT
tar xzf "$TARBALL" -C "$SRC" --strip-components=1
(cd "$SRC" && patch -p0 client.c < "$HERE/abduco-no-altscreen.patch" \
    && patch -p0 client.c < "$HERE/abduco-attach-repaint.patch" \
    && patch -p0 < "$HERE/abduco-socket-robust.patch" \
    && patch -p0 < "$HERE/abduco-no-deadlock.patch" \
    && CFLAGS="-D_DARWIN_C_SOURCE -O2" make abduco >/dev/null)
mkdir -p "$HERE/bin"
# Every live termling session runs this binary: install by rename (a new inode),
# never by overwriting it in place, which can get running processes killed.
cp "$SRC/abduco" "$HERE/bin/abduco.new"
mv -f "$HERE/bin/abduco.new" "$HERE/bin/abduco"
echo "built $HERE/bin/abduco"
