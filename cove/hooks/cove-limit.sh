#!/bin/bash
# StopFailure hook: when a turn ends on a usage limit ("You've hit your weekly
# limit · resets Dec 9 at 10pm (America/New_York)"), note which agent-profile
# account ran out, so a resumed agent (cove_profiles.py resume) goes to an
# account that still has usage. Fire-and-forget: Claude Code ignores the output.
command -v jq >/dev/null 2>&1 || exit 0
INPUT=$(cat)
[ "$(printf '%s' "$INPUT" | jq -r '.error // empty' 2>/dev/null)" = rate_limit ] || exit 0
# The config dir is what decides the account (VIBUX_AGENT_PROFILE can leak into
# a child shell that then runs plain `claude`).
PROFILE=default
case "${CLAUDE_CONFIG_DIR%/}" in */agent-profiles/claude/*) PROFILE=$(basename "${CLAUDE_CONFIG_DIR%/}") ;; esac
STATE="$HOME/.local/state/cove"
mkdir -p "$STATE"
printf '%s' "$INPUT" | jq -c --arg p "$PROFILE" --arg now "$(date +%s)" \
	'{profile: $p, text: ((.last_assistant_message // "") + " " + ((.error_details // "") | tostring)),
	  session: (.session_id // ""), source: "hook", at: ($now | tonumber)}' \
	>> "$STATE/profile-limits.jsonl" 2>/dev/null
exit 0
