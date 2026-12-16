#!/usr/bin/env python3
"""hyperdrived: the engine behind Hyperdrive, the hyper-brain console beside the Cove.

You type fast and messy; each line is decoded by a small model into one clean
instruction, which you confirm with one key; it then runs as its own headless
Claude agent, many in parallel. Answers come back as cards you rate or reply to.

The Godot window talks to this daemon through files, so either can restart:
  DIR/inbox/*.json   requests from the window (one file each, picked up and deleted)
  DIR/state.json     everything the window draws (written atomically)

Requests:
  {"kind": "intent",  "text": str, "target": job id | null}
  {"kind": "confirm", "pid": pending id, "build": bool}   build = open a real agent in the Cove
  {"kind": "reject",  "pid": pending id}
  {"kind": "verdict", "id": job id, "good": bool}
  {"kind": "dismiss", "id": job id}

Agents are read-only (Read, Grep, Glob, WebSearch, WebFetch) and run in
HYPERDRIVE_CWD (default ~/Documents/code): research, look-ups, plans, reviews.
"""
import fcntl
import json
import os
import glob
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
import uuid
from pathlib import Path

from spotify import Spotify

DIR = os.environ.get("HYPERDRIVE_DIR", "/tmp/cove/hyperdrive")
INBOX = os.path.join(DIR, "inbox")
STATE = os.path.join(DIR, "state.json")
LOG = os.path.join(DIR, "hyperdrived.log")
spotify = Spotify(Path(DIR) / "spotify-control.json")
CWD = os.path.expanduser(os.environ.get("HYPERDRIVE_CWD", "~/Documents/code"))
MAX_RUNNING = int(os.environ.get("HYPERDRIVE_MAX", "6"))
AGENT = os.path.expanduser("~/.local/bin/agent-profile")
TOOLS = "Read,Grep,Glob,WebSearch,WebFetch"
JOB_PROMPT = ("You are one of many parallel agents in Hyperdrive, a fast console for a hyper, "
              "fast-thinking programmer. Your first line is the outcome in at most 15 words. "
              "Lead with the answer in at most 5 short lines, then "
              "details if they matter. You are read-only: you cannot edit files or run commands. "
              "Research and look things up when it helps; cite links.")

BUILD_PROMPT = ("You are one of many parallel agents in Hyperdrive, a fast console for a hyper, "
                "fast-thinking programmer. Do the task for real in this project: edit files, run "
                "builds and tests. Nobody can answer questions mid-turn, so make reasonable calls "
                "and say what you assumed. Your final message starts with the outcome in at most "
                "15 words, then at most 5 short lines: what changed, what you checked, what is left.")
PROFILES = [os.path.expanduser("~/.claude")] + sorted(
    glob.glob(os.path.expanduser("~/.local/share/vibux/agent-profiles/claude/*")))

lock = threading.Lock()       # guards jobs, pending, running, procs
save_lock = threading.Lock()  # one writer of state.json at a time
jobs = {}        # id -> job dict
pending = []     # decoded intents waiting for a yes/no
procs = {}       # job id -> live claude Popen, so dismiss can stop it
running = 0
last_sent = {}   # what the last confirm did, so ⌘Z can take it back
agents = []      # Claudes running in the Cove, for the ⌘I picker (on request)
alert = ""       # last account/usage problem, shown as a banner until a call succeeds


def log(*a):
    with open(LOG, "a") as f:
        f.write(time.strftime("%H:%M:%S ") + " ".join(str(x) for x in a) + "\n")


def note(err):
    """Raise the banner for account trouble (out of usage, logged out)."""
    global alert
    m = str(err)
    if "usage" in m or "log in" in m.lower() or "login" in m.lower():
        alert = m.replace("agent-profile: auto: ", "")[:140]


def save():
    # Serialise under the lock: the dicts are mutated by other threads.
    with lock:
        data = json.dumps({"t": time.time(), "jobs": sorted(jobs.values(), key=lambda j: j["created"]),
                           "pending": pending, "running": running, "max": MAX_RUNNING, "alert": alert,
                           "agents": agents, "voice": voice, "spotify": spotify.status})
    with save_lock:
        fd, tmp = tempfile.mkstemp(dir=DIR, prefix=".state-")
        with os.fdopen(fd, "w") as f:
            f.write(data)
        os.replace(tmp, STATE)


def agent_env():
    # Let agent-profile pick the account (and fail over on usage limits) instead
    # of pinning whatever account the window happened to be launched from.
    env = dict(os.environ)
    env.pop("CLAUDE_CONFIG_DIR", None)
    return env


def fallback_account():
    """agent-profile's auto mode can mark every account out when one still works
    (on 2026-12-15 it marked one account out at 23% of its week). Pick the logged-in
    account with the least weekly use under 100% and name it explicitly."""
    if not os.path.exists(AGENT):
        return None
    try:
        rows = json.loads(subprocess.run([AGENT, "usage", "--json"], capture_output=True,
                                         text=True, timeout=20, env=agent_env()).stdout)
    except Exception:  # noqa: BLE001
        return None
    ok = [r for r in rows if r.get("logged_in") and r.get("pct") is not None and r["pct"] < 100]
    return min(ok, key=lambda r: r["pct"])["name"] if ok else None


