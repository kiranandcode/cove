#!/usr/bin/env python3
"""cove-autopilot -- show the devbox's autopilot runs as termlings.

When an account's weekly allowance would expire unused, aws-dev starts an
agent in a detached cove-remote session (`cove-remote start`) and the
dashboard records the run. This watcher polls the dashboard every 60 s

    GET https://dashboard.kirancodes.me/api/autopilot/runs?active=1
    Authorization: Bearer $DASHBOARD_TOKEN   (from ~/.config/skills-sync/env)
    -> [{"id", "provider", "session", "title", "host", "status", ...}]

and for each run it hasn't shown yet opens a termling running
`cove-remote attach --session SESSION HOST`, named "TITLE · PROVIDER", in a
frame named "Autopilot" (made in free space with the cove MCP's find_space if
the board has none). It opens termlings the way the cove MCP's spawn does
(a cove-shell window, placed on arrival), but quietly: the new termling
never takes focus, and nothing of the user's moves.

Every session it has opened (or found already open) is remembered in
~/.local/state/cove/autopilot.json, so closing the termling is final: it is
not reopened, across Cove restarts too. A dashboard that 404s, the network
being down or the Cove not running are all quiet: the next poll tries again,
and the log (/tmp/cove-autopilot.log) gets one line per change of trouble.

    cove-autopilot.py            run forever (one instance; dev.sh/run.sh start it)
    cove-autopilot.py --once     one poll, then exit

Environment (for testing): COVE_AUTOPILOT_URL, COVE_AUTOPILOT_INTERVAL,
COVE_AUTOPILOT_STATE, COVE_AUTOPILOT_REMOTE (the cove-remote to run),
DASHBOARD_TOKEN (else read from the env file).
"""
import fcntl
import json
import os
import random
import re
import shlex
import sys
import time
import urllib.error
import urllib.request
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "mcp"))
os.environ["COVE_SESSION"] = "autopilot"   # the owner of the frame it makes
import cove_mcp  # noqa: E402  (the Cove's own board/spawn plumbing)

URL = os.environ.get("COVE_AUTOPILOT_URL", "https://dashboard.kirancodes.me/api/autopilot/runs?active=1")
INTERVAL = float(os.environ.get("COVE_AUTOPILOT_INTERVAL", "60"))
STATE = os.path.expanduser(os.environ.get("COVE_AUTOPILOT_STATE", "~/.local/state/cove/autopilot.json"))
ENV_FILE = os.path.expanduser("~/.config/skills-sync/env")
REMOTE = os.environ.get("COVE_AUTOPILOT_REMOTE") or os.path.join(HERE, "bin", "cove-remote")
FRAME = "Autopilot"
FRAME_W, FRAME_H = 900.0, 560.0
OWNER = "autopilot"
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
KEEP_DAYS = 60   # forget sessions this long after they were last listed

_trouble = None


def log(msg):
    sys.stdout.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stdout.flush()


def trouble(what):
    """Log a problem once, not every minute it lasts."""
    global _trouble
    if what != _trouble:
        _trouble = what
        if what:
            log(what)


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


def fetch_runs():
    """The active runs, or None when the dashboard can't say (quietly)."""
    tok = token()
    if not tok:
        trouble("no DASHBOARD_TOKEN in %s" % ENV_FILE)
        return None
    req = urllib.request.Request(URL, headers={"Authorization": "Bearer " + tok,
                                               "Accept": "application/json",
                                               "User-Agent": "cove-autopilot"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode() or "null")
    except urllib.error.HTTPError as e:
        trouble("dashboard: HTTP %d" % e.code)   # 404 until the endpoint is deployed
        return None
    except (urllib.error.URLError, OSError) as e:
        trouble("dashboard unreachable: %s" % getattr(e, "reason", e))
        return None
    except ValueError:
        trouble("dashboard: not JSON")
        return None
    if isinstance(data, dict):   # tolerate {"runs": [...]}
        data = data.get("runs")
    if not isinstance(data, list):
        trouble("dashboard: unexpected answer")
        return None
    trouble(None)
    return [r for r in data if isinstance(r, dict)]


def load_state():
    try:
        with open(STATE) as f:
            st = json.load(f)
        if isinstance(st, dict) and isinstance(st.get("sessions"), dict):
            return st
    except (OSError, ValueError):
        pass
    return {"sessions": {}}


def save_state(st):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE)


def cove_up():
    """The Cove is running: Godot writes state.json and kitty answers."""
    if not os.path.exists(cove_mcp.STATE):
        return False
    try:
        cove_mcp._kitten("ls", timeout=10)
        return True
    except Exception:
        return False


