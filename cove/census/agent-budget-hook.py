#!/usr/bin/env python3
"""agent-budget-hook -- the dashboard's soft stop, as a PostToolUse hook.

Claude Code (and Codex, which reads the same hook JSON) runs this after every
tool call with the call as JSON on stdin ({session_id, cwd, transcript_path, ...}).
At most once per 10 minutes per session it asks the dashboard

    GET /api/agents/budget?host=..&tool=..&session_id=..&cwd=..
    -> {"verdict": "ok" | "wrap_up", "message": "...", ...}

and when the verdict is wrap_up (the week's allowance is tight and this project
is over its share) it adds the dashboard's message to the agent's context, with
an instruction to finish the current step, leave the work committed or clearly
described, write a short handoff and stop. That reminder goes out at most once
per session per hour. Anything wrong (no token, the dashboard down or slow, bad
JSON) is silent and lets the agent carry on: it never blocks and never waits
more than 2 s.

    agent-budget-hook.py [--tool claude|codex]   (default: guessed from the input)

Cache: ~/.local/state/agent-census/budget/ (AGENT_CENSUS_STATE moves it).
"""
import hashlib
import json
import os
import socket
import sys
import time
import urllib.parse
import urllib.request

STATE_DIR = os.path.expanduser(os.environ.get("AGENT_CENSUS_STATE", "~/.local/state/agent-census"))
BASE_URL = os.environ.get("AGENTS_DASHBOARD_URL", "https://dashboard.kirancodes.me").rstrip("/")
ENV_FILE = os.path.expanduser("~/.config/skills-sync/env")
ASK_EVERY = 600     # seconds between questions to the dashboard, per session
NAG_EVERY = 3600    # seconds between wrap-up reminders, per session
TIMEOUT = 2.0

WRAP_UP = ("\n\nWrap up now: finish the step you are on (don't start new work), leave the work "
           "committed or clearly described in the working tree, then write a short handoff as your "
           "final message (where things stand, what's left, the next steps) and stop.")


def token():
    t = os.environ.get("DASHBOARD_TOKEN", "")
    if t:
        return t
    try:
        with open(ENV_FILE) as f:
            for line in f:
                line = line.strip()
                if line.startswith("export "):
                    line = line[7:].strip()
                k, _, v = line.partition("=")
                if k.strip() == "DASHBOARD_TOKEN":
                    return v.strip().strip("'\"")
    except OSError:
        pass
    return ""


def host():
    h = os.environ.get("AGENT_CENSUS_HOST")
    if h:
        return h
    try:   # written by agent-census.py (the tailscale name)
        with open(os.path.join(STATE_DIR, "host")) as f:
            h = f.read().strip()
        if h:
            return h
    except OSError:
        pass
    return socket.gethostname().split(".")[0].lower()


def ask(tool, sid, cwd):
    """The dashboard's answer, or None (fail open)."""
    tok = token()
    if not tok:
        return None
    q = urllib.parse.urlencode({"host": host(), "tool": tool, "session_id": sid, "cwd": cwd})
    req = urllib.request.Request(BASE_URL + "/api/agents/budget?" + q,
                                 headers={"Authorization": "Bearer " + tok, "Accept": "application/json",
                                          "User-Agent": "agent-budget-hook"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            ans = json.loads(r.read().decode() or "{}")
    except Exception:
        return None
    return ans if isinstance(ans, dict) else None


def main():
    tool = None
    if "--tool" in sys.argv[1:]:
        i = sys.argv.index("--tool")
        tool = sys.argv[i + 1] if i + 1 < len(sys.argv) else None
    try:
        ev = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return
    sid = str(ev.get("session_id") or "")
    if not sid:
        return
    cwd = str(ev.get("cwd") or os.getcwd())
    if tool not in ("claude", "codex"):
        tp = str(ev.get("transcript_path") or "")
        tool = "codex" if "/.codex/" in tp or os.environ.get("CODEX_HOME") or ev.get("turn_id") else "claude"
    d = os.path.join(STATE_DIR, "budget")
    path = os.path.join(d, "%s-%s.json" % (tool, hashlib.sha1(sid.encode()).hexdigest()[:16]))
    try:
        with open(path) as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    now = time.time()
    changed = False
    if now - st.get("asked", 0) >= ASK_EVERY:
        ans = ask(tool, sid, cwd)
        # A failed question counts as asked (and ok): a dashboard that's down costs
        # one 2 s wait per 10 minutes, not one per tool call.
        st["asked"] = now
        st["verdict"] = (ans or {}).get("verdict") or "ok"
        st["message"] = str((ans or {}).get("message") or "")
        changed = True
    out = None
    if st.get("verdict") == "wrap_up" and now - st.get("nagged", 0) >= NAG_EVERY:
        msg = st.get("message") or "This project is over its share of the week's allowance, which is running low."
        out = {"hookSpecificOutput": {"hookEventName": ev.get("hook_event_name") or "PostToolUse",
                                      "additionalContext": msg + WRAP_UP}}
        st["nagged"] = now
        changed = True
    if changed:
        try:
            os.makedirs(d, exist_ok=True)
            tmp = path + ".%d.tmp" % os.getpid()
            with open(tmp, "w") as f:
                json.dump(st, f)
            os.replace(tmp, path)
        except OSError:
            pass
    if out:
        sys.stdout.write(json.dumps(out))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass   # fail open, always
    sys.exit(0)