def claude(prompt, model=None, resume=None, system=None, tools=None, timeout=1800, jid=None,
           account=None, cwd=None, build=False):
    """Run one headless Claude turn; return (text, session_id). build: every tool,
    in auto permission mode, in cwd."""
    extra = (["--permission-mode", "auto"] if build else [])
    try:
        return _claude(prompt, model, resume, system, tools, timeout, jid, account, cwd, extra)
    except RuntimeError as e:
        if account or "out of usage" not in str(e):
            raise
        acct = fallback_account()
        if not acct:
            raise
        log("auto says all accounts are out; retrying on", acct)
        return _claude(prompt, model, resume, system, tools, timeout, jid, acct, cwd, extra)


def _claude(prompt, model, resume, system, tools, timeout, jid, account, cwd=None, extra=()):
    # Skip her global hooks and MCP servers: they add whole extra turns (30 s+) to
    # every call. Project settings in CWD still apply.
    # agent-profile picks an account with usage left; without it, plain claude.
    head = [AGENT, "run"] + ([account] if account else ["--"]) if os.path.exists(AGENT) else ["claude"]
    args = head + [
            "-p", prompt, "--output-format", "json",
            "--setting-sources", "project", "--strict-mcp-config"] + list(extra)
    if model:
        args += ["--model", model]
    if resume:
        args += ["--resume", resume]
    if system:
        args += ["--append-system-prompt", system]
    if tools:
        args += ["--allowedTools", tools, "--add-dir", DIR]  # DIR holds pasted images
    proc = subprocess.Popen(args, cwd=cwd or CWD, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            stdin=subprocess.DEVNULL, text=True, env=agent_env())
    if jid:
        with lock:
            procs[jid] = proc
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise RuntimeError("timed out after %d s" % timeout)
    finally:
        if jid:
            with lock:
                procs.pop(jid, None)
    if proc.returncode and proc.returncode < 0:
        raise RuntimeError("stopped")
    try:
        out = json.loads(stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise RuntimeError((stderr or stdout or "no output").strip()[-400:])
    if out.get("is_error"):
        raise RuntimeError(str(out.get("result", "error"))[-400:])
    global alert
    alert = ""  # a call went through, so the accounts are fine again
    return str(out.get("result", "")), out.get("session_id")


def decode(text, target, home=None):
    """target: the agent the user explicitly aimed at (None = none). An explicit
    target is never overridden; otherwise the decoder may guess one, marked."""
    with lock:
        ctx = []
        for j in jobs.values():
            last = next((h["text"] for h in reversed(j.get("history", [])) if h["role"] == "you"), "")
            ctx.append({"id": j["id"], "title": j["title"], "status": j["status"], "mode": j.get("mode", "research"),
                        "folder": j.get("cwd") or j.get("dir") or "", "last_request": last[:160],
                        "home": j["id"] == home, "in_cove": j["status"] == "cove"})
    prompt = (
        "Turn this hurried, typo-filled message into ONE clear instruction for an AI agent. "
        "Keep every concrete detail; fix typos; don't add scope. "
        f"Currently open agents: {json.dumps(ctx)}. "
        f"The user aimed this at agent {json.dumps(target)} (null = none); their pinned home agent is "
        f"{json.dumps(home)}. Use the agents' titles, folders and last requests to resolve vague words "
        "(\"this\", \"that project\", \"it\") and names the user mangled. "
        "If the message continues or replies to an open agent, target it; otherwise target \"new\". "
        f"Project folders in {CWD}: {json.dumps(projects())}. If the message is about one of them, "
        "set dir to that folder name, else \"\". "
        "Set kind to \"build\" if the user wants something made or changed (write code, edit, fix, set up, "
        "build, install, run), else \"research\" (questions, explanations, looking things up). "
        'Reply with ONLY JSON: {"target": "<id or new>", "title": "<2-4 words>", "dir": "<folder or empty>", '
        '"kind": "<build|research>", "instruction": "<text>"}\n\n'
        f"Message: {text}")
    out, _ = claude(prompt, model="haiku", timeout=120)
    m = re.search(r"\{.*\}", out, re.S)
    d = json.loads(m.group(0)) if m else {}
    tgt = d.get("target") or "new"
    with lock:
        if tgt != "new" and tgt not in jobs:
            tgt = "new"
        suggest = ""
        if target and target in jobs:
            tgt = target  # she aimed it: the decoder doesn't get a vote
        elif tgt != "new":
            suggest, tgt = jobs[tgt]["title"], "new"  # a guess is shown, never acted on
    folder = str(d.get("dir") or "")
    if folder not in projects():
        folder = ""
    return {"target": tgt, "suggest": suggest, "kind": "build" if d.get("kind") == "build" else "research",
            "title": str(d.get("title") or text[:24]), "dir": folder,
            "instruction": str(d.get("instruction") or text), "decoded": bool(d.get("instruction"))}


def projects():
    try:
        return sorted(n for n in os.listdir(CWD) if not n.startswith(".")
                      and os.path.isdir(os.path.join(CWD, n)))
    except OSError:
        return []


# --- build in the Cove: a real interactive agent on her board -----------------
COVE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KITTEN = os.environ.get("COVE_KITTEN") or os.path.join(
    COVE, "..", "kitty", "launcher", "kitty.app", "Contents", "MacOS", "kitten")
SOCK = os.environ.get("COVE_KITTY_SOCKET") or "unix:/tmp/cove-kitty"


def kitten(*args):
    r = subprocess.run([KITTEN, "@", "--to", SOCK] + list(args), capture_output=True, text=True,
                       timeout=20)
    if r.returncode != 0:
        raise RuntimeError("kitten @ %s: %s" % (args[0], (r.stderr or r.stdout).strip()[:300]))
    return r.stdout


def to_cove(jid):
    """Hand a job to a real interactive Claude in a new Cove termling, resuming its
    conversation (or starting one under an id we choose), so the watcher can follow it."""
    with lock:
        j = jobs.get(jid)
        if not j:
            return
        j["status"], j["cove"] = "cove", "starting"
        j["cove_since"] = time.time()
        sid, title, cwd = j.get("session"), j["title"], job_cwd(j)
        last = j.get("instruction", "")
    save()
    try:
        session = "cove-%d" % int.from_bytes(os.urandom(4), "big")
        out = kitten("launch", "--type=os-window", "--cwd", cwd, "--env",
                     "COVE_SPAWN_SESSION=" + session, os.path.join(COVE, "cove-shell.sh"))
        pane = int(out.strip().splitlines()[-1])
        with open(os.path.join(os.path.dirname(DIR), "commands.jsonl"), "a") as f:
            f.write(json.dumps({"cmd": "spawn_place", "pane": pane, "zone": "", "pos": None,
                                "name": title}) + "\n")
        if sid:
            cmd = "claude --resume %s\r" % sid
        else:  # never ran here: start it in the Cove under an id we know
            sid = str(uuid.uuid4())
            pf = os.path.join(DIR, "prompts", sid + ".txt")
            os.makedirs(os.path.dirname(pf), exist_ok=True)
            with open(pf, "w") as f:
                f.write(last)
            cmd = 'claude --session-id %s "$(cat %s)"\r' % (sid, pf)
        time.sleep(2.0)  # let the shell come up inside abduco
        kitten("send-text", "--match", "id:%d" % pane, cmd)
        with lock:
            j.update(pane=pane, session=sid, cove_session=session, cove_since=time.time(), updated=time.time())
            j["history"].append({"role": "agent", "text": "→ moved to the Cove (termling \"%s\"). "
                                 "Type here to talk to it; ⌘P pulls it back once it's idle." % title})
    except Exception as e:  # noqa: BLE001 - shown on the card
        log("to_cove failed:", e)
        with lock:
            j["status"], j["answer"] = "error", f"couldn't open a Cove termling: {e}"
            j.pop("cove", None)
    save()


def termling_ok(j):
    """Is the job's pane still the same termling, with its Claude still running?
    A closed termling's pane id can be reused, and typing into a bare shell would
    run the text as a command."""
    want = j.get("cove_session")
    if want:
        try:
            with open(os.path.join(os.path.dirname(DIR), "state.json")) as f:
                panes = {int(t.get("pane_id") or t.get("id") or -1): t.get("session")
                         for t in json.load(f).get("terminals", [])}
        except (OSError, ValueError):
            return "can't read the Cove's state"
        if panes.get(int(j["pane"])) != want:
            return "its termling is gone (pane %s is now something else)" % j["pane"]
    if agent_state(j)[0] is None:
        return "its agent isn't running in the termling any more"
    return ""


def tell_termling(j, text):
    """Type a reply into the job's Cove termling (Claude queues it if busy)."""
    bad = termling_ok(j)
    if bad:
        with lock:
            j["history"].append({"role": "agent", "text": "not sent: %s. ⌘P brings the conversation back here." % bad})
            j["updated"] = time.time()
        return
    if agent_state(j)[0] == "asleep":
        threading.Thread(target=wake_then_tell, args=(j, text), daemon=True).start()
        return
    _type_into(j, text)


def wake_then_tell(j, text):
    """A parked termling wakes on a key (cove-wake.py resumes the same
    conversation). Wait until its agent is up, then type."""
    with lock:
        j["history"].append({"role": "agent", "text": "waking it up in the Cove…"})
        j["updated"] = time.time()
    kitten("send-text", "--match", "id:%d" % j["pane"], " ")
    for _ in range(60):
        time.sleep(1.0)
        if agent_state(j)[0] in ("busy", "idle"):
            break
    else:
        with lock:
            j["history"].append({"role": "agent", "text": "not sent: it didn't wake within a minute."})
            j["updated"] = time.time()
        return
    time.sleep(3.0)  # let the TUI finish drawing before it gets keys
    _type_into(j, text)


def _type_into(j, text):
    try:
        # Text and Enter in one write reads as a paste, and Claude Code turns a pasted
        # Enter into a newline: the prompt sat in the box and the next one piled on.
        # Type the text, let the paste settle, then press Enter on its own.
        kitten("send-text", "--match", "id:%d" % j["pane"], " ".join(text.split()))
        time.sleep(0.5)
        kitten("send-text", "--match", "id:%d" % j["pane"], "\r")
        with lock:
            busy = agent_state(j)[0] == "busy"
            j["history"].append({"role": "you", "text": text + ("   (delivered: it's mid-turn, so Claude queued it "
                                 "and reads it as soon as it can)" if busy else "   (delivered to the Cove)")})
            j["updated"] = time.time()
    except Exception as e:  # noqa: BLE001
        log("tell_termling failed:", e)


def session_state(sid):
    """("busy" | "idle", pid) for the live Claude on conversation sid, else (None, 0)."""
    for d in PROFILES:
        for f in glob.glob(os.path.join(d, "sessions", "*.json")):
            try:
                with open(f) as fh:
                    r = json.load(fh)
            except (OSError, ValueError):
                continue
            if r.get("sessionId") != sid:
                continue
            pid = int(r.get("pid") or 0)
            try:
                os.kill(pid, 0)
            except OSError:
                continue  # a stale file from a Claude that's gone
            return ("busy" if r.get("status") == "busy" else "idle"), pid
    return None, 0


transcripts = {}  # sid -> transcript path


def last_reply(sid):
    """The newest assistant text in conversation sid's transcript."""
    path = transcripts.get(sid)
    if not path or not os.path.exists(path):
        hits = [h for d in PROFILES for h in glob.glob(os.path.join(d, "projects", "*", sid + ".jsonl"))]
        if not hits:
            return ""
        path = transcripts[sid] = max(hits, key=os.path.getmtime)
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - 400_000))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        if '"assistant"' not in line:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        content = (r.get("message") or {}).get("content")
        if r.get("type") == "assistant" and isinstance(content, list):
            text = "\n".join(c.get("text", "") for c in content if c.get("type") == "text").strip()
            if text:
                return text
    return ""


