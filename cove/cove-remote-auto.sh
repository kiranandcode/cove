#!/usr/bin/env bash
# cove-remote-auto.sh — continuously mirror every sync peer's termlings into this
# Cove as remote shadows. For each peer in the wwid config it opens a shadow
# os-window per termling (titled "◈ <key> @ <peer>", which Cove.gd gives the red
# remote treatment) and reaps shadows whose remote termling has gone. Runs
# forever; start it once when the Cove comes up. Default read-only (watch);
# COVE_REMOTE_MODE=drive makes shadows forward typed input to the origin.
set -uo pipefail

DIR="${KITTY_COVE_DIR:-/tmp/cove}"
[ -f "$DIR/dev-env" ] && . "$DIR/dev-env"
KITTEN="${COVE_KITTEN:-$(command -v kitten || true)}"
SOCK="${COVE_KITTY_SOCKET:-unix:/tmp/cove-kitty}"
WWID="${WWID:-wwid}"
CFG="${WWID_HOME:-$HOME/.whatwasIdoing}/config.json"
INTERVAL="${COVE_REMOTE_INTERVAL:-3}"
MARK="◈"
# Viewer mode: `watch` (read-only, default) or `drive` (renders AND forwards the
# lines you type into the shadow back to the origin — needs the origin peer to
# set `sync.allow_remote_input`). Set COVE_REMOTE_MODE=drive to make shadows
# interactive.
MODE="${COVE_REMOTE_MODE:-watch}"

[ -n "$KITTEN" ] || { echo "cove-remote-auto: no kitten (set COVE_KITTEN)" >&2; exit 1; }
command -v "$WWID" >/dev/null 2>&1 || { echo "cove-remote-auto: wwid not on PATH" >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "cove-remote-auto: python3 required" >&2; exit 1; }

# Singleton: two viewers racing would each open shadows and duplicate them.
# The lock belongs to the open file description shared with bash. The
# kernel releases it on exit, including SIGKILL. Never unlink the inode.
# A cold Cove launch recreates DIR. Key the lock by the kitty socket and
# keep it outside that directory so the old viewer still owns it.
lockdir="$HOME/.cache/cove-remote-attach"
mkdir -p "$lockdir" || exit 1
socket_key="$(printf '%s' "$SOCK" | cksum | cut -d' ' -f1)" || exit 1
exec 9>>"$lockdir/auto-$socket_key.lock" || exit 1
python3 -c 'import fcntl,sys
try: fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError: sys.exit(2)' || {
    [ "$?" = 2 ] && exit 0
    exit 1
}

TAB="$(printf '\t')"

echo "cove-remote-auto: mirroring peers' termlings every ${INTERVAL}s" >&2

# Peer names from the wwid config's sync.peers.
peers() {
    python3 -c 'import json,sys
try: c=json.load(open(sys.argv[1]))
except (OSError, ValueError): sys.exit(1)
for p in c.get("sync",{}).get("peers",[]): print(p.get("name",""))' "$CFG" 2>/dev/null
}

# Currently-open shadow windows as "<id>\t<title>" lines (only ◈-titled ones).
open_shadows() {
    "$KITTEN" @ --to "$SOCK" ls 2>/dev/null | python3 -c '
import sys, json
try: d=json.load(sys.stdin)
except ValueError: sys.exit(1)
for o in d:
    for t in o.get("tabs",[]):
        for w in t.get("windows",[]):
            title=w.get("user_vars", {}).get("cove_remote_shadow") or w.get("title") or ""
            if title.startswith("◈"):
                print(str(w.get("id"))+"\t"+title)'
}

while true; do
    # Desired shadow titles across all peers (newline-separated).
    peer_names="$(peers)" || { sleep "$INTERVAL" 9>&-; continue; }
    desired="$(
        for peer in $peer_names; do
            [ -n "$peer" ] || continue
            # Keys are always `w<id>` (see cove-relay.sh). Match that shape so an
            # empty peer's human message ("No live termlings on <peer>.") isn't
            # mis-parsed into a bogus `◈ No @ <peer>` shadow that flap-opens
            # every cycle.
            "$WWID" termling list --peer "$peer" 2>/dev/null | awk -v p="$peer" -v m="$MARK" \
                '$1 ~ /^w[0-9]+$/ {print m" "$1" @ "p}' || exit 1
        done | sort -u
    )" || { sleep "$INTERVAL" 9>&-; continue; }

    current="$(open_shadows)" || { sleep "$INTERVAL" 9>&-; continue; }

    # Close duplicate shadows of the same termling (keep the lowest id). Belt to
    # the singleton's braces: a hiccup could still leave two of one title.
    printf '%s\n' "$current" | sort -t"$TAB" -k2,2 -k1,1n | awk -F"$TAB" \
        'NF{ if ($2==last) print $1; else last=$2 }' | while IFS= read -r dupid; do
        [ -n "$dupid" ] || continue
        "$KITTEN" @ --to "$SOCK" close-window --match "id:$dupid" >/dev/null 2>&1 || true
    done

    # Open any desired shadow that isn't open yet.
    printf '%s\n' "$desired" | while IFS= read -r title; do
        [ -n "$title" ] || continue
        if ! cut -f2- <<< "$current" | grep -Fx "$title" >/dev/null; then
            body="${title#"$MARK" }"          # "<key> @ <peer>"
            key="${body%% @ *}"
            peer="${body##* @ }"
            # Open at a readable size (origin screens are ~50 rows; the default
            # ~18 would clip to the bottom slice). Cmd/Ctrl+scroll resizes further.
            newid="$("$KITTEN" @ --to "$SOCK" launch --type=os-window --title "$title" --var "cove_remote_shadow=$title" --keep-focus \
                "$WWID" termling "$MODE" --peer "$peer" "$key" 2>/dev/null)"
            if [ -n "$newid" ]; then
                "$KITTEN" @ --to "$SOCK" resize-os-window --match "id:$newid" --unit cells \
                    --width "${COVE_REMOTE_COLS:-120}" --height "${COVE_REMOTE_ROWS:-40}" \
                    >/dev/null 2>&1 || true
            fi
        fi
    done

    # Reap shadows whose remote termling is no longer advertised.
    printf '%s\n' "$current" | while IFS=$'\t' read -r id title; do
        [ -n "$id" ] || continue
        if ! grep -Fx "$title" <<< "$desired" >/dev/null; then
            "$KITTEN" @ --to "$SOCK" close-window --match "id:$id" >/dev/null 2>&1 || true
        fi
    done

    sleep "$INTERVAL" 9>&-
done
