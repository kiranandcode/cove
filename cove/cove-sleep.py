#!/usr/bin/env python3
"""cove-sleep.py -- put an idle termling's agent to sleep to free its memory.

    cove-sleep.py AGENT PID PANE [MIN_IDLE_S]      AGENT: claude | codex | opencode

An agent TUI holds a few hundred MB, plus its MCP servers; a board of agents
that went quiet days ago runs the Mac out of RAM and swap. (macOS already
compresses and swaps idle pages; that is what fills up. Only ending the process
gives the memory back.) Cove.gd (_apply_sleep_policy) calls this for an agent
that has been idle and off screen for hours. It stops the agent and types
cove-wake.py into the termling, which resumes the same conversation in place
the moment the termling is typed into or scrolled.

The agent's own records decide, and anything unclear leaves it running:
  claude    <config dir>/sessions/PID.json: "idle" (not busy / waiting / shell) for MIN_IDLE_S
  codex     the one rollout in ~/.codex/sessions for its cwd written since it started,
            quiet for MIN_IDLE_S
  opencode  the one session in opencode.db for its cwd updated since it started,
            quiet for MIN_IDLE_S
Two live agents of the same kind in one directory can't be told apart: skipped.
"""
import glob, json, os, signal, sqlite3, subprocess, sys, time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cove_profiles
KITTEN = os.environ.get("COVE_KITTEN") or os.path.join(
    HERE, "..", "kitty", "launcher", "kitty.app", "Contents", "MacOS", "kitten")
SOCK = os.environ.get("COVE_KITTY_SOCKET", "unix:/tmp/cove-kitty")
SNAPSHOTS = "/tmp/cove/sleep"   # the last screen of each sleeping agent, for cove-wake.py to repaint
# An agent that won't finish exiting even after SIGKILL (ps state E) means the
# kernel is wedged -- seen 2026-10-28 with a hung FSKit unmount, where every exit
# that touched it blocked until a reboot. Its shell never gets the prompt back, so
# cove-wake.py can't run and the termling is lost. Its pid goes here, and nothing
# else is put to sleep while that pid lingers.
WEDGED = os.path.join(SNAPSHOTS, "wedged-pid")


class Skip(Exception):
    pass


def log(msg):
    print("%s %s" % (time.strftime("%m-%d %H:%M:%S"), msg), flush=True)


def ps(*args):
    return subprocess.run(["/bin/ps", *args], capture_output=True, text=True).stdout


def cwd_of(pid):
    out = subprocess.run(["/usr/sbin/lsof", "-a", "-d", "cwd", "-p", str(pid), "-Fn"],
                         capture_output=True, text=True).stdout
    return next((l[1:] for l in out.splitlines() if l.startswith("n")), "")


def started_at(pid):
    s = ps("-o", "lstart=", "-p", str(pid)).strip()
    return datetime.strptime(s, "%a %b %d %H:%M:%S %Y").timestamp() if s else 0.0


def alone_in_cwd(agent, pid, cwd):
    """No other live `agent` TUI shares this cwd (else its session is ambiguous)."""
    for line in ps("-Ao", "pid=,args=").splitlines():
        p, args = line.split(None, 1)
        argv = args.split()
        if "app-server" in argv:
            continue   # codex's shared background daemon, not a TUI
        if int(p) != pid and os.path.basename(argv[0]) == agent and cwd_of(int(p)) == cwd:
            return False
    return True


def _proc_tree():
    procs, kids = {}, {}
    for line in ps("-Ao", "pid=,ppid=,command=").splitlines():
        sp = line.split(None, 2)
        if len(sp) == 3:
            procs[int(sp[0])] = sp[2]
            kids.setdefault(int(sp[1]), []).append(int(sp[0]))
    return procs, kids


def _env_of(pid, key):
    m = __import__("re").search(r"(?:^|\s)%s=(\S+)" % key, ps("-E", "-o", "command=", "-p", str(pid)))
    return m.group(1) if m else ""


