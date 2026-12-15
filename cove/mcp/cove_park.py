#!/usr/bin/env python3
"""cove-park -- put a project on the back burner in Tend, and bring it back.

A project is one or more termlings (local or remote). Parking archives each
one's screen and scrollback, records the project as a Tend someday task tagged
"parked" (a ready-to-resume note plus a ```cove-park block naming every
termling and how to resume it), then closes the termlings. Unparking relaunches
them under their old session names, so the Cove puts them back where they were,
and resumes their agents. Contract: dashboard tend/docs/parked-projects.md.

  cove_park.py candidates <session>         termlings to offer, related ones ticked
  cove_park.py draft <out.json> <sess>...   ask each live agent for a resume note
  cove_park.py park <request.json>          archive + Tend task + close
  cove_park.py unpark <task_id>             relaunch a parked project
  cove_park.py poll                         unpark every task tagged "unpark"
  cove_park.py list                         open parked projects

draft/park/poll write their result as JSON next to the input (<file>.result.json)
or to stdout, for the Godot dialog to pick up.
"""
import concurrent.futures
import datetime
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import cove_mcp
import cove_review

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import cove_profiles   # noqa: E402  (unpark resumes Claude on an account with usage left)

HERE = Path(cove_mcp.HERE)
COVE = HERE.parent
DIR = Path(cove_mcp.DIR)
PARKED = Path.home() / ".cove" / "parked"
AGENTS = Path.home() / ".local/state/cove/agents"
TEND = os.environ.get("COVE_TEND_URL", "https://dashboard.kirancodes.me/api/tend")
MODEL = os.environ.get("COVE_PARK_MODEL", "claude-haiku-4-5")
REVIEW_DAYS = 14
NOTE_WAIT = 150          # seconds a live agent gets to write its note
RESUME = {"claude": "claude --resume {id}", "codex": "codex resume {id}",
          "opencode": "opencode --session {id}"}
BLOCK = re.compile(r"```cove-park\n(.*?)\n```", re.S)


# --- Tend --------------------------------------------------------------------

def _token():
    tok = os.environ.get("COVE_TEND_TOKEN")
    if tok:
        return "Bearer " + tok
    # The life MCP's dashboard token: same server, same user.
    try:
        cfg = json.loads((Path.home() / ".claude.json").read_text())
    except (OSError, ValueError):
        return None
    stack = [cfg]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            life = o.get("life")
            if isinstance(life, dict) and "dashboard" in str(life.get("url", "")):
                return (life.get("headers") or {}).get("Authorization")
            stack.extend(o.values())
        elif isinstance(o, list):
            stack.extend(o)
    return None