CODEX_SESSIONS = os.path.expanduser("~/.codex/sessions")
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def ps_rows():
    rows = {}
    out = subprocess.run(["/bin/ps", "-axo", "pid=,ppid=,command="], capture_output=True,
                         text=True, timeout=10).stdout
    for line in out.splitlines():
        a = line.split(None, 2)
        if len(a) >= 2:
            rows[int(a[0])] = (int(a[1]), a[2] if len(a) > 2 else "")
    return rows


def cove_session_of(pid, rows):
    """The abduco session (cove-N) holding pid, walking up the process tree."""
    for _ in range(20):
        if pid not in rows:
            return None
        ppid, cmd = rows[pid]
        m = re.search(r"abduco .*?(cove-\d+)", cmd)
        if m:
            return m.group(1)
        pid = ppid
    return None


def is_codex(cmd):
    head = cmd.split(" ", 1)[0]
    return os.path.basename(head) == "codex" and "app-server" not in cmd


def _tail(path, n=300_000):
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - n))
            return f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []


def codex_rollout(sid):
    path = transcripts.get(("codex", sid))
    if path and os.path.exists(path):
        return path
    hits = glob.glob(os.path.join(CODEX_SESSIONS, "*", "*", "*", "rollout-*-%s.jsonl" % sid))
    if not hits:
        return ""
    path = transcripts[("codex", sid)] = max(hits, key=os.path.getmtime)
    return path


