#!/bin/sh
# Print how to register agent-budget-hook.py (the dashboard's soft stop) with
# Claude Code and Codex on this host. Edits nothing.
here=$(cd "$(dirname "$0")" && pwd -P)
hook=$here/agent-budget-hook.py
cat <<EOF
Soft-stop hook. Add to ~/.claude/settings.json, inside "hooks" (merge with any
PostToolUse entries already there):

  "PostToolUse": [
    {
      "matcher": "*",
      "hooks": [
        {"type": "command", "command": "python3 $hook --tool claude", "timeout": 5}
      ]
    }
  ]

For Codex, add to ~/.codex/config.toml (Codex asks you to approve a new hook once,
on its next start):

  [[hooks.PostToolUse]]
  matcher = "*"

  [[hooks.PostToolUse.hooks]]
  type = "command"
  command = "python3 $hook --tool codex"
  timeout = 5

Check it by hand (prints nothing unless the dashboard says wrap_up):

  echo '{"session_id":"test","cwd":"$HOME","hook_event_name":"PostToolUse"}' | python3 $hook
EOF
