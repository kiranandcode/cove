#!/usr/bin/env python3
"""cove-nudge.py SESSION... -- tell an idle parent agent that all its children stopped.

An agent that spawns children sometimes ends its turn instead of calling
wait(), so when the children finish nobody tells it. The Cove runs this on
every Stop/Notification hook event (with that termling's session). For the
termling's parent, and for the termling itself as a parent, it checks:

- every live direct child is idle (its turn ended or it's waiting for input),
- at least one child has hook events the parent hasn't consumed with wait()
  and hasn't already been nudged about,
- the parent itself is idle (mid-turn, e.g. inside wait(), it'll see them; it
  gets checked again at its own Stop).

Then it types a short message into the parent's prompt, waking it first if
cove-sleep.py put it to sleep. Lineage records the child event counts it
nudged about, so each batch of finishes nudges once.
"""
import fcntl, os, re, sys, time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcp"))
import cove_mcp as cm   # noqa: E402

ACTIVITY = os.path.join(cm.DIR, "activity")
WAKE_TIMEOUT = 90.0


def log(msg):
    print(time.strftime("%m-%d %H:%M:%S"), msg, flush=True)


def activity(sess):
    try:
        with open(os.path.join(ACTIVITY, sess)) as f:
            return f.read().split()[0]
    except (OSError, IndexError):
        return ""


def idle(sess):
    """Its turn has ended (Stop) or it's asking for something (Notification)."""
    act = activity(sess)
    if act:
        return act == "idle"
    ev = cm._events(sess)   # no activity file (codex): go by the last hook event
    return bool(ev) and ev[-1].get("event") != "working"


def turn_ends(ev, start):
    """Indices >= start of events that end a turn: a Stop, or a Notification
    asking for something mid-turn. A Notification right after a Stop is only
    Claude's "still waiting for input" reminder, so it doesn't count again."""
    out = []
    for i, e in enumerate(ev):
        prev = ev[i - 1].get("event") if i else None
        if i >= start and (e.get("event") == "Stop" or prev not in ("Stop", "Notification")):
            out.append(i)
    return out


SPINNER = re.compile(r"\S…\s*\(")   # "✻ Flummoxing… (56s · ↓ 1.2k tokens)"


def prompt_ready(t):
    """Claude is sitting at an empty prompt: not mid-turn (spinner), not in a
    dialog (permission, trust), so typed text and Enter land as a message."""
    try:
        rows = cm._screen(t, 14).split("\n")
    except ValueError:
        return False
    if any(SPINNER.search(r) or "Do you want" in r or "esc to interrupt" in r for r in rows):
        return False
    for i, r in enumerate(rows[1:], 1):
        if r.strip() == "❯" and rows[i - 1].strip().startswith("─"):
            return True
    return False


def procs_of(sess):
    """Commands running under the session's abduco."""
    _, desc = cm._pids_of_session(sess)
    if not desc:
        return []
    out = cm.subprocess.run(["/bin/ps", "-o", "command=", "-p", ",".join(map(str, desc))],
                            capture_output=True, text=True).stdout
    return out.splitlines()


def wake(t):
    """Resume a sleeping agent (cove-wake.py) and wait for its prompt."""
    cm._kitten("send-key", "--match", "id:%d" % int(t["pane_id"]), "escape")
    deadline = time.time() + WAKE_TIMEOUT
    last = None
    while time.time() < deadline:
        time.sleep(2.0)
        try:
            scr = cm._screen(t, 30)
        except ValueError:
            continue
        if scr == last and prompt_ready(t):   # Claude's prompt is up and the screen has settled
            return True
        last = scr
    return False


def check(parent, lin, terms):
    kids = [s for s, r in lin.items() if r.get("parent") == parent and not r.get("dead")]
    kids = [s for s in kids if s in terms or cm._pids_of_session(s)[0] is not None]
    if not kids:
        return
    fresh = []
    for s in kids:
        if not idle(s):
            return
        r = lin[s]
        if turn_ends(cm._events(s), max(int(r.get("seen", 0)), int(r.get("nudged", 0)))):
            fresh.append(s)
    if not fresh:
        return
    pt = terms.get(parent)
    if pt is None or activity(parent) == "working":
        return   # mid-turn: it'll get this at its own Stop
    cmds = procs_of(parent)
    asleep = any("cove-wake.py" in c for c in cmds)
    if not asleep and not any(os.path.basename(c.split()[0]) == "claude" for c in cmds if c):
        log("%s: no claude running, skipped" % parent)
        return

    parts = []
    for s in kids:
        ev = cm._events(s)
        last = ev[-1]["event"] if ev else "?"
        name = lin[s].get("name") or s
        parts.append("%s (%s)" % (name, "waiting for input" if last == "Notification" else "finished its turn"))
    msg = ("[cove] All your child termlings have stopped: %s. Call children() or wait() "
           "to read what they did, then carry on. Once a child's work is done, kill() it "
           "unless the user wants to keep talking to it." % "; ".join(parts))

    if asleep:
        log("%s: asleep, waking" % parent)
        if not wake(pt):
            log("%s: woke but no prompt after %ds, skipped" % (parent, WAKE_TIMEOUT))
            return
    if not prompt_ready(pt):
        log("%s: not at an empty prompt, skipped (its own Stop rechecks)" % parent)
        return
    cm._type(pt, msg, True)
    log("%s: nudged about %s" % (parent, ", ".join(fresh)))
    lin = cm.read_lineage()
    for s in kids:
        if s in lin:
            lin[s]["nudged"] = len(cm._events(s))
    cm.write_lineage(lin)


def main():
    sessions = [s for s in sys.argv[1:] if s]
    if not sessions:
        return 2
    time.sleep(1.5)   # let cove-activity.sh (a separate hook) write "idle" first
    os.makedirs(cm.DIR, exist_ok=True)
    with open(os.path.join(cm.DIR, "nudge.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)   # two Stops at once must not nudge twice
        lin = cm.read_lineage()
        terms = {t.get("session"): t for t in cm._terms(lin) if t.get("session")}
        parents = []
        for s in sessions:
            for p in ((lin.get(s) or {}).get("parent"), s):
                if p and p not in parents:
                    parents.append(p)
        for p in parents:
            try:
                check(p, cm.read_lineage(), terms)
            except Exception as e:   # noqa: BLE001 -- one bad parent mustn't stop the rest
                log("%s: %r" % (p, e))
    return 0


if __name__ == "__main__":
    sys.exit(main())