def codex_busy(sid):
    """Codex logs task_started / task_complete around each turn."""
    path = codex_rollout(sid)
    for line in reversed(_tail(path, 200_000) if path else []):
        if '"task_complete"' in line or '"turn_aborted"' in line:
            return False
        if '"task_started"' in line:
            return time.time() - os.path.getmtime(path) < 900
    return False


def codex_reply(sid):
    path = codex_rollout(sid)
    for line in reversed(_tail(path) if path else []):
        if '"role":"assistant"' not in line:
            continue
        try:
            p = json.loads(line).get("payload") or {}
        except ValueError:
            continue
        text = "\n".join(c.get("text", "") for c in p.get("content") or [] if c.get("type") == "output_text").strip()
        if text:
            return text
    return ""


def agent_state(j, rows=None):
    """("busy" | "idle" | "asleep", pid) for a Cove job's agent, else (None, 0).
    asleep: the Cove parked it (cove-wake.py holds its place); a key wakes it."""
    sid, agent = j.get("session"), j.get("agent", "claude")
    if agent == "claude":
        st, pid = session_state(sid)
        if st:
            return st, pid
    rows = rows if rows is not None else ps_rows()
    want = j.get("cove_session")
    for pid, (_, cmd) in rows.items():
        if agent == "codex" and is_codex(cmd) and cove_session_of(pid, rows) == want:
            return ("busy" if codex_busy(sid) else "idle"), pid
        if "cove-wake.py" in cmd and sid in cmd:
            return "asleep", 0
    return None, 0


def reply_of(j):
    return codex_reply(j["session"]) if j.get("agent") == "codex" else last_reply(j["session"])


def pull_back(j, pid):
    """Close the job's Claude in the Cove and carry on headless here."""
    try:
        if pid:
            kitten("send-text", "--match", "id:%d" % j["pane"], "\x03")  # clear the input box
            time.sleep(0.4)
            kitten("send-text", "--match", "id:%d" % j["pane"], "/exit")
            time.sleep(0.5)
            kitten("send-text", "--match", "id:%d" % j["pane"], "\r")
            for _ in range(30):
                time.sleep(0.5)
                if session_state(j["session"])[0] is None:
                    break
            else:
                raise RuntimeError("its Claude didn't exit, so it stays in the Cove")
        if not j.get("adopted"):  # a termling Hyperdrive opened: close it too
            kitten("send-text", "--match", "id:%d" % j["pane"], "exit\r")
    except Exception as e:  # noqa: BLE001
        log("pull_back failed:", e)
        with lock:
            j["pull"] = False
            j["history"].append({"role": "agent", "text": f"couldn't pull it back: {e}"})
        return
    with lock:
        j["status"], j["pull"] = "done", False
        j.pop("cove", None)
        if j.get("live"):
            j["answer"] = j["live"]
            j["history"].append({"role": "agent", "text": j["live"]})
        j["history"].append({"role": "agent", "text": "← back in Hyperdrive. Replies continue the same conversation."})
        j["updated"] = time.time()


