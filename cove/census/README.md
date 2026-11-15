# Agent census

The host half of "agent projects" on dashboard.kirancodes.me/claude. Each host
(this Mac, the MacBook Pro, aws-dev, the Framework) tells the dashboard which
Claude Code / Codex / opencode sessions it has, what project each belongs to and
how much allowance it used. The dashboard does the rest: it groups sessions into
projects, compares each project's share of the week with its tier, wakes agents
that stopped on a usage limit once it resets, and tells agents in over-share
projects to wrap up. No model calls, no API keys; stdlib Python.

- `agent-census.py` runs every 5 minutes. It reads the agents' own records
  (`~/.claude/projects`, `~/.codex/sessions`, `opencode.db`) for sessions active
  in the last 8 days, and POSTs them to `/api/agents/census`. Files are read
  incrementally (offsets in `~/.local/state/agent-census/cache.json`): about
  10 s the first time on this Mac, a third of a second after that.
  The answer may hold wake orders; it types each order's message + Enter into
  the session's terminal and reports how that went.
- `agent-budget-hook.py` is a PostToolUse hook for Claude Code and Codex. At most
  every 10 minutes per session it asks `/api/agents/budget`; on `wrap_up` it
  tells the agent (once an hour at most) to finish its step, commit or describe
  the work, write a handoff and stop. It fails open, within 2 s.

```
cove/census/agent-census.py --summary     # projects and states, posts nothing
cove/census/agent-census.py --print       # the census JSON, posts nothing
cove/census/agent-census.py --dry-run --wakes '[{"id":1,"tool":"claude","session_id":"..."}]'
cove/census/agent-census.py               # one run: post (changed + open sessions), then wake
cove/census/agent-census.py --full        # the same, every session
cove/census/install-macos.sh              # launchd, every 5 min, /tmp/agent-census.log
sh census/install-linux.sh                # on a Linux host: systemd --user timer
cove/census/hook-snippet.sh               # the settings.json / config.toml lines for the hook
```

## What it reports

Per session: `project_key` (the git remote, `github.com/owner/repo`, of the main
checkout of the repo its cwd is in, so worktrees fold into their repo; else
`path:HOST:ROOT` or `dir:HOST:CWD`), hourly usage in units
(`input + 1.25 cache_creation + 0.1 cache_read + 5 output`, times 0.6 for Sonnet
and 0.2 for Haiku), its first prompt as a title, and its state:

- `limited`: its last record is a usage-limit stop. Claude's carries the reset
  time (`quotaLimits.resetsAt`, else the text "resets Nov 9 at 5pm
  (America/New_York)"); Codex's comes from the exhausted window in its last
  `rate_limits` snapshot, else "try again at Nov 4th, 2026 1:35 AM".
- `working` / `idle`: an agent process for it is running (written in the last
  2 minutes, or not). `closed`: none is.
- `live`: that process runs in a terminal the census can type into.

Subagent transcripts and Codex child threads (guardian reviews) count toward
their parent session's usage. Headless runs (`claude -p` and the Agent SDK,
entrypoint `sdk-*`; `codex exec`) spend the same allowance but can't be typed
into, and there are hundreds of them: each project's are folded into one
synthetic closed session per tool, `session_id` `sdk:<sha1(project_key)[:12]>`,
titled "headless runs (N sessions)", with their usage summed per hour.

A census carries only the sessions that changed since the last one the dashboard
took (a hash per session in `~/.local/state/agent-census/sent.json`) plus every
live, working or idle one, and says so with `"live_complete": true`: the
dashboard closes an open session a census leaves out, even when the list is
empty. (The wake-results-only POST right after a wake has no such flag.) Everything is resent once a day, or with `--full`. On this Mac that is
about 70 sessions / 70 KB every 5 minutes, and 153 sessions / 145 KB in full.

## Finding and waking a session

Which process is which session: Claude by pid (`~/.claude/sessions/PID.json`);
`codex resume ID` / `opencode --session ID` by argv; otherwise, as
`cove-sleep.py` does, the one session of that kind in the process's cwd written
since it started. A `cove-wake.py AGENT ID` placeholder (an agent the Cove put
to sleep) counts as that session.

Which terminal: walk up from the process. Under a cove-remote session (any host,
`~/.cache/cove-remote/*/info.json`) it types with
`cove-remote local-send SESSION TEXT`, which sends the text, waits, then a lone
Enter. Under a Cove termling's `abduco -A cove-N` (the Mac) it finds the kitty
window in `/tmp/cove/state.json`, checks the window still shows that termling,
and uses `kitten @ send-text` (bracketed paste, then `\r` 0.6 s later, as the
cove MCP does). Anything else (a plain terminal, tmux) is not `live`.

A sleeping agent gets an escape byte first: `cove-wake.py` resumes on any key and
pushes nothing back for an escape. The census then waits (up to 90 s) for the
resumed agent to come up in that terminal (for Claude, until its session file
names the session) and types the message into the fresh prompt.
