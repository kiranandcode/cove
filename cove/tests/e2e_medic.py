#!/usr/bin/env python3
"""End-to-end check of the medic against the live Cove.

0. Every Claude termling's screen must be readable and at least one must show
   Claude's input box: otherwise kitty or Claude's screen format broke, and
   "nothing stuck" would mean nothing. The installed Claude version is printed.
1. Every Claude termling whose screen shows a usage limit (a plain regex here,
   wider than the medic's own judgement, so the test isn't the code under test
   grading itself) is a case. The medic's plan says which it will move. A case
   it won't move passes only if this test sees why on its own: something typed
   or said after the limit line, or every logged-in account out (limits()), or
   the agent moved in the last 10 min. Any other skip, and every
   infrastructure reason (ssh, a link down, an unknown account), fails.
2. It asks the running Cove to send its shoggoths (the `shoggoth` command, job
   medic) and checks the Cove answered that request.
3. Each planned agent passes only when all of these hold:
   - the old Claude process is gone (local pid, or the remote pid on its host);
   - a Claude runs in that termling on the account the medic chose;
   - no limit dialog or account dialog is on its screen;
   - it took up work again: one more carry-on message is on screen than before
     the run (so it was submitted, not left over from a redrawn history), the
     prompt line doesn't still hold it, and after it a spinner or a reply (⏺).
   It moves nothing itself: the Cove does, exactly as on its 30 s tick.

    python3 tests/e2e_medic.py [--wait 300]
    python3 tests/e2e_medic.py --provoke SESSION [--text MSG] [--wait 300]

--provoke makes a case: it types MSG (default: just Enter, sending whatever is
in the box) into an idle Claude termling whose account is out, waits for the
usage limit to show, then runs the checks in 3 on that agent alone.

Exit 0: every planned agent checked out. 1: a check failed, or a case could not
be checked. 2: nothing was stuck, so nothing was tested (said, not passed).
"""
import json
import os
import re
import subprocess
import sys
import time
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import cove_profiles as cp  # noqa: E402

DIR = os.environ.get("KITTY_COVE_DIR", "/tmp/cove")
ON_SCREEN = re.compile(r"hit your [a-z ]*limit|usage limit reached|Stop and wait for limit to reset", re.I)
# Reasons the medic may leave a limited agent where it is without that being a fault.
# (each is re-checked here before a case passes; see why_left)
FINE = ("every account is out", "limit already reset")


def claude_pid_in(sess):
    """The local Claude process inside abduco session `sess`, else -1."""
    ps = subprocess.run(["/bin/ps", "-Ao", "pid=,ppid=,command="], capture_output=True, text=True).stdout
    rows = [l.split(None, 2) for l in ps.splitlines() if len(l.split(None, 2)) == 3]
    kids = {}
    for pid, ppid, cmd in rows:
        kids.setdefault(int(ppid), []).append((int(pid), cmd))
    todo = [int(p) for p, _, c in rows if "abduco" in c and (" %s " % sess) in c + " "]
    while todo:
        p = todo.pop()
        for k, cmd in kids.get(p, []):
            if os.path.basename(cmd.split()[0]) == "claude":
                return k
            todo.append(k)
    return -1


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def now_on(item):
    """(account now, old process gone, error) for a planned agent."""
    if item.get("host"):
        link = cp.remote_link(item["session"])
        new = cp.remote_call(item["host"], "inspect", int(link.get("pid", -1))) if link else {"error": "no link file"}
        old = cp.remote_call(item["host"], "inspect", item["rpid"])
        gone = bool(old.get("error")) and "pid" in str(old.get("error"))
        acct = new.get("email", "") if not new.get("error") else ""
        return (acct, gone, new.get("error", ""))
    pid = claude_pid_in(item["session"])
    acct = cp.claude_session_info(pid).get("profile", "") if pid > 0 else ""
    return (acct, not alive(item["pid"]), "" if pid > 0 else "no Claude process in the termling")


def nudges(lines):
    return sum(1 for l in lines if cp.NUDGE[:40] in l)


def took_up_work(lines, before):
    """A new carry-on message (one more than before the run) was submitted and
    a turn ran after it: a spinner or a reply (⏺) below it, and the input box
    no longer holds it."""
    if nudges(lines) <= before:
        return False
    at = max(i for i, l in enumerate(lines) if cp.NUDGE[:40] in l)
    box = max((i for i, l in enumerate(lines) if "─" * 20 in l), default=len(lines))
    if at > box - 4 and any(l.lstrip().startswith("❯ " + cp.NUDGE[:20]) for l in lines[at - 1:at + 1]):
        return False   # still sitting in the prompt, unsent
    after = lines[at + 1:]
    return cp.busy_screen(after) or any(l.lstrip().startswith("⏺") for l in after)