def cove_agents():
    """Every agent in a Cove termling on this machine: live Claudes (from their
    session files), live Codexes, and parked ones (cove-wake.py holding a
    conversation until a key wakes it). Each is walked up the process tree to
    the abduco session (cove-N) that holds it, then matched to its termling."""
    rows = ps_rows()
    try:
        with open(os.path.join(os.path.dirname(DIR), "state.json")) as f:
            terms = {t.get("session"): t for t in json.load(f).get("terminals", [])}
    except (OSError, ValueError):
        terms = {}
    with lock:
        taken = {j.get("session") for j in jobs.values() if j.get("status") == "cove"}
    found, seen = [], set()

    def add(sid, agent, cs, status, cwd, name, updated):
        t = terms.get(cs)
        if not t or not sid or sid in taken or sid in seen:
            return
        seen.add(sid)
        cwd = cwd or t.get("cwd", "")
        found.append({"sid": sid, "agent": agent, "pane": int(t.get("pane_id") or t.get("id")), "cove_session": cs,
                      "name": t.get("name") or name or "%s · %s" % (agent, os.path.basename(cwd.rstrip("/")) or "~"), "cwd": cwd,
                      "status": status, "updated": updated})

    for d in PROFILES:
        for fpath in glob.glob(os.path.join(d, "sessions", "*.json")):
            try:
                with open(fpath) as fh:
                    r = json.load(fh)
            except (OSError, ValueError):
                continue
            pid = int(r.get("pid") or 0)
            if pid in rows:
                add(r.get("sessionId"), "claude", cove_session_of(pid, rows), r.get("status", ""),
                    r.get("cwd", ""), r.get("name"), float(r.get("updatedAt") or 0) / 1000.0)
    for pid, (_, cmd) in rows.items():
        if "cove-wake.py" in cmd:
            m = re.search(r"cove-wake\.py (\w+) (%s)" % UUID, cmd)
            if m:
                snap = "/tmp/cove/sleep/%s.ansi" % m.group(2)
                add(m.group(2), m.group(1), cove_session_of(pid, rows), "asleep", "", "",
                    os.path.getmtime(snap) if os.path.exists(snap) else 0.0)
        elif is_codex(cmd):
            m = re.search(UUID, cmd)
            sid = m.group(0) if m else ""
            if not sid:  # a fresh codex: its open rollout names the session
                out = subprocess.run(["lsof", "-p", str(pid), "-Fn"], capture_output=True, text=True, timeout=5).stdout
                m = re.search(r"rollout-.*-(%s)\.jsonl" % UUID, out)
                sid = m.group(1) if m else ""
            path = codex_rollout(sid) if sid else ""
            add(sid, "codex", cove_session_of(pid, rows), "busy" if sid and codex_busy(sid) else "idle", "", "",
                os.path.getmtime(path) if path else 0.0)
    # live first (most recent on top), then the parked ones
    found.sort(key=lambda x: (x["status"] == "asleep", -x["updated"]))
    return found


def adopt(req):
    """Bring a Claude already running in the Cove in as a bubble: mirror it, type
    to it from here, and ⌘P pulls it fully in (its termling's shell stays)."""
    sid, now = req.get("sid"), time.time()
    with lock:
        if any(j.get("session") == sid and j.get("status") == "cove" for j in jobs.values()):
            return
        jid = uuid.uuid4().hex[:6]
        jobs[jid] = {"id": jid, "title": str(req.get("name") or "agent")[:40], "status": "cove",
                     "cove": "starting", "cove_since": now, "session": sid, "pane": int(req.get("pane")),
                     "cwd": req.get("cwd") or "", "adopted": True, "agent": req.get("agent") or "claude", "cove_session": req.get("cove_session"), "mode": "build", "answer": "",
                     "created": now, "updated": now, "verdict": None,
                     "history": [{"role": "agent", "text": "← brought in from the Cove. It keeps running "
                                  "there; type here to talk to it, ⌘P to pull it fully in."}]}


# --- voice: talk while you type ------------------------------------------------
# ⌘D in the window turns listening on/off. ffmpeg records the mic in short chunks;
# a resident whisper-server (model loaded once) transcribes each. Words build up
# in voice["live"]; a silent chunk ends the phrase, which lands in voice["finals"]
# for the window to use (added to the line being typed, or sent as its own prompt).
WHISPER_MODEL = os.path.expanduser(os.environ.get("HYPERDRIVE_WHISPER", "~/models/whisper/ggml-large-v3-turbo-q5_0.bin"))
VAD_MODEL = os.path.expanduser("~/models/whisper/ggml-silero-v5.1.2.bin")
WHISPER_PORT = 8977
VOICE_DIR = os.path.join(DIR, "voice")
SEG_S = 3
voice = {"on": False, "live": "", "finals": [], "err": "", "mic": ""}
voice_procs = {}