def pending_work(pid, info):
    """Kiran 2026-12-13: "it should be auto resuming if it has monitors or the children make press".
    An agent idle at its prompt is NOT asleep-able while it still has work in flight:
      - a Bash command, background job or Monitor still running (a descendant shell from its snapshot);
      - a recurring /loop or CronCreate job not deleted (session-only: sleeping would lose it);
      - live child termlings it leads (cove lineage), local or on another host.
    Returns a short reason, or "" if none."""
    procs, kids = _proc_tree()
    stack, seen = list(kids.get(pid, [])), set()
    while stack:
        q = stack.pop()
        if q in seen:
            continue
        seen.add(q)
        if "shell-snapshots/snapshot-" in procs.get(q, ""):
            return "a shell command or Monitor still running (pid %d)" % q
        stack.extend(kids.get(q, []))
    sid = info.get("sessionId") or ""
    for t in glob.glob(os.path.join(cove_profiles.config_dir(info.get("profile")), "projects", "*", sid + ".jsonl")):
        try:
            txt = open(t, errors="replace").read()
        except OSError:
            continue
        made = gone = 0
        wake = None
        for line in txt.splitlines():
            if '"tool_use"' not in line or ('Cron' not in line and 'ScheduleWakeup' not in line):
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            for c in ((e.get("message") or {}).get("content") or []):
                if not isinstance(c, dict) or c.get("type") != "tool_use":
                    continue
                n, inp = c.get("name"), c.get("input") or {}
                if n == "CronCreate" and inp.get("recurring", True):
                    made += 1
                elif n == "CronDelete":
                    gone += 1
                elif n == "ScheduleWakeup":
                    wake = None if inp.get("stop") else (e.get("timestamp"), inp.get("delaySeconds") or 0)
        if wake:
            try:
                due = datetime.fromisoformat(wake[0].replace("Z", "+00:00")).timestamp() + float(wake[1])
            except (TypeError, ValueError):
                due = 0
            if due > time.time() - 600:
                return "a /loop wake-up due"
        if made > gone:
            return "a scheduled /loop or cron job"
    sess = _env_of(pid, "COVE_SESSION")
    if sess:
        try:
            sys.path.insert(0, os.path.join(HERE, "mcp"))
            import cove_mcp as cm
            lin = cm.read_lineage()
            live = [s for s, r in lin.items() if r.get("parent") == sess and not r.get("dead")
                    and (r.get("host") or cm._pids_of_session(s)[0] is not None)]
            if live:
                return "%d live child termling(s), e.g. %s" % (len(live), live[0])
        except Exception as ex:
            return "lineage unreadable (%s); staying awake" % ex
    return ""


def claude_session(pid, min_idle):
    # sessions/PID.json is in the config dir of the account it runs under
    # (agent-profile), not always ~/.claude.
    info = cove_profiles.claude_session_info(pid)
    if not info:
        raise Skip("no Claude session file")
    if not info.get("sessionId") or info.get("kind", "interactive") != "interactive":
        raise Skip("not an interactive session")
    idle = time.time() - info.get("statusUpdatedAt", 0) / 1000
    if info.get("status") != "idle" or idle < min_idle:
        raise Skip("%s for %.1f h" % (info.get("status"), idle / 3600))
    busy = pending_work(pid, info)
    if busy:
        raise Skip("idle at its prompt but still has work pending: %s" % busy)
    try:   # it wakes on this account (or another with usage left)
        cove_profiles.set_pref(info["sessionId"], info["profile"])
    except OSError:
        pass
    return info["sessionId"], idle


def codex_session(pid, min_idle):
    cwd, since = cwd_of(pid), started_at(pid)
    if not cwd or not alone_in_cwd("codex", pid, cwd):
        raise Skip("another codex shares %s" % cwd)
    found = []
    for path in glob.glob(os.path.expanduser("~/.codex/sessions/*/*/*/rollout-*.jsonl")):
        mtime = os.path.getmtime(path)
        if mtime < since:
            continue
        try:
            with open(path) as f:
                meta = json.loads(f.readline()).get("payload", {})
        except (OSError, ValueError):
            continue
        if meta.get("cwd") == cwd and meta.get("id"):
            found.append((mtime, meta["id"]))
    if len(found) != 1:
        raise Skip("%d codex sessions in %s since it started" % (len(found), cwd))
    idle = time.time() - found[0][0]
    if idle < min_idle:
        raise Skip("active %.1f h ago" % (idle / 3600))
    return found[0][1], idle


def opencode_session(pid, min_idle):
    cwd, since = cwd_of(pid), started_at(pid)
    if not cwd or not alone_in_cwd("opencode", pid, cwd):
        raise Skip("another opencode shares %s" % cwd)
    db = os.path.expanduser("~/.local/share/opencode/opencode.db")
    try:
        con = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=5)
        rows = con.execute("SELECT id, time_updated FROM session WHERE directory = ? AND parent_id IS NULL"
                           " AND time_archived IS NULL AND time_updated >= ?", (cwd, since * 1000)).fetchall()
        con.close()
    except sqlite3.Error as e:
        raise Skip("opencode.db: %s" % e)
    if len(rows) != 1:
        raise Skip("%d opencode sessions in %s since it started" % (len(rows), cwd))
    idle = time.time() - rows[0][1] / 1000
    if idle < min_idle:
        raise Skip("active %.1f h ago" % (idle / 3600))
    return rows[0][0], idle


