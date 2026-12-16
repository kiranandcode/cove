#!/bin/sh
# Build spotify_beats.m if it changed, then run it (one copy at a time).
HERE=$(cd "$(dirname "$0")" && pwd)
LIB="$HOME/Library/Application Support/Hyperdrive"
EXE="$LIB/spotify-beats"
DIR=/tmp/cove/hyperdrive
mkdir -p "$LIB" "$DIR"
# a running copy exits by itself when the binary below is rebuilt
pgrep -f "$EXE" >/dev/null && [ ! "$HERE/spotify_beats.m" -nt "$EXE" ] && exit 0
if [ ! -x "$EXE" ] || [ "$HERE/spotify_beats.m" -nt "$EXE" ] || [ "$HERE/spotify_beats.plist" -nt "$EXE" ]; then
  /usr/bin/clang -mmacosx-version-min=14.2 -fobjc-arc -O2 "$HERE/spotify_beats.m" \
    -framework AudioToolbox -framework Foundation -framework CoreAudio -framework Accelerate \
    -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker "$HERE/spotify_beats.plist" \
    -o "$EXE.part" 2>>"$DIR/beats.log" && mv "$EXE.part" "$EXE" || exit 1
fi
exec "$EXE" "$DIR/state.json" "$DIR/beats.json" 2>>"$DIR/beats.log"