def pick_mic():
    want = os.environ.get("HYPERDRIVE_MIC")
    if want:
        return want
    out = subprocess.run(["ffmpeg", "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
                         capture_output=True, text=True, timeout=10).stderr
    audio = out.split("audio devices:", 1)[-1]
    names = re.findall(r"\] \[\d+\] (.+)", audio)
    for pref in ("Jabra", "AirPods", "MacBook"):  # a headset beats the laptop mic
        for n in names:
            if pref in n:
                return n.strip()
    return names[0].strip() if names else ""


def whisper_up():
    p = voice_procs.get("server")
    if p and p.poll() is None:
        return True
    args = ["whisper-server", "-m", WHISPER_MODEL, "--host", "127.0.0.1", "--port", str(WHISPER_PORT), "-l", "en"]
    if os.path.exists(VAD_MODEL):
        args += ["--vad", "-vm", VAD_MODEL]
    voice_procs["server"] = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        try:
            urllib.request.urlopen("http://127.0.0.1:%d/" % WHISPER_PORT, timeout=1)
            return True
        except Exception:  # noqa: BLE001 - still loading
            time.sleep(1)
    return False


def transcribe(path):
    r = subprocess.run(["curl", "-s", "--max-time", "30", "http://127.0.0.1:%d/inference" % WHISPER_PORT,
                        "-F", "file=@" + path, "-F", "response_format=json", "-F", "temperature=0"],
                       capture_output=True, text=True, timeout=40)
    try:
        t = json.loads(r.stdout).get("text", "")
    except ValueError:
        return ""
    t = re.sub(r"\[[^\]]*\]|\([^)]*\)", "", t).strip()  # [BLANK_AUDIO], (music), ...
    t = re.sub(r"^[-–—\s]+", "", t)  # whisper marks speaker turns with a dash
    return "" if t.lower().strip(" .!") in ("", "you", "thank you", "thanks for watching") else t


def voice_loop():
    os.makedirs(VOICE_DIR, exist_ok=True)
    for f in glob.glob(os.path.join(VOICE_DIR, "*.wav")):
        os.remove(f)
    try:
        voice["mic"] = pick_mic()
        if not voice["mic"]:
            raise RuntimeError("no microphone found")
        voice["live"] = "loading the speech model…"
        if not whisper_up():
            raise RuntimeError("whisper-server didn't start")
        voice["live"] = ""
        rec = voice_procs["rec"] = subprocess.Popen(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "avfoundation", "-i", ":" + voice["mic"],
             "-ac", "1", "-ar", "16000", "-f", "segment", "-segment_time", str(SEG_S), "-reset_timestamps", "1",
             os.path.join(VOICE_DIR, "seg-%05d.wav")], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE)
        buf = ""
        while True:
            segs = sorted(glob.glob(os.path.join(VOICE_DIR, "seg-*.wav")))
            stopping = not voice["on"] or rec.poll() is not None
            done = segs if stopping else segs[:-1]  # the newest is still being written
            for f in done:
                text = transcribe(f)
                os.remove(f)
                if text:
                    buf = (buf + " " + text).strip()
                    voice["live"] = buf
                elif buf:  # a quiet chunk: the phrase is over
                    finish_phrase(buf)
                    buf = ""
            if stopping:
                if buf:
                    finish_phrase(buf)
                if rec.poll() is not None and voice["on"]:
                    raise RuntimeError("mic recording stopped: " + (rec.stderr.read() or b"").decode()[-200:])
                break
            time.sleep(0.2)
    except Exception as e:  # noqa: BLE001 - shown in the window
        log("voice:", e)
        voice["err"] = str(e)[:160]
    finally:
        p = voice_procs.pop("rec", None)
        if p and p.poll() is None:
            p.terminate()
        voice["on"], voice["live"] = False, ""
        save()


def finish_phrase(text):
    with lock:
        voice["finals"].append({"id": uuid.uuid4().hex[:8], "text": text, "t": time.time()})
        voice["finals"] = voice["finals"][-20:]
        voice["live"] = ""
    log("voice phrase:", text[:80])
    save()


def set_voice(on):
    if on and not voice["on"]:
        voice.update(on=True, err="", live="")
        threading.Thread(target=voice_loop, daemon=True).start()
    elif not on:
        voice["on"] = False  # the loop transcribes what's left, then stops


def watch_cove():
    """Mirror each Cove job's Claude (busy / idle / gone, plus its latest reply)
    onto its bubble, and pull a job back once it's idle if asked."""
    while True:
        time.sleep(2.0)
        try:
            with lock:
                cj = [j for j in jobs.values() if j.get("status") == "cove" and j.get("session")]
            for j in cj:
                st, pid = agent_state(j)
                if st is None:
                    st = "starting" if time.time() - j.get("cove_since", 0) < 30 else "gone"
                live = reply_of(j)
                with lock:
                    changed = st != j.get("cove") or bool(live and live != j.get("live"))
                    j["cove"] = st
                    if live:
                        j["live"] = live
                    if changed:
                        j["updated"] = time.time()
                    pull = bool(j.get("pull")) and st in ("idle", "gone", "asleep")
                if changed:
                    save()
                if pull:
                    pull_back(j, pid if st == "idle" else 0)
                    save()
        except Exception:  # noqa: BLE001
            log("watch_cove error:", traceback.format_exc())


