#!/usr/bin/env python3
"""cove-refresh.py -- move termlings off a dead macOS login session.

abduco masters outlive a logout. After you log back in, every termling whose
master started in the old login session has lost its user context: `whoami`
prints the bare uid, `dscl`/`pgrep` fail, and ssh refuses with "No user exists
for uid 501". Termlings started since the new login are fine (kitty runs there).

A termling is stale when its abduco master started before the current console
login (`last console`). Refreshing one ends it cleanly and relaunches it under
the SAME session name through kitty (cove-recover.py restore --only), so the new
process gets the current login context while the Cove keeps its name, position
and frame, and an agent keeps its children (lineage is keyed by session name):

  - plain shell at its prompt: `exit`, then restore (a shell comes back)
  - Claude Code that is idle (activity hook says idle for >= --idle seconds):
    `/exit`, `exit`, then restore, which types `cove_profiles.py resume claude <id>`
  - a sleeping agent (cove-wake.py): stop the wake helper, `exit`, relaunch it asleep
  - a remote termling whose local attach client is gone: only with `refresh --remote`,
    which reattaches the remote session by name (`cove-remote attach HOST`, no command,
    so no second agent starts); run that from a termling that can ssh
  - anything else (a busy agent, a running job, codex, a live cove-remote attach):
    left alone and reported.

  cove-refresh.py status              which termlings are stale and what would happen
  cove-refresh.py refresh [--only cove-1,cove-2] [--idle SECONDS] [--max N] [--remote] [--reopen] [--dry-run]
  cove-refresh.py auto                refresh what's safe (4 per run), quietly; the watchdog calls this

Turn auto off with: touch ~/.local/state/cove/no-auto-refresh
"""
import argparse, json, os, re, signal, subprocess, sys, time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cove_profiles   # noqa: E402  (resume on an account with usage left)
STATE = os.path.expanduser("~/.local/state/cove")
ACTIVITY = os.path.join(os.environ.get("KITTY_COVE_DIR", "/tmp/cove"), "activity")
LOG = "/tmp/cove-refresh.log"
OPT_OUT = os.path.join(STATE, "no-auto-refresh")
LOCK = os.path.join(STATE, "refresh.lock")
SOCK = os.environ.get("COVE_KITTY_SOCKET", "unix:/tmp/cove-kitty")
KITTEN = os.path.join(HERE, "..", "kitty", "launcher", "kitty.app", "Contents", "MacOS", "kitten")
RECOVER = os.path.join(HERE, "cove-recover.py")


def log(msg):
    with open(LOG, "a") as f:
        f.write("%s %s\n" % (datetime.now().strftime("%m-%d %H:%M:%S"), msg))