def why_left(lines):
    """This test's own reading of why a limited agent isn't stuck, else ""."""
    hit = max((i for i, l in enumerate(lines) if ON_SCREEN.search(l)), default=-1)
    for l in lines[hit + 1:]:
        t = l.strip().replace("\xa0", " ")
        if (t.startswith("❯ ") and len(t) > 2) or (t.startswith("⏺") and "How is Claude doing" not in t):
            return "something typed or said after the limit"
    out = cp.limits()
    usable = [n for n in cp.names() if cp.logged_in(n)]
    if usable and all(n in out for n in usable):
        return "every logged-in account is out (%s)" % ", ".join(usable)
    return ""


def reply_to(req, wait=10.0):
    end = time.time() + wait
    while time.time() < end:
        try:
            with open(os.path.join(DIR, "replies.jsonl")) as f:
                for line in f.readlines()[-200:]:
                    if req in line:
                        return json.loads(line)
        except (OSError, ValueError):
            pass
        time.sleep(0.5)
    return None


def provoke(sess, text, wait):
    st = json.load(open(os.path.join(DIR, "state.json")))
    t = next((t for t in st["terminals"] if t.get("session") == sess), None)
    if t is None or t.get("agent") != "claude":
        print("FAIL: %s isn't a Claude termling on the board" % sess)
        return 1
    pane, link = int(t["pane_id"]), cp.remote_link(sess)
    if link:
        r = cp.remote_call(link["host"], "inspect", int(link.get("pid", -1)))
        if r.get("error"):
            print("FAIL: inspect on %s: %s" % (link["host"], r["error"]))
            return 1
        cur = cp.email_profile(r["email"])
        item = {"session": sess, "pane": pane, "pid": -1, "host": link["host"], "rpid": int(link["pid"])}
    else:
        pid = claude_pid_in(sess)
        cur = cp.claude_session_info(pid).get("profile", "")
        item = {"session": sess, "pane": pane, "pid": pid}
    if cur not in cp.limits():
        print("FAIL: %s runs on %r, which isn't out: typing would just start a turn" % (sess, cur))
        return 1
    to, why = cp.pick(cur)
    if to in cp.limits():
        print("NOT TESTED: every account is out; nowhere to move it")
        return 2
    item.update({"from": cur, "to": to, "to_email": cp.profile_email(to) if link else ""})
    lines = cp.screen_lines(pane)
    before = nudges(lines)
    print("claude in %s runs on %s (out); expect it moved to %s%s" % (sess, cur, to, " on " + link["host"] if link else ""))
    k, sock = cp._kitten()
    if text:
        subprocess.run([k, "@", "--to", sock, "send-text", "--match", "id:%d" % pane, text], timeout=10)
        time.sleep(0.5)
    subprocess.run([k, "@", "--to", sock, "send-text", "--match", "id:%d" % pane, "\r"], timeout=10)
    start = time.time()
    while time.time() < start + 90:
        time.sleep(2)
        l2 = cp.screen_lines(pane)
        if cp.screen_dialog(l2) or cp.screen_limit(l2):
            print("  limit on screen after %.0fs" % (time.time() - start))
            break
    else:
        print("FAIL: no usage limit showed within 90s of sending")
        return 1
    end = time.time() + wait
    while time.time() < end:
        time.sleep(5)
        l2 = cp.screen_lines(pane)
        acct, gone, err = now_on(item)
        want = item["to_email"] or to
        dialogs = cp.screen_dialog(l2) or cp.account_dialog(l2[-40:]) is not None
        if acct == want and gone and not dialogs and took_up_work(l2, before):
            print("  ok   moved to %s, old process gone, working again (%.0fs after the limit)" % (acct, time.time() - start))
            return 0
    print("  FAIL after %.0fs: account %r (wanted %s), old process %s, dialog: %s%s" % (
        wait, acct, want, "gone" if gone else "STILL RUNNING", bool(dialogs), ", error: " + err if err else ""))
    for l in [l for l in l2 if l.strip()][-6:]:
        print("         | " + l[:110])
    return 1