def run_job(jid):
    """One worker per job: runs its queued instructions one at a time, so two
    turns never resume the same session at once."""
    global running
    while True:
        with lock:
            j = jobs.get(jid)
            if j is None or not j["queue"]:
                if j is not None:
                    j["worker"] = False
                return
            instruction = j["queue"].pop(0)
            j["status"] = "queued"
        save()
        while True:
            with lock:
                if jid not in jobs:
                    return
                if running < MAX_RUNNING:
                    running += 1
                    j["status"] = "running"
                    j["started"] = time.time()
                    break
            time.sleep(0.5)
        try:
            save()
            build = j.get("mode") == "build"
            text, sid = claude(instruction, resume=j.get("session"),
                               system=BUILD_PROMPT if build else JOB_PROMPT,
                               tools=None if build else TOOLS, jid=jid, cwd=job_cwd(j),
                               build=build, timeout=3600 if build else 1800)
            with lock:
                j["session"] = sid or j.get("session")
                j["answer"] = text
                j["history"].append({"role": "agent", "text": text})
                j["status"] = "done"
                j["verdict"] = None
        except Exception as e:  # noqa: BLE001 - shown on the card
            log("job", jid, "failed:", e)
            note(e)
            with lock:
                j["status"] = "error"
                j["answer"] = f"failed: {e}"
                if "No conversation found" in str(e):
                    j["session"] = None  # a dead session: start fresh next time
        finally:
            with lock:
                running -= 1
                j["updated"] = time.time()
                handoff = j.pop("handoff", False) and not j["queue"]
            save()
            if handoff:
                to_cove(jid)


def job_cwd(j):
    if j.get("cwd") and os.path.isdir(j["cwd"]):
        return j["cwd"]  # a conversation brought in from the Cove keeps its folder
    d = j.get("dir") or ""
    return os.path.join(CWD, d) if d and os.path.isdir(os.path.join(CWD, d)) else CWD


def start(instruction, target, title, folder="", mode="research"):
    now = time.time()
    with lock:
        if target != "new" and target in jobs and jobs[target].get("status") != "cove":
            j = jobs[target]
            if mode == "build":
                j["mode"] = "build"  # a reply can promote research to a build
        else:
            jid = uuid.uuid4().hex[:6]
            while jid in jobs:
                jid = uuid.uuid4().hex[:6]
            j = jobs[jid] = {"id": jid, "title": title, "status": "queued", "answer": "",
                             "session": None, "created": now, "updated": now, "verdict": None,
                             "history": [], "dir": folder, "mode": mode}
        j["history"].append({"role": "you", "text": instruction})
        j["instruction"] = instruction
        j.setdefault("queue", []).append(instruction)
        if j.get("worker"):
            return j["id"]  # its worker picks this up after the current turn
        j["worker"] = True
        j["status"] = "queued"
    threading.Thread(target=run_job, args=(j["id"],), daemon=True).start()
    return j["id"]


def undo():
    """⌘Z: take back the last card run (within 30 s): a new agent is stopped and
    removed, a reply is dropped from the queue or its turn stopped. The card comes
    back so it can be fixed or re-aimed."""
    with lock:
        ls = dict(last_sent)
        last_sent.clear()
        if not ls or time.time() - ls["at"] > 30:
            return
        j = jobs.get(ls["jid"])
        proc = None
        if j:
            if ls["new"]:
                jobs.pop(j["id"], None)
                proc = procs.get(j["id"])
            elif ls["text"] in j.get("queue", []):
                j["queue"].remove(ls["text"])
                j["history"].append({"role": "agent", "text": "(your last reply was taken back)"})
            else:
                proc = procs.get(j["id"])  # its turn already started: stop it
                j["history"].append({"role": "agent", "text": "(stopped: your last reply was taken back)"})
        pending.insert(0, ls["card"])
    if proc:
        proc.terminate()
    log("undo:", ls.get("jid"))