def login_time():
    """Start of the current console login (epoch seconds), or None if unknown."""
    try:
        out = subprocess.run(["/usr/bin/last", "-1", "console"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in out.splitlines():
        if "still logged in" in line:
            m = re.search(r"(\w{3} \w{3}\s+\d+ \d+:\d+)", line)
            if m:
                year = datetime.now().year
                t = datetime.strptime("%s %d" % (m.group(1), year), "%a %b %d %H:%M %Y")
                if t > datetime.now():   # logged in last December, read in January
                    t = t.replace(year=year - 1)
                return t.timestamp()
    return None


def processes():
    """pid -> (ppid, start epoch, command)."""
    out = subprocess.run(["/bin/ps", "-Ao", "pid=,ppid=,lstart=,command="], capture_output=True, text=True,
                         timeout=10, env=dict(os.environ, LC_ALL="C")).stdout
    procs = {}
    for line in out.splitlines():
        parts = line.split(None, 7)
        if len(parts) < 8:
            continue
        try:
            start = time.mktime(time.strptime(" ".join(parts[2:7]), "%a %b %d %H:%M:%S %Y"))
        except ValueError:
            continue
        procs[int(parts[0])] = (int(parts[1]), start, parts[7])
    return procs


def masters(procs):
    """cove session -> pid of its abduco master (the daemon, parent 1)."""
    out = {}
    for pid, (ppid, _, cmd) in procs.items():
        m = re.search(r"abduco.* -A (cove-\d+)", cmd)
        if m and ppid == 1:
            out[m.group(1)] = pid
    return out


def children(procs, pid):
    return [p for p, (pp, _, _) in procs.items() if pp == pid]


def activity(sess):
    """('working'|'idle'|None, seconds since it was recorded)."""
    try:
        with open(os.path.join(ACTIVITY, sess)) as f:
            state, when = f.read().split()
        return state, time.time() - int(when)
    except (OSError, ValueError):
        return None, 0


SHELLS = {"zsh", "-zsh", "bash", "-bash", "sh", "fish"}


def job_under(procs, master):
    """(innermost shell pid, the one job running under it or None, why-not)."""
    kids = children(procs, master)
    if len(kids) != 1:
        return None, None, "no single shell under the master"
    shell = kids[0]
    while True:
        jobs = children(procs, shell)
        if not jobs:
            return shell, None, ""
        if len(jobs) > 1:
            return shell, None, "several jobs running"
        name = os.path.basename(procs[jobs[0]][2].split()[0])
        if name not in SHELLS:
            return shell, jobs[0], ""
        shell = jobs[0]   # a nested interactive shell: look inside it


def shell_chain(procs, master):
    """The shells under a master, outermost first, down to the innermost one."""
    chain = []
    kids = children(procs, master)
    while len(kids) == 1 and os.path.basename(procs[kids[0]][2].split()[0]) in SHELLS:
        chain.append(kids[0])
        kids = children(procs, kids[0])
    return chain


def cwd_of(pid):
    try:
        out = subprocess.run(["/usr/sbin/lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
                             capture_output=True, text=True, timeout=10).stdout
        return next((l[1:] for l in out.splitlines() if l.startswith("n")), None)
    except (OSError, subprocess.TimeoutExpired):
        return None


def agent_record(sess):
    """What the SessionStart hook recorded for this termling's agent: {id, cwd, ...}."""
    try:
        with open(os.path.join(STATE, "agents", sess + ".json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def classify(sess, master, procs, lineage, idle_min):
    """dict(action=..., why=..., shell=, job=, cmd=) ; action is shell|claude|asleep|remote|skip."""
    shell, job, why = job_under(procs, master)
    if shell is None or why:
        return dict(action="skip", why=why)
    host = (lineage.get(sess) or {}).get("host")
    if job is None:
        if host:   # its local attach client is gone: reattach the remote session by name
            return dict(action="remote", why="remote termling on %s, not attached" % host, shell=shell)
        return dict(action="shell", why="shell at its prompt", shell=shell)
    cmd = procs[job][2]
    name = os.path.basename(cmd.split()[0])
    if "cove-remote" in cmd:
        return dict(action="skip", why="attached to %s (works until the link drops)" % (host or "a remote"))
    if "cove-wake.py" in cmd:
        return dict(action="asleep", why="sleeping agent", shell=shell, job=job,
                    cmd=cmd[cmd.index("/") if "/" in cmd else 0:])
    if name == "claude":
        state, age = activity(sess)
        aid = agent_record(sess).get("id")
        if not aid:
            return dict(action="skip", why="Claude with no recorded session id")
        if state == "idle" and age >= idle_min:
            return dict(action="claude", why="idle Claude (%ds)" % age, shell=shell, job=job, id=aid)
        return dict(action="skip", why="Claude %s" % (
            "busy" if state == "working" else ("idle only %ds" % age) if state else "activity unknown"))
    return dict(action="skip", why="running %s" % name)


_REMOTE_LS = {}


def remote_alive(host, sess):
    """True/False if `cove-remote ls HOST` lists the session as running; None if the host can't be asked."""
    if host not in _REMOTE_LS:
        try:
            p = subprocess.run([os.path.join(HERE, "bin", "cove-remote"), "ls", host], capture_output=True,
                               text=True, timeout=60, stdin=subprocess.DEVNULL)
            _REMOTE_LS[host] = {l.split()[0]: l.split()[1] for l in p.stdout.splitlines()
                                if l.strip() and len(l.split()) > 1} if p.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            _REMOTE_LS[host] = None
    sessions = _REMOTE_LS[host]
    if sessions is None:
        return None
    return sessions.get(sess) == "running"


def window_for(sess):
    """kitty window id showing this session, or None."""
    try:
        out = subprocess.run([KITTEN, "@", "--to", SOCK, "ls"], capture_output=True, text=True, timeout=20).stdout
        data = json.loads(out)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    for ow in data:
        for tab in ow.get("tabs", []):
            for w in tab.get("windows", []):
                argv = list(w.get("cmdline") or [])
                for p in w.get("foreground_processes", []):
                    argv += p.get("cmdline") or []
                if sess in argv:
                    return w["id"]
    return None


def send(win, text):
    subprocess.run([KITTEN, "@", "--to", SOCK, "send-text", "--match", "id:%d" % win, text],
                   capture_output=True, timeout=20)


def wait(pred, seconds):
    end = time.time() + seconds
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.5)
    return pred()


def relaunch(sess, cwd, parent, cmd):
    """Start the termling again under the same abduco session name, from kitty's (current) login."""
    launch = [KITTEN, "@", "--to", SOCK, "launch", "--type=os-window", "--cwd", cwd or os.path.expanduser("~"),
              "--env", "COVE_SPAWN_SESSION=" + sess]
    if parent:
        launch += ["--env", "COVE_PARENT=" + parent]
    launch.append(os.path.join(HERE, "cove-shell.sh"))
    p = subprocess.run(launch, capture_output=True, text=True, timeout=30)
    if p.returncode:
        return "launch failed: %s" % (p.stderr.strip() or p.stdout.strip())
    pane = p.stdout.strip().splitlines()[-1]
    if cmd:
        time.sleep(1.0)   # let the shell draw its prompt
        subprocess.run([KITTEN, "@", "--to", SOCK, "send-text", "--match", "id:" + pane, cmd + "\r"],
                       capture_output=True, timeout=20)
    return "relaunched in window %s%s" % (pane, (": " + cmd) if cmd else "")


def reopen(sess):
    """Open a viewer window on a session that has none (cove-reattach.sh, as reload-kitty does)."""
    p = subprocess.run([KITTEN, "@", "--to", SOCK, "launch", "--type=os-window",
                        os.path.join(HERE, "cove-reattach.sh"), sess], capture_output=True, text=True, timeout=30)
    if p.returncode:
        return None
    time.sleep(2.0)   # let it attach and repaint
    try:
        return int(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None


def refresh_one(sess, c, lineage, dry, reopen_windowless=False):
    win = window_for(sess)
    if win is None:
        if not reopen_windowless:
            return "skip: no kitty window shows it (use refresh --reopen)"
        if dry:
            return "would open a window on it, then refresh (%s)" % c["action"]
        win = reopen(sess)
        if win is None:
            return "skip: couldn't open a window on it"
    lin = lineage.get(sess) or {}
    # An agent resumes only from its own project directory: prefer what its hook
    # recorded, then the agent process's cwd, then the shell's.
    cwd = (agent_record(sess).get("cwd") if c["action"] in ("claude", "asleep") else None) \
        or (cwd_of(c["job"]) if c.get("job") else None) or cwd_of(c["shell"])
    if c["action"] == "claude":
        cmd = cove_profiles.resume_cmd("claude", c["id"])   # on an account with usage left
    elif c["action"] == "asleep":
        cmd = c["cmd"]
    elif c["action"] == "remote":
        alive = remote_alive(lin["host"], sess)
        if not alive:
            return "skip: remote session %s on %s" % ("not running" if alive is False else "unknown (host unreachable)",
                                                      lin["host"])
        cmd = "%s attach --cwd %s %s" % (os.path.join(HERE, "bin", "cove-remote"), cwd or "~", lin["host"])
    else:
        cmd = ""
    if dry:
        return "would %s via window %d, then relaunch in %s%s" % (
            {"claude": "/exit", "asleep": "stop the wake helper"}.get(c["action"], "exit"), win, cwd,
            (": " + cmd) if cmd else "")
    procs = processes
    if c["action"] == "claude":
        send(win, "/exit\r")
        if not wait(lambda: c["job"] not in procs(), 30):
            return "gave up: Claude did not exit"
    elif c["action"] == "asleep":
        os.kill(c["job"], 15)
        if not wait(lambda: c["job"] not in procs(), 10):
            return "gave up: the wake helper did not stop"
    # End the whole shell chain (a termling can nest shells: abduco -> zsh -> zsh -> ...),
    # innermost first; only idle shells are left at this point, so SIGHUP is a clean exit.
    master = masters(procs()).get(sess)
    chain = shell_chain(procs(), master) if master else []
    for pid in reversed(chain):
        try:
            os.kill(pid, signal.SIGHUP)
        except ProcessLookupError:
            pass
    if not wait(lambda: sess not in masters(procs()), 10):
        try:
            os.kill(master, signal.SIGTERM)   # the master itself; the session ends
        except (ProcessLookupError, TypeError):
            pass
        if not wait(lambda: sess not in masters(procs()), 10):
            return "gave up: the session did not end"
    return relaunch(sess, cwd, lin.get("parent"), cmd)


def plan(only, idle_min):
    login = login_time()
    if login is None:
        return None, [], {}
    procs = processes()
    try:
        with open(os.path.join(STATE, "lineage.json")) as f:
            lineage = json.load(f)
    except (OSError, ValueError):
        lineage = {}
    rows = []
    for sess, pid in masters(procs).items():
        if only and sess not in only:
            continue
        if procs[pid][1] >= login - 5:
            continue
        rows.append((sess, classify(sess, pid, procs, lineage, idle_min)))
    return login, rows, lineage


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["status", "refresh", "auto"])
    ap.add_argument("--only", help="comma-separated cove sessions")
    ap.add_argument("--idle", type=int, default=120, help="seconds a Claude must have been idle (default 120)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--remote", action="store_true",
                    help="also reattach remote termlings whose local client is gone (refresh only; never automatic,"
                         " since attaching can wake a devbox and prompt for a login)")
    ap.add_argument("--reopen", action="store_true",
                    help="refresh only: also open a window on stale sessions that have none, then refresh them")
    ap.add_argument("--max", type=int, default=None, help="refresh at most this many (auto: 4 per run)")
    args = ap.parse_args()
    only = set(args.only.split(",")) if args.only else None

    if args.cmd == "auto":
        if os.path.exists(OPT_OUT):
            return
        import fcntl
        os.makedirs(STATE, exist_ok=True)
        lock = open(LOCK, "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return   # a refresh is already running

    login, rows, lineage = plan(only, args.idle)
    if login is None:
        if args.cmd != "auto":
            print("can't tell when this login started (`last console`); doing nothing")
        return
    if args.cmd == "status":
        print("login since %s; %d stale termlings" % (datetime.fromtimestamp(login).strftime("%m-%d %H:%M"), len(rows)))
        for sess, c in sorted(rows):
            print("  %-16s %-7s %s" % (sess, c["action"], c["why"]))
        return
    budget = args.max if args.max is not None else (4 if args.cmd == "auto" else 10 ** 6)
    order = {"shell": 0, "asleep": 1, "claude": 2, "remote": 3, "skip": 4}
    for sess, c in sorted(rows, key=lambda r: order[r[1]["action"]]):
        if c["action"] == "remote" and not (args.remote and args.cmd == "refresh"):
            c = dict(c, action="skip", why=c["why"] + " (use refresh --remote)")
        if c["action"] != "skip":
            if budget <= 0:
                break
            budget -= 1
        if c["action"] == "skip":
            if args.cmd == "refresh":
                print("%s: skip: %s" % (sess, c["why"]))
            continue
        try:
            result = refresh_one(sess, c, lineage, args.dry_run, args.reopen and args.cmd == "refresh")
        except Exception as e:                                    # noqa: BLE001
            result = "error: %r" % e
        if args.cmd == "refresh":
            print("%s: %s" % (sess, result), flush=True)
        if not args.dry_run:
            log("%s %s: %s" % (sess, c["why"], result))


if __name__ == "__main__":
    main()
