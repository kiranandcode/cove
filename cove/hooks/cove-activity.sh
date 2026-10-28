#!/bin/bash
# Cove: record whether this termling's agent is mid-turn ("working") or waiting
# ("idle"), for the Cove's idle-agent CPU policy (idle agents run on the
# efficiency cores). One tiny file per abduco session; no-op outside the Cove.
#   UserPromptSubmit -> cove-activity.sh working
#   Stop, Notification -> cove-activity.sh idle
[ -n "$COVE" ] && [ -n "$COVE_SESSION" ] || exit 0
DIR="${KITTY_COVE_DIR:-/tmp/cove}"
[ -d "$DIR" ] || exit 0
cat >/dev/null   # the hook's JSON on stdin isn't needed
mkdir -p "$DIR/activity" 2>/dev/null
printf '%s %s\n' "${1:-idle}" "$(date +%s)" > "$DIR/activity/$COVE_SESSION.tmp" 2>/dev/null \
  && mv -f "$DIR/activity/$COVE_SESSION.tmp" "$DIR/activity/$COVE_SESSION" 2>/dev/null
exit 0