def handle(req):
    kind = req.get("kind")
    if kind == "intent":
        pid = uuid.uuid4().hex[:6]
        imgs = [str(x) for x in req.get("images") or []]
        p = {"pid": pid, "raw": req.get("text", "") or "(see the image)", "status": "decoding",
             "target": req.get("target"), "images": imgs}
        with lock:
            pending.append(p)
        save()
        try:
            d = decode(p["raw"], req.get("target"), req.get("home"))
            if imgs:
                d["instruction"] += "\n\nAttached images (Read each one): " + " ".join(imgs)
            with lock:
                p.update(d, status="ready")
        except Exception as e:  # noqa: BLE001
            log("decode failed:", e)
            note(e)
            with lock:  # fall back to the raw text rather than lose it
                p.update({"target": req.get("target") or "new", "title": p["raw"][:24],
                          "instruction": p["raw"], "status": "ready", "decoded": False,
                          "why": str(e)[:120]})
        with lock:
            auto = p.get("auto")
        if auto:  # ⏎ was pressed again while it decoded: run it now
            handle({"kind": "confirm", "pid": p["pid"], "flip": auto == "flip"})
            return
    elif kind == "autorun":
        with lock:
            p = next((x for x in pending if x["pid"] == req.get("pid")), None)
            if p and p.get("status") == "decoding":
                p["auto"] = "flip" if req.get("flip") else "as-decoded"
                p = None
        if p:  # it finished decoding in the meantime
            handle({"kind": "confirm", "pid": p["pid"], "flip": bool(req.get("flip"))})
            return
    elif kind in ("confirm", "reject"):
        with lock:
            p = next((x for x in pending if x["pid"] == req.get("pid")), None)
            if p:
                pending.remove(p)
        if p and kind == "confirm" and p.get("status") == "ready":
            with lock:
                tj = jobs.get(p.get("target"))
                in_cove = bool(tj and tj.get("status") == "cove")
            if in_cove:
                tell_termling(tj, p["instruction"])  # typed into a live Claude: no undo
                last_sent.clear()
            else:
                jid = start(p["instruction"], p["target"], p["title"], p.get("dir", ""),
                            "build" if (p.get("kind") == "build") != bool(req.get("flip")) else "research")
                with lock:
                    last_sent.clear()
                    last_sent.update(jid=jid, text=p["instruction"], at=time.time(),
                                     new=p["target"] == "new" or p["target"] not in jobs or jid != p["target"],
                                     card=dict(p, status="ready"))
    elif kind == "undo":
        undo()
    elif kind == "to_cove":
        with lock:
            j = jobs.get(req.get("id"))
            busy = bool(j and j.get("worker"))
            if busy:
                j["handoff"] = True  # its worker hands it over when this turn ends
        if j and not busy and j.get("status") != "cove":
            to_cove(j["id"])
    elif kind == "voice":
        set_voice(bool(req.get("on")))
    elif kind == "list_agents":
        found = cove_agents()
        with lock:
            global agents
            agents = found
    elif kind == "adopt":
        adopt(req)
    elif kind == "pull_back":
        with lock:
            j = jobs.get(req.get("id"))
            if j and j.get("status") == "cove" and j.get("agent") == "codex":
                j["history"].append({"role": "agent", "text": "a Codex agent stays in the Cove: "
                                     "it can't carry on here as a headless Claude. Type here to talk to it."})
                j["updated"] = time.time()
            elif j and j.get("status") == "cove":
                j["pull"] = True  # the Cove watcher brings it back once it's idle
    elif kind == "verdict":
        retry = None
        with lock:
            j = jobs.get(req.get("id"))
            if j and j["status"] == "done" and not j.get("worker"):
                if req.get("good"):
                    j["verdict"] = "good"
                else:
                    j["verdict"] = "bad"
                    retry = j
        if retry:
            start("That's not right. Step back, try a different approach, and answer again.",
                  retry["id"], retry["title"])
    elif kind == "dismiss":
        with lock:
            jobs.pop(req.get("id"), None)
            proc = procs.get(req.get("id"))
        if proc:
            proc.terminate()  # stop its agent too, freeing the slot
    save()


def main():
    os.makedirs(INBOX, exist_ok=True)
    # One daemon only: the window may try to start us more than once.
    lockf = open(os.path.join(DIR, "hyperdrived.lock"), "w")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return
    try:  # keep answers across a restart; anything mid-run was cut off
        with open(STATE) as f:
            old = json.load(f)
        pending.extend(x for x in old.get("pending", []) if x.get("status") == "ready")  # decoded cards survive
        for j in old.get("jobs", []):
            if j.get("status") in ("queued", "running"):
                j["status"], j["answer"] = "error", "interrupted by a restart: send it again"
            j["worker"], j["queue"] = False, []
            jobs[j["id"]] = j
    except OSError:
        pass
    except ValueError:
        os.replace(STATE, STATE + ".bad-%d" % int(time.time()))
        log("state.json unreadable; kept it as .bad and started empty")
    log("hyperdrived up, cwd", CWD)
    threading.Thread(target=watch_cove, daemon=True).start()
    music_worker = threading.Thread(target=spotify.run, daemon=True)
    music_worker.start()
    beat = 0.0
    me = os.path.abspath(__file__)
    watched = [Path(me), Path(me).with_name("spotify.py")]
    born = [p.stat().st_mtime_ns for p in watched]
    while True:
        try:
            modified = [p.stat().st_mtime_ns for p in watched]
            if modified != born:
                with lock:
                    busy = running or voice["on"] or any(j.get("worker") for j in jobs.values()) or \
                        any(x.get("status") == "decoding" for x in pending)
                if not busy:
                    try:
                        for p in watched:
                            compile(p.read_text(), str(p), "exec")
                    except SyntaxError as e:
                        log("not reloading, syntax error:", e)
                        born = modified
                        continue
                    log("hyperdrived.py changed: reloading")
                    spotify.stopping.set()
                    music_worker.join()
                    save()
                    os.execv(sys.executable, [sys.executable, me])
            if time.time() - beat > 1.0:  # heartbeat: the window starts us if this goes stale
                beat = time.time()
                save()
            for name in sorted(os.listdir(INBOX)):
                path = os.path.join(INBOX, name)
                if not name.endswith(".json"):
                    continue
                try:
                    with open(path) as f:
                        req = json.load(f)
                    os.remove(path)
                except (OSError, ValueError):
                    continue  # half-written or already taken; next pass
                threading.Thread(target=safe_handle, args=(req,), daemon=True).start()
        except Exception:  # noqa: BLE001 - never let the loop die
            log("loop error:", traceback.format_exc())
        time.sleep(0.1)


def safe_handle(req):
    try:
        handle(req)
    except Exception:  # noqa: BLE001
        log("handle error:", traceback.format_exc())


if __name__ == "__main__":
    main()
