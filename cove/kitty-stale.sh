#!/usr/bin/env bash
# kitty-stale.sh -- is the built kitty older than its native sources?
# Prints the newer source files and exits 1 if so, exits 0 if the build is
# current. With --build, rebuilds when stale (./dev.sh build at the repo root).
#
# A revert of cove_macos.m sat unbuilt for days this way: the commit said it was
# fixed, the running binary still blanked termlings on the Air.
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SO="$REPO/kitty/fast_data_types.so"

stale_sources() {
    [ -f "$SO" ] || { echo "$SO (missing)"; return; }
    find "$REPO/kitty" -maxdepth 1 \( -name '*.c' -o -name '*.m' -o -name '*.h' \) -newer "$SO"
}

newer="$(stale_sources)"
[ -z "$newer" ] && exit 0

echo "kitty build is stale; newer than the build:" >&2
echo "$newer" | sed "s|$REPO/||; s|^|  |" >&2
if [ "${1:-}" = --build ]; then
    echo "rebuilding (./dev.sh build)..." >&2
    (cd "$REPO" && ./dev.sh build >/tmp/cove-kitty-build.log 2>&1) \
        || { echo "build failed; see /tmp/cove-kitty-build.log" >&2; exit 1; }
    [ -z "$(stale_sources)" ] && exit 0
fi
exit 1