def main():
    wait = float(sys.argv[sys.argv.index("--wait") + 1]) if "--wait" in sys.argv else 300.0
    if "--provoke" in sys.argv:
        text = sys.argv[sys.argv.index("--text") + 1] if "--text" in sys.argv else ""
        return provoke(sys.argv[sys.argv.index("--provoke") + 1], text, wait)
    st = json.load(open(os.path.join(DIR, "state.json")))
    names = {t["session"]: (t.get("name") or t["session"])[:26] for t in st["terminals"]}
    agents, cases, bad, screens, boxes = [], [], [], {}, 0
    try:
        ver = subprocess.run(["claude", "--version"], capture_output=True, text=True, timeout=20).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        ver = "unknown"
    print("claude %s" % ver)
    for t in st["terminals"]:
        if t.get("agent") != "claude" or not t.get("session"):
            continue
        sess, pane = t["session"], int(t["pane_id"])
        pid = -1 if cp.remote_link(sess) else claude_pid_in(sess)
        agents.append((sess, pid, pane))
        lines = cp.screen_lines(pane)
        screens[sess] = lines
        if not lines:
            print("  FAIL %-16s %-26s screen unreadable (kitty remote control)" % (sess, names[sess]))
            bad.append(sess)
            continue
        boxes += cp._input_box(lines[-40:]) or cp.busy_screen(lines)
        if any(ON_SCREEN.search(l) for l in lines[-30:]):
            cases.append(sess)
    if agents and not boxes:
        print("FAIL: no Claude screen shows its input box or a spinner: Claude's screen format changed?")
        return 1
    skipped = []
    plan = cp.medic_plan(agents, skipped)
    planned = {p["session"] for p in plan}
    why = dict(skipped)
    print("%d Claude termlings, %d show a usage limit, %d planned to move" % (len(agents), len(cases), len(plan)))
    for s in cases:
        if s in planned:
            continue
        r = why.get(s, "")
        own = why_left(screens[s])
        if r.startswith("moved in the last") or own:
            print("  left %-16s %-26s %s" % (s, names[s], own or r))
        elif not r or r.startswith(FINE):
            print("  FAIL %-16s %-26s left (medic: %s) but this test sees it stuck" % (s, names[s], r or "not stuck"))
            bad.append(s)
        else:
            print("  FAIL %-16s %-26s couldn't check: %s" % (s, names[s], r))
            bad.append(s)
    if not plan:
        print("NOT TESTED: no agent to move right now%s" % ("; and some cases couldn't be checked" if bad else ""))
        return 1 if bad else 2
    for p in plan:
        print("  move %-16s %-26s %s -> %s%s" % (p["session"], names[p["session"]], p["from"], p["to"],
                                                " on " + p["host"] if p.get("host") else ""))
    before = {p["session"]: nudges(screens.get(p["session"], [])) for p in plan}
    start = time.time()
    req = uuid.uuid4().hex[:12]
    with open(os.path.join(DIR, "commands.jsonl"), "a") as f:
        f.write(json.dumps({"session": "", "cmd": "shoggoth", "job": "medic", "req": req}) + "\n")
    r = reply_to(req)
    if r is None or not r.get("ok"):
        print("FAIL: the Cove didn't take the medic command (%s)" % ("no reply" if r is None else r.get("error")))
        return 1
    end, done, last = start + wait, {}, {}
    while time.time() < end and len(done) < len(plan):
        time.sleep(5)
        for p in plan:
            s = p["session"]
            if s in done:
                continue
            lines = cp.screen_lines(p["pane"])
            acct, gone, err = now_on(p)
            want = p.get("to_email") or p["to"]
            dialogs = cp.screen_dialog(lines) or cp.account_dialog(lines[-40:]) is not None
            last[s] = (acct, gone, err, dialogs, lines)
            if acct == want and gone and not dialogs and took_up_work(lines, before[s]):
                done[s] = acct
                print("  ok   %-16s on %s, old process gone, working again (%.0fs)" % (s, acct, time.time() - start))
    logp = os.environ.get("COVE_SHOGGOTH_LOG", "/tmp/cove-shoggoths.log")
    log = open(logp).read() if os.path.exists(logp) else None
    for p in plan:
        s = p["session"]
        if s in done:
            continue
        bad.append(s)
        acct, gone, err, dialogs, lines = last.get(s, ("", False, "never checked", False, []))
        went = "no shoggoth log, so unknown whether one went" if log is None else (
            "a shoggoth went" if ("start medic:%d" % p["pid"]) in log else "no shoggoth was sent (medic cooldown or a skip)")
        print("  FAIL %-16s %s; account now %r (wanted %s), old process %s, dialog on screen: %s%s" % (
            s, went,
            acct, p.get("to_email") or p["to"], "gone" if gone else "STILL RUNNING", bool(dialogs),
            ", error: " + err if err else ""))
        for l in [l for l in lines if l.strip()][-5:]:
            print("         | " + l[:110])
    print("%d/%d moved, old process gone and working again" % (len(done), len(plan)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