def already_open(host, session):
    """A live cove-remote client in some termling already shows host/session."""
    d = os.path.join(cove_mcp.DIR, "remote")
    try:
        names = os.listdir(d)
    except OSError:
        return False
    for n in names:
        if not n.endswith(".json"):
            continue
        try:
            with open(os.path.join(d, n)) as f:
                m = json.load(f)
            if m.get("host") == host and m.get("session") == session:
                os.kill(int(m.get("client_pid", 0)), 0)
                return True
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return False


def ensure_frame():
    """The Autopilot frame's id: the board's, else a new one in free space."""
    for z in cove_mcp._frames():
        if z.get("name") == FRAME:
            return z["id"]
    for s in cove_mcp.read_board().get("shapes", []):
        if s.get("type") == "frame" and s.get("text") == FRAME:
            return s["id"]
    # find_space keeps it clear of everything on the board, near the user's view.
    spot = cove_mcp.find_space(FRAME_W, FRAME_H)
    fid = "%s.%s" % (OWNER, uuid.uuid4().hex[:6])
    cove_mcp.send(cove_mcp.CMDS, {"cmd": "board", "op": "add", "type": "frame", "id": fid, "owner": OWNER,
                                  "text": FRAME, "x": spot["x"], "y": spot["y"], "w": FRAME_W, "h": FRAME_H})
    log("made frame %s at %s,%s" % (fid, spot["x"], spot["y"]))
    return fid


def open_run(run, frame):
    """A quiet termling attached to the run's session. Returns its record."""
    host, session = str(run["host"]), str(run["session"])
    name = "%s · %s" % (str(run.get("title") or session).strip(), str(run.get("provider") or "agent").strip())
    child = "cove-%d" % random.randint(100000000, 999999999)
    out = cove_mcp._kitten("launch", "--type=os-window", "--cwd", os.path.expanduser("~"),
                           "--env", "COVE_SPAWN_SESSION=" + child,
                           os.path.join(HERE, "cove-shell.sh"))
    try:
        pane = int(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise ValueError("kitten launch didn't return a window id: %r" % out)
    rec = {"pane": pane, "cove_session": child, "name": name}
    # From here a window exists: whatever happens, don't open a second one.
    try:
        cove_mcp.send(cove_mcp.CMDS, {"cmd": "spawn_place", "pane": pane, "zone": frame, "pos": None,
                                      "name": name, "quiet": True})
        t = cove_mcp._wait_for_pane(pane, child, frame)
        if t is None:
            raise ValueError("window %d never showed up on the board" % pane)
        command = "%s attach --session %s %s" % (shlex.quote(REMOTE), shlex.quote(session), shlex.quote(host))
        time.sleep(0.8)   # let the shell draw its prompt
        cove_mcp._type(t, command, True)
        log("opened %s/%s (run %s) as %r in pane %d" % (host, session, run.get("id"), name, pane))
    except Exception as e:
        rec["error"] = str(e)
        log("opened a window for %s/%s but: %s" % (host, session, e))
    return rec


def poll():
    runs = fetch_runs()
    if runs is None:
        return
    st = load_state()
    seen = st["sessions"]
    now = int(time.time())
    changed = False
    listed = set()
    up = None
    for run in runs:
        host, session = str(run.get("host") or ""), str(run.get("session") or "")
        if not NAME_RE.match(session) or not re.match(r"^[A-Za-z0-9._@-]{1,253}$", host):
            continue
        key = "%s/%s" % (host, session)
        listed.add(key)
        if key in seen:
            if seen[key].get("listed", 0) < now - 3600:
                seen[key]["listed"] = now
                changed = True
            continue
        if up is None:
            up = cove_up()
        if not up:
            trouble("the Cove isn't running; will open runs when it is")
            break
        rec = {"run": run.get("id"), "provider": run.get("provider"), "title": run.get("title"),
               "opened": now, "listed": now}
        if already_open(host, session):
            rec["found_open"] = True
            log("%s is already open; remembering it" % key)
        else:
            try:
                rec.update(open_run(run, ensure_frame()))
            except Exception as e:
                trouble("opening %s: %s" % (key, e))
                continue
        seen[key] = rec
        changed = True
    # Forget sessions long gone from the dashboard (a session name never repeats soon).
    for key in [k for k, r in seen.items() if k not in listed and r.get("listed", 0) < now - KEEP_DAYS * 86400]:
        del seen[key]
        changed = True
    if changed:
        save_state(st)


def main():
    once = "--once" in sys.argv[1:]
    if not once:
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        lock = open(STATE + ".lock", "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return   # one is running already
        log("watching %s every %ds" % (URL, INTERVAL))
    while True:
        try:
            poll()
        except Exception as e:   # never die over one bad poll
            trouble("poll failed: %s" % e)
        if once:
            return
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