def tend(method, path, body=None):
    auth = _token()
    if not auth:
        raise ValueError("no Tend token: set COVE_TEND_TOKEN or configure the life MCP")
    req = urllib.request.Request(TEND + "/" + path.lstrip("/"), method=method,
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": auth, "content-type": "application/json",
                                          "Origin": "https://dashboard.kirancodes.me"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read()
        try:
            return json.loads(body)
        except ValueError:
            # A login page instead of JSON: the token was redirected, not accepted.
            raise ValueError("Tend %s %s: not JSON (dashboard token expired? refresh COVE_TEND_TOKEN "
                             "or the life MCP's token)" % (method, path))
    except urllib.error.HTTPError as e:
        hint = " (dashboard token expired or wrong: refresh COVE_TEND_TOKEN or the life MCP's token)" if e.code in (401, 403) else ""
        raise ValueError("Tend %s %s: %d %s%s" % (method, path, e.code, e.read().decode()[:300], hint))


def parked_tasks():
    tasks = tend("GET", "tasks").get("tasks", [])
    return [t for t in tasks if t.get("status") == "open" and "parked" in (t.get("tags") or [])]


def park_block(task):
    m = BLOCK.search(task.get("details") or "")
    return json.loads(m.group(1)) if m else None


# --- facts about termlings ---------------------------------------------------

def _git(cwd, host=""):
    """Branch, short status and the last few commits: the concrete trail."""
    script = ("cd %s 2>/dev/null && git rev-parse --abbrev-ref HEAD 2>/dev/null && echo ---- && "
              "git status --short 2>/dev/null | head -20 && echo ---- && git log --oneline -5 2>/dev/null"
              % shlex.quote(cwd or "."))
    cmd = ["ssh", "-oBatchMode=yes", "-oConnectTimeout=4", host, script] if host else ["sh", "-c", script]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    parts = out.split("----\n")
    if len(parts) < 3:
        return {}
    return {"branch": parts[0].strip(), "status": parts[1].rstrip(), "log": parts[2].rstrip()}


def _agent_id(sess, host=""):
    if host:
        try:
            out = subprocess.run(["ssh", "-oBatchMode=yes", "-oConnectTimeout=4", host,
                                  "cat ~/.local/state/cove/agents/%s.json" % sess],
                                 capture_output=True, text=True, timeout=15).stdout
            return json.loads(out)
        except (OSError, ValueError, subprocess.SubprocessError):
            return {}
    return cove_review.load(AGENTS / (sess + ".json"), {}) or {}


def facts(t, lineage):
    sess = t.get("session", "")
    host = t.get("host") or (lineage.get(sess) or {}).get("host", "")
    agent = t.get("agent") or "shell"
    rec = {}
    if host:
        # A remote termling's agent runs behind cove-remote, so locally it looks
        # like a shell; the remote SessionStart hook's record says what it runs.
        rec = _agent_id(sess, host)
        if rec.get("agent"):
            agent = rec["agent"]
    elif agent == "shell":
        # A sleeping agent (cove-sleep) also looks like a shell.
        asleep = (cove_review.load(Path.home() / ".local/state/cove/live.json", {}) or {}).get("asleep", {}).get(sess)
        if asleep:
            agent, rec = asleep[0], {"agent": asleep[0], "id": asleep[1]}
    else:
        rec = _agent_id(sess, host)
        if rec.get("agent") and rec.get("agent") != agent:
            rec = {}
    # state.json's busy is true for any agent; the hooks' activity file says
    # whether it's mid-turn.
    try:
        busy = (DIR / "activity" / sess).read_text().split()[0] == "working"
    except (OSError, IndexError):
        busy = False
    # "idle" also follows a Notification: the agent is waiting on a permission
    # prompt or a question, and typed text plus Enter would answer it.
    events = cove_mcp._events(sess) if sess else []
    last = events[-1].get("event", events[-1].get("state", "")) if events else ""
    waiting = last in ("Notification", "needs_you", "blocked")
    cwd = (rec.get("cwd") if host else "") or t.get("cwd") or rec.get("cwd") or ""
    return {"session": sess, "pane_id": t.get("pane_id"), "name": t.get("name") or "",
            "title": t.get("title") or "", "host": host, "cwd": cwd,
            "agent": agent, "agent_id": rec.get("id", ""), "profile": rec.get("profile", ""), "busy": busy, "waiting": waiting,
            "parent": (lineage.get(sess) or {}).get("parent", ""),
            "zone": t.get("zone") or "", "project": t.get("project") or "",
            "git": _git(cwd, host)}


def _git_root(cwd):
    try:
        return subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"],
                              capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def candidates(anchor, extra=()):
    """Every termling, with the ones that look like the same project ticked:
    same frame, same repo, or the anchor's own children."""
    lineage = cove_mcp.read_lineage()
    for _ in range(10):   # just after a Cove reload, sessions are relearned within seconds
        terms = [t for t in cove_mcp._terms() if t.get("session")]
        a = next((t for t in terms if t["session"] == anchor or str(t.get("id")) == str(anchor)), None)
        if a:
            break
        time.sleep(1)
    if not a:
        raise ValueError("no such termling: %s" % anchor)
    roots = {}
    def root(t):
        if t.get("host"):
            return "%s:%s" % (t["host"], t.get("cwd", ""))
        cwd = t.get("cwd") or ""
        if cwd not in roots:
            roots[cwd] = _git_root(cwd) or cwd
        return roots[cwd]
    ar = root(a)
    # A repo most termlings start in (the Cove's own, $HOME) says nothing.
    sharing = sum(1 for t in terms if root(t) == ar)
    out = []
    for t in terms:
        why = []
        if t["session"] == a["session"]:
            why.append("this one")
        if a.get("container") and t.get("container") == a.get("container") and t is not a:
            why.append("same frame")
        if ar and sharing <= 4 and root(t) == ar and t is not a:
            why.append("same repo")
        if cove_mcp._is_descendant(t["session"], a["session"], lineage):
            why.append("its child")
        if t["session"] in extra and t is not a:
            why.append("suggested")
        try:
            busy = (DIR / "activity" / t["session"]).read_text().split()[0] == "working"
        except (OSError, IndexError):
            busy = False
        if busy and t["session"] != a["session"]:
            why = [w for w in why if w == "this one"] + (["busy"] if why else [])
        out.append({"session": t["session"], "id": t.get("id"), "name": t.get("name") or t.get("title") or t["session"],
                    "agent": t.get("agent") or "shell", "host": t.get("host") or (lineage.get(t["session"]) or {}).get("host", ""),
                    "cwd": t.get("cwd") or "", "zone": t.get("zone") or "", "busy": busy,
                    "suggest": bool(why) and (not busy or t["session"] == a["session"]),
                    "why": ", ".join(why + (["busy: parking stops it mid-turn"] if busy else []))})
    out.sort(key=lambda r: (not r["suggest"], r["session"] != a["session"], r["name"].lower()))
    return {"anchor": a["session"], "frame": a.get("zone") or "", "termlings": out}


# --- the resume note ---------------------------------------------------------

NOTE_ASK = ("The user is parking this project in their to-do app (Tend) and will close this "
            "terminal. Do no other work and use no tools. Reply with a ready-to-resume note between a "
            "line `<<<PARK` and a line `PARK>>>`, as markdown with exactly these headings: "
            "'## Where I stopped', '## Open' (unfinished bits, blockers, decisions pending), "
            "'## Next action' (one concrete first step for when this is picked up again, e.g. a "
            "command to run or a file to open). Under 200 words, specific: name files, branches, "
            "commands.")
NOTE_RE = re.compile(r"<<<PARK\s*\n(.*?)\n\s*PARK>>>", re.S)

HAIKU_ASK = """A programmer is parking a half-finished project and closing this terminal. \
From its recent output and git state, write a ready-to-resume note. Be concrete: name files, \
branches, commands; don't invent anything not in the evidence.

Terminal: {name} (agent: {agent}, cwd: {cwd})
Git: {git}
Recent output (oldest first):
{screen}

Reply as JSON: {{"stopped": "...", "open": "...", "next": "one concrete first step"}}"""

COMBINE_ASK = """A programmer is parking a project made of several terminals. Here are \
each terminal's resume notes. Write the project-level note.

{notes}

Reply as JSON: {{"title": "short project name, 2-6 words", "next_step": "the single first \
thing to do on return", "note": "markdown: '## Where it stands' then '## Open' then \
'## Next action', under 180 words, no restating every terminal note"}}"""


def _haiku(prompt, max_tokens=700):
    """A cheap model's JSON answer: the API when there's a key, else `claude -p`
    (subscription auth; a few seconds is fine here, unlike Cmd+F). User hooks and
    MCP servers are off so the Cove/failure-mode hooks don't fire in it."""
    import cove_find
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key:
        body = json.dumps({"model": MODEL, "max_tokens": max_tokens, "messages": [
            {"role": "user", "content": prompt}, {"role": "assistant", "content": "{"}]}).encode()
        req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=body, method="POST",
                                     headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                                              "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                data = json.load(r)
            text = "{" + "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        except Exception:
            text = ""
    else:
        env = {k: v for k, v in os.environ.items() if not k.startswith("COVE")}
        env["FAILURE_MODES_OFF"] = "1"
        import shutil
        claude = shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")   # GUI PATH lacks it
        text, tried = "", set()
        # On an account with usage left; one that answers "You've hit your
        # weekly limit" is noted as out and the next one is tried.
        while True:
            profile, _ = cove_profiles.pick(cove_profiles.selected())
            if profile in tried:
                break
            tried.add(profile)
            try:
                text = subprocess.run([claude, "-p", "--model", MODEL, "--setting-sources", "project",
                                       "--strict-mcp-config", "--output-format", "text", prompt],
                                      capture_output=True, text=True, timeout=120, cwd="/tmp",
                                      env=cove_profiles.env_for(profile, env)).stdout
            except (OSError, subprocess.SubprocessError):
                text = ""
            if not cove_profiles.LIMIT_RE.search(text[:300]):
                break
            cove_profiles.record_limit(profile, text.strip()[:300], source="cove_park")
            text = ""
    obj = cove_find._extract_json(text) if text else None
    return obj if isinstance(obj, dict) else None


def _transcript_note(agent_id, host, since):
    """The note from the agent's own reply, read from its Claude transcript
    (screen text would come back hard-wrapped)."""
    pattern = "~/.claude/projects/*/%s.jsonl" % agent_id
    try:
        if host:
            text = subprocess.run(["ssh", "-oBatchMode=yes", "-oConnectTimeout=4", host,
                                   "tail -n 60 " + pattern], capture_output=True, text=True, timeout=15).stdout
        else:
            import glob
            paths = glob.glob(os.path.expanduser(pattern))
            text = "".join("".join(open(p, errors="replace").readlines()[-60:]) for p in paths[:1])
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in reversed(text.splitlines()):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("type") != "assistant":
            continue
        try:
            ts = datetime.datetime.fromisoformat(rec.get("timestamp", "").replace("Z", "+00:00")).timestamp()
        except ValueError:
            ts = 0
        if ts < since:
            return ""
        content = rec.get("message", {}).get("content", [])
        body = "".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
        m = NOTE_RE.search(body)
        if m:
            return m.group(1).strip()
    return ""


def _at_prompt(t):
    """Claude Code's empty input box with no dialog above it."""
    try:
        tail = cove_mcp._screen(t, 25)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    if re.search(r"Do you want|Esc to cancel|❯ 1\.|\(y/n\)", tail):
        return False
    return bool(re.search(r"^\s*[❯>]\s*$", tail, re.M))


def _note_for(f, t):
    """The termling's own agent writes its note when it's idle; otherwise (busy,
    a shell, no answer) Haiku drafts one from the screen and git."""
    if f["agent"] == "claude" and f["agent_id"] and not f["busy"] and not f.get("waiting") and _at_prompt(t):
        since = time.time() - 2
        try:
            cove_mcp._type(t, NOTE_ASK, True)
            deadline = time.time() + NOTE_WAIT
            while time.time() < deadline:
                time.sleep(3)
                note = _transcript_note(f["agent_id"], f["host"], since)
                if note:
                    return note, "agent"
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    try:
        screen = cove_mcp._screen(t, 160, True)
    except (OSError, ValueError, subprocess.SubprocessError):
        screen = ""
    g = f["git"]
    obj = _haiku(HAIKU_ASK.format(name=f["name"] or f["title"], agent=f["agent"], cwd=f["cwd"],
                                  git=json.dumps(g)[:1500], screen=screen[-9000:]))
    if obj:
        return ("## Where I stopped\n%s\n\n## Open\n%s\n\n## Next action\n%s"
                % (obj.get("stopped", ""), obj.get("open", ""), obj.get("next", ""))).strip(), "haiku"
    return "## Where I stopped\n\n## Open\n\n## Next action\n", "blank"


def _next_action(note):
    m = re.search(r"## Next action\s*\n(.*?)(\n## |\Z)", note, re.S)
    return (m.group(1).strip() if m else "").split("\n\n")[0][:600]


def draft(sessions):
    terms = {t["session"]: t for t in cove_mcp._terms() if t.get("session")}
    lineage = cove_mcp.read_lineage()
    missing = [s for s in sessions if s not in terms]
    if missing:
        raise ValueError("not on the board: " + ", ".join(missing))
    fs = [facts(terms[s], lineage) for s in sessions]
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        notes = list(pool.map(lambda f: _note_for(f, terms[f["session"]]), fs))
    for f, (note, src) in zip(fs, notes):
        f["note"], f["note_source"] = note, src
    if len(fs) == 1:
        f = fs[0]
        title = f["name"] or f["title"] or f["zone"] or Path(f["cwd"] or "/").name
        return {"title": title, "next_step": _next_action(f["note"]), "note": f["note"], "termlings": fs}
    joined = "\n\n".join("### %s (%s, %s%s)\n%s" % (f["name"] or f["session"], f["agent"], f["cwd"],
                                                      " on " + f["host"] if f["host"] else "", f["note"]) for f in fs)
    obj = _haiku(COMBINE_ASK.format(notes=joined[:20000]), 900) or {}
    title = obj.get("title") or fs[0]["zone"] or fs[0]["name"] or "parked project"
    note = obj.get("note") or "## Where it stands\n\n## Open\n\n## Next action\n" + _next_action(fs[0]["note"])
    return {"title": title, "next_step": obj.get("next_step") or _next_action(note), "note": note, "termlings": fs}


# --- park ----------------------------------------------------------------------

def _slug(s):
    return (re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "project") + time.strftime("-%Y%m%d-%H%M")


def _close(f, t):
    sess = f["session"]
    if f["host"]:
        subprocess.run([str(COVE / "bin/cove-remote"), "kill", f["host"], sess],
                       capture_output=True, text=True, timeout=30)
    cove_mcp._kill_session(sess)
    time.sleep(0.5)
    try:
        if t.get("pane_id") in cove_review.windows(cove_mcp):
            cove_mcp._kitten("close-window", "--match", "id:%d" % int(t["pane_id"]))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return cove_mcp._pids_of_session(sess)[0] is None


def park(req):
    """req: {title, next_step, note, termlings: [draft entries the user kept]}.
    Order matters: archive, then the Tend task, then close. Nothing closes unless
    the task exists."""
    title = (req.get("title") or "").strip() or "parked project"
    fs = req.get("termlings") or []
    if not fs:
        raise ValueError("nothing to park")
    terms = {t["session"]: t for t in cove_mcp._terms() if t.get("session")}
    root = PARKED / _slug(title)
    archived = []
    for f in fs:
        t = terms.get(f["session"])
        if not t:
            raise ValueError("%s is no longer on the board" % f["session"])
        m = ["--match", "id:%d" % int(t["pane_id"])]
        screen = cove_mcp._kitten("get-text", *m, "--extent", "screen")
        scrollback = cove_mcp._kitten("get-text", *m, "--extent", "all")
        target = cove_review.archive(root, f, screen, scrollback, {"park": True, "ts": time.time()})
        try:
            (target / "screen.ansi").write_text(cove_mcp._kitten("get-text", *m, "--extent", "screen", "--ansi"))
            (target / "note.md").write_text(f.get("note", ""))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        archived.append(str(target))
    block = {"version": 1, "parked_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
             "archive": str(root), "device": socket.gethostname(),
             "termlings": [{k: f.get(k, "") for k in ("session", "name", "title", "host", "cwd", "agent", "agent_id", "profile", "zone", "parent")}
                           for f in fs]}
    parts = [req.get("note", "").strip()]
    if len(fs) > 1:
        parts.append("## Termlings")
        for f in fs:
            where = f["cwd"] + (" on " + f["host"] if f["host"] else "")
            parts.append("### %s\n`%s` · %s%s\n\n%s" % (f.get("name") or f["session"], where, f["agent"],
                         " · branch " + f["git"]["branch"] if f.get("git", {}).get("branch") else "",
                         (f.get("note") or "").replace("## ", "#### ")))
    parts.append("```cove-park\n%s\n```" % json.dumps(block, indent=1))
    details = "\n\n".join(p for p in parts if p)[:50000]
    review = (datetime.date.today() + datetime.timedelta(days=REVIEW_DAYS)).isoformat()
    task = tend("POST", "tasks", {
        "title": title[:1000], "next_step": (req.get("next_step") or "")[:4000], "lifecycle": "someday",
        "tags": ["parked"], "review_on": review, "details": details,
        "source": {"app": "cove", "device": socket.gethostname()},
        "references": [{"label": "Cove archive", "url": root.as_uri()}]})
    task_id = task.get("id") or task.get("task", {}).get("id")
    if not task_id:
        raise ValueError("Tend didn't return a task id: %s" % str(task)[:200])
    (root / "task.json").write_text(json.dumps({"task_id": task_id, "block": block}, indent=1))
    closed = {f["session"]: _close(f, terms[f["session"]]) for f in fs}
    return {"ok": True, "task_id": task_id, "title": title, "archive": str(root), "closed": closed}


# --- unpark ------------------------------------------------------------------

def _launch(r):
    """cove-recover's relaunch: same session name, so the Cove restores the old
    name, position and frame; then the agent resumes."""
    kitten = os.path.join(COVE.parent, "kitty", "launcher", "kitty.app", "Contents", "MacOS", "kitten")
    sock = os.environ.get("COVE_KITTY_SOCKET", "unix:/tmp/cove-kitty")
    cwd = r.get("cwd") or ""
    local_cwd = cwd if not r.get("host") and os.path.isdir(cwd) else os.path.expanduser("~")
    cmd = RESUME[r["agent"]].format(id=r["agent_id"]) if r.get("agent") in RESUME and r.get("agent_id") else ""
    if cmd and r["agent"] == "claude" and not r.get("host"):
        # Its account may have run out while it was parked: resume picks one with usage left.
        cmd = cove_profiles.resume_cmd("claude", r["agent_id"], r.get("profile") or None)
    if r.get("host"):
        cmd = "%s attach --cwd %s %s%s" % (shlex.quote(str(COVE / "bin/cove-remote")), shlex.quote(cwd or "~"),
                                           shlex.quote(r["host"]), (" -- " + cmd) if cmd else "")
    env = ["--env", "COVE_SPAWN_SESSION=" + r["session"]]
    if r.get("parent"):
        env += ["--env", "COVE_PARENT=" + r["parent"]]   # keep lineage, as cove-recover does
    p = subprocess.run([kitten, "@", "--to", sock, "launch", "--type=os-window", "--cwd", local_cwd]
                       + env + [str(COVE / "cove-shell.sh")], capture_output=True, text=True, timeout=30)
    if p.returncode:
        raise ValueError("launch failed: " + (p.stderr or p.stdout).strip()[:200])
    pane = p.stdout.strip().splitlines()[-1]
    if cmd:
        time.sleep(1.0)
        subprocess.run([kitten, "@", "--to", sock, "send-text", "--match", "id:" + pane, cmd + "\r"],
                       capture_output=True)
    return pane


def unpark(task_id, task=None):
    task = task or tend("GET", "tasks/" + task_id)
    task = task.get("task", task)
    block = park_block(task)
    if not block:
        raise ValueError("task %s has no cove-park block" % task_id)
    live = {t.get("session") for t in cove_mcp._terms()}
    # One conversation, one termling: don't resume one that's running elsewhere.
    running = {}
    for s in live:
        rec = cove_review.load(AGENTS / ("%s.json" % s), {}) if s else {}
        if rec.get("id"):
            running[rec["id"]] = s
    out = []
    for r in block.get("termlings", []):
        if r["session"] in live:
            out.append({"session": r["session"], "skipped": "already running"})
            continue
        if r.get("agent_id") and r["agent_id"] in running:
            out.append({"session": r["session"], "skipped": "its conversation is running in " + running[r["agent_id"]]})
            continue
        try:
            out.append({"session": r["session"], "pane": _launch(r)})
        except (ValueError, subprocess.SubprocessError) as e:
            out.append({"session": r["session"], "error": str(e)})
        time.sleep(0.3)
    if not any("pane" in o or "skipped" in o for o in out):
        # Nothing came back: leave it parked (drop "unpark" so the poll doesn't loop).
        tend("PATCH", "tasks/" + task_id, {"tags": [t for t in task.get("tags") or [] if t != "unpark"],
                                           "revision": task.get("revision")})
        return {"ok": False, "error": "no termling came back: " + "; ".join(o.get("error", "") for o in out),
                "task_id": task_id, "termlings": out}
    tags = [t for t in task.get("tags") or [] if t not in ("parked", "unpark")]
    tend("PATCH", "tasks/" + task_id, {"lifecycle": "active", "tags": tags, "review_on": None,
                                       "revision": task.get("revision")})
    return {"ok": True, "task_id": task_id, "title": task.get("title"), "termlings": out}


def poll():
    """Unpark whatever Tend's Parked view asked for (tag "unpark"). Only the Mac
    that parked a project brings it back."""
    host = socket.gethostname()
    done = []
    for t in parked_tasks():
        if "unpark" in (t.get("tags") or []):
            block = park_block(t) or {}
            if block.get("device", host) == host:
                done.append(unpark(t["id"], t))
    return {"ok": True, "unparked": done}


def listing():
    rows = []
    for t in parked_tasks():
        b = park_block(t) or {}
        rows.append({"task_id": t["id"], "title": t.get("title"), "next_step": t.get("next_step", ""),
                     "review_on": t.get("review_on"), "termlings": len(b.get("termlings", [])),
                     "hosts": sorted({r.get("host") or "local" for r in b.get("termlings", [])})})
    return {"ok": True, "parked": rows}


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    cmd, args = argv[0], argv[1:]
    out_path = None
    try:
        if cmd == "candidates":
            result = candidates(args[0], set(args[1:]))
        elif cmd == "draft":
            out_path = args[0] + ".result.json"
            result = draft(args[1:])
        elif cmd == "park":
            out_path = args[0] + ".result.json"
            result = park(json.loads(Path(args[0]).read_text()))
        elif cmd == "unpark":
            result = unpark(args[0])
        elif cmd == "poll":
            result = poll()
        elif cmd == "list":
            result = listing()
        else:
            raise ValueError("unknown command " + cmd)
    except (OSError, ValueError, subprocess.SubprocessError, IndexError) as e:
        result = {"ok": False, "error": str(e)}
    out_path = out_path or os.environ.get("COVE_PARK_OUT")   # the Godot dialog's result file
    if out_path:
        cove_review.atomic_json(out_path, result)
    print(json.dumps(result, indent=1))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