SESSION = {"claude": claude_session, "codex": codex_session, "opencode": opencode_session}


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def exiting(pid):
    return "E" in ps("-o", "stat=", "-p", str(pid))


def wedged_pid():
    """The pid of an earlier agent still stuck exiting, else None."""
    try:
        pid = int(open(WEDGED).read().strip())
    except (OSError, ValueError):
        return None
    if alive(pid) and exiting(pid):
        return pid
    try:
        os.unlink(WEDGED)   # it finally went (or a reboot reused nothing): sleep again
    except OSError:
        pass
    return None


def stop(pid):
    """SIGTERM, then SIGKILL; True once the process is gone."""
    os.kill(pid, signal.SIGTERM)
    for _ in range(150):
        if not alive(pid):
            return True
        time.sleep(0.1)
    log("pid %d ignored SIGTERM; SIGKILL" % pid)
    # It leads its own job's process group (the shell's job control), so its MCP
    # servers go with it; never the shell's group.
    try:
        if os.getpgid(pid) == pid:
            os.killpg(pid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    for _ in range(50):
        if not alive(pid):
            return True
        time.sleep(0.1)
    return False


def snapshot(pane, sid):
    """Save what the termling shows now (with colours), so the sleeping termling
    keeps showing it instead of a shell prompt. "" if kitty wouldn't say."""
    p = subprocess.run([KITTEN, "@", "--to", SOCK, "get-text", "--match", "id:%d" % pane,
                        "--extent", "screen", "--ansi"], capture_output=True)
    if p.returncode or not p.stdout.strip():
        return ""
    os.makedirs(SNAPSHOTS, exist_ok=True)
    path = os.path.join(SNAPSHOTS, "%s.ansi" % sid)
    with open(path, "wb") as f:
        f.write(p.stdout)
    return path


def main():
    if len(sys.argv) < 4 or sys.argv[1] not in SESSION:
        print(__doc__.splitlines()[2].strip(), file=sys.stderr)
        return 2
    agent, pid, pane = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
    min_idle = float(sys.argv[4]) if len(sys.argv) > 4 else 3 * 3600
    stuck = wedged_pid()
    if stuck:
        log("pane %d: %s %d stays awake: pid %d is still stuck exiting (kernel wedged?)"
            % (pane, agent, pid, stuck))
        return 1
    if os.path.basename(ps("-o", "comm=", "-p", str(pid)).strip()) != agent:
        log("pane %d: pid %d is no longer %s; leaving it" % (pane, pid, agent))
        return 1
    try:
        sid, idle = SESSION[agent](pid, min_idle)
    except Skip as e:
        log("pane %d: %s %d stays awake: %s" % (pane, agent, pid, e))
        return 1
    log("pane %d: %s %d (%s, idle %.1f h) -> asleep" % (pane, agent, pid, sid, idle / 3600))
    snap = snapshot(pane, sid)
    if not stop(pid):
        state = ps("-o", "stat=", "-p", str(pid)).strip()
        if "E" in state:
            os.makedirs(SNAPSHOTS, exist_ok=True)
            with open(WEDGED, "w") as f:
                f.write("%d\n" % pid)
        log("pane %d: pid %d won't exit after SIGKILL (state %s); no more sleeping until it "
            "does. Its shell is stuck behind it; resume by hand with session %s"
            % (pane, pid, state or "?", sid))
        return 1
    time.sleep(1.5)   # the shell redraws its prompt
    # ^U clears anything left on the prompt line; the leading space keeps the
    # command out of zsh history (with HIST_IGNORE_SPACE).
    cmd = "\x15 %s %s %s%s\r" % (os.path.join(HERE, "cove-wake.py"), agent, sid,
                                 " " + snap if snap else "")
    p = subprocess.run([KITTEN, "@", "--to", SOCK, "send-text", "--match", "id:%d" % pane, cmd],
                       capture_output=True, text=True)
    if p.returncode:
        log("pane %d: send-text failed (%s); resume it by hand with session %s"
            % (pane, (p.stderr or p.stdout).strip(), sid))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
