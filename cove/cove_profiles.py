#!/usr/bin/env python3
"""cove_profiles.py -- resume Claude agents on an account that has usage left.

Several Claude accounts sit side by side as `agent-profile` profiles: one config
dir each (~/.local/share/vibux/agent-profiles/claude/NAME; "default" is
~/.claude). A resumed agent (cove-wake, unpark, cove-recover, cove-refresh)
used to come back on the default account, which may be out of its weekly
limit; this picks the account instead.

    cove_profiles.py resume claude SID [--profile NAME] [--dry]   exec the agent on the best account
    cove_profiles.py list [--session COVE_SESS] [--pid PID] [--json]   accounts, which are out and until when
    cove_profiles.py switch COVE_SESS PROFILE [PID PANE]  move a termling's Claude to PROFILE
    cove_profiles.py mark PROFILE "You've hit your weekly limit · resets Dec 9 at 10pm (America/New_York)"
    cove_profiles.py clear PROFILE                        forget that PROFILE is out

Which account is out comes from the StopFailure hook (hooks/cove-limit.sh),
which appends Claude Code's "You've hit your ... limit · resets ..." line with
the profile it ran under to ~/.local/state/cove/profile-limits.jsonl.

Which account a conversation belongs to: what the user picked for it (switch),
else what its SessionStart hook recorded (agents/<termling>.json "profile"),
else the agent-profile selection. Transcripts are per config dir, so before
resuming on another account the transcript is linked into that account's
projects dir (the profiles were set up the same way: project dirs symlinked to
~/.claude/projects).
"""
import datetime, glob, json, os, re, subprocess, sys, time

HOME = os.path.expanduser("~")
PROFILES = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.join(HOME, ".local/share"),
                        "vibux/agent-profiles/claude")
SELECTION = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config"),
                         "vibux/agent-profiles/claude-current")
AGENT_PROFILE = os.path.join(HOME, ".local/bin/agent-profile")
STATE = os.path.join(HOME, ".local/state/cove")
AGENTS = os.path.join(STATE, "agents")
LIMITS = os.path.join(STATE, "profile-limits.jsonl")
PREFS = os.path.join(STATE, "profile-prefs.json")     # claude session id -> {profile, at}: picked or last seen
UNPARSED_S = 3600   # a limit line whose reset time we can't read counts for an hour
NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,31}$")


# --- accounts ------------------------------------------------------------------

def config_dir(name):
    return os.path.join(HOME, ".claude") if name == "default" else os.path.join(PROFILES, name)


def _claude_json(name):
    # default keeps its .claude.json in $HOME; a profile keeps it in its config dir.
    return os.path.join(HOME, ".claude.json") if name == "default" else os.path.join(config_dir(name), ".claude.json")


def logged_in(name):
    d = config_dir(name)
    if os.path.exists(os.path.join(d, ".credentials.json")):
        return True
    try:
        with open(_claude_json(name)) as f:
            return '"oauthAccount"' in f.read()
    except OSError:
        return False


def names():
    out = ["default"]
    for d in sorted(glob.glob(os.path.join(PROFILES, "*/"))):
        n = os.path.basename(d.rstrip("/"))
        if NAME_RE.match(n) and n != "default":
            out.append(n)
    return out


def selected():
    try:
        with open(SELECTION) as f:
            n = f.readline().strip()
        return n if NAME_RE.match(n) else "default"
    except OSError:
        return "default"


# --- limits --------------------------------------------------------------------

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_RESET = re.compile(r"resets\s+(?:(?P<mon>[A-Za-z]{3})[a-z]*\s+(?P<day>\d{1,2})(?:,|\s+at)?\s+)?"
                    r"(?P<h>\d{1,2})(?::(?P<m>\d\d))?\s*(?P<ap>am|pm)\s*(?:\((?P<tz>[^)]+)\))?", re.I)


def parse_reset(text, now=None):
    """When a "You've hit your ... limit · resets ..." line says the limit ends
    (epoch seconds), else None."""
    now = now or time.time()
    m = re.search(r"limit reached\|(\d{9,})", text or "")
    if m:
        return float(m.group(1))
    m = _RESET.search(text or "")
    if not m:
        return None
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(m.group("tz").strip()) if m.group("tz") else None
    except Exception:
        tz = None
    here = datetime.datetime.fromtimestamp(now, tz) if tz else datetime.datetime.fromtimestamp(now).astimezone()
    h = int(m.group("h")) % 12 + (12 if m.group("ap").lower() == "pm" else 0)
    mi = int(m.group("m") or 0)
    if m.group("mon"):
        mon = _MONTHS.get(m.group("mon")[:3].lower())
        if not mon:
            return None
        try:
            at = here.replace(month=mon, day=int(m.group("day")), hour=h, minute=mi, second=0, microsecond=0)
        except ValueError:   # "Feb 29" in a non-leap year
            return None
        if at.timestamp() < now - 40 * 86400:   # "resets Jan 2" seen in late December
            at = at.replace(year=at.year + 1)
    else:
        at = here.replace(hour=h, minute=mi, second=0, microsecond=0)
        if at.timestamp() < now - 600:
            at += datetime.timedelta(days=1)
    return at.timestamp()


def record_limit(profile, text, session="", source="mark"):
    os.makedirs(STATE, exist_ok=True)
    with open(LIMITS, "a") as f:
        f.write(json.dumps({"profile": profile, "text": text, "session": session,
                            "source": source, "at": time.time()}) + "\n")


def limits(now=None):
    """{profile: {"until": epoch, "text": ...}} for accounts out of usage now."""
    now = now or time.time()
    out = {}
    try:
        with open(LIMITS) as f:
            lines = f.readlines()[-500:]
    except OSError:
        return out
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        p, at = r.get("profile") or "default", float(r.get("at") or 0)
        if r.get("clear"):
            out.pop(p, None)
            continue
        until = parse_reset(r.get("text", ""), at) or at + UNPARSED_S
        if until > now:
            out[p] = {"until": until, "text": r.get("text", ""), "at": at}
    return out


def until_label(until):
    t = datetime.datetime.fromtimestamp(until)
    today = datetime.date.today()
    hm = t.strftime("%-I:%M%p").replace(":00", "").lower()
    if t.date() == today:
        return hm
    if t.date() == today + datetime.timedelta(days=1):
        return "tomorrow " + hm
    return t.strftime("%a %b %-d ") + hm


# --- which account for a conversation --------------------------------------------

def _load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def known(sid):
    """(profile, when) this conversation was last put on or seen running under:
    the newest of a switch / cove-sleep note (PREFS) and its SessionStart
    hook records. (None, 0) if nothing says."""
    p = _load(PREFS, {}).get(sid)
    best, t = (p.get("profile"), float(p.get("at") or 0)) if isinstance(p, dict) else (None, 0.0)
    for path in glob.glob(os.path.join(AGENTS, "*.json")):
        r = _load(path, {})
        if r.get("id") == sid and r.get("profile") and float(r.get("time") or 0) > t:
            best, t = r["profile"], float(r.get("time") or 0)
    return best, t


def preferred(sid):
    return known(sid)[0] or selected()


def set_pref(sid, profile):
    prefs = _load(PREFS, {})
    prefs[sid] = {"profile": profile, "at": time.time()}
    os.makedirs(STATE, exist_ok=True)
    tmp = PREFS + ".tmp"
    with open(tmp, "w") as f:
        json.dump(prefs, f, indent=1)
    os.replace(tmp, PREFS)


def pick(prefer):
    """(profile, why): `prefer` unless it is out of usage, then the first other
    logged-in account that isn't; if every account is out, `prefer` anyway."""
    out = limits()
    if prefer not in out and logged_in(prefer):
        return prefer, ""
    why = ("%s is out until %s" % (prefer, until_label(out[prefer]["until"]))) if prefer in out \
        else "%s isn't logged in" % prefer
    for n in [selected()] + names():
        if n != prefer and n not in out and logged_in(n):
            return n, why
    soonest = min((n for n in out if logged_in(n)), key=lambda n: out[n]["until"], default=prefer)
    return soonest, why + "; every account is out" + ("" if soonest == prefer else ", %s resets first" % soonest)


# --- transcripts -----------------------------------------------------------------

def find_transcript(sid):
    """(project dir name, real path of <sid>.jsonl) from any account, else (None, None)."""
    for n in names():
        for p in glob.glob(os.path.join(config_dir(n), "projects", "*", sid + ".jsonl")):
            return os.path.basename(os.path.dirname(p)), os.path.realpath(p)
    return None, None


def make_visible(profile, sid):
    """Link the conversation's transcript into `profile`'s projects dir so
    `claude --resume SID` finds it there. Appends then land in the one file."""
    proj, real = find_transcript(sid)
    if not real:
        return False
    pdir = os.path.join(config_dir(profile), "projects", proj)
    if os.path.exists(os.path.join(pdir, sid + ".jsonl")):
        return True
    src = os.path.dirname(real)
    os.makedirs(os.path.dirname(pdir), exist_ok=True)
    if not os.path.lexists(pdir):
        os.symlink(src, pdir)   # the whole project, as the profiles were set up
        return True
    os.symlink(real, os.path.join(pdir, sid + ".jsonl"))
    side = os.path.join(src, sid)   # subagent transcripts and tool results
    if os.path.isdir(side) and not os.path.lexists(os.path.join(pdir, sid)):
        os.symlink(side, os.path.join(pdir, sid))
    return True


def env_for(profile, env=None):
    """`env` (default os.environ) set up to run claude on `profile`'s account."""
    env = dict(os.environ if env is None else env)
    env.pop("CLAUDE_CONFIG_DIR", None)
    if profile != "default":
        env["CLAUDE_CONFIG_DIR"] = config_dir(profile)
    env["VIBUX_AGENT_PROVIDER"], env["VIBUX_AGENT_PROFILE"] = "claude", profile
    return env


LIMIT_RE = re.compile(r"(hit your [a-z ]*limit|usage limit reached)", re.I)


def resume_argv(sid, profile):
    if os.access(AGENT_PROFILE, os.X_OK):
        return [AGENT_PROFILE, "run", profile, "--resume", sid]
    return ["claude", "--resume", sid]


def resume_cmd(agent, sid, profile=None):
    """The shell line that resumes this conversation (for typing into a termling).
    claude goes through `resume`, so the account is picked when it runs."""
    if agent != "claude":
        return {"codex": "codex resume %s", "opencode": "opencode --session %s"}[agent] % sid
    here = os.path.abspath(__file__)
    return "%s resume claude %s%s" % (here, sid, " --profile " + profile if profile else "")


# --- commands ----------------------------------------------------------------------

def cmd_resume(args):
    agent, sid = args[0], args[1]
    if agent != "claude":
        os.execvp("/bin/sh", ["/bin/sh", "-c", resume_cmd(agent, sid)])
    # Where it last ran or was moved to (switch); else the account the caller
    # remembered (a park block); else the agent-profile selection.
    given = args[args.index("--profile") + 1] if "--profile" in args else ""
    want = known(sid)[0] or given or selected()
    profile, why = pick(want)
    if why:
        sys.stderr.write("\033[2m%s%s\033[0m\r\n" % (why, "; resuming on " + profile if profile != want else ""))
    if "--dry" in args:
        print(" ".join(resume_argv(sid, profile)), "| transcript:", find_transcript(sid)[1])
        return 0
    try:
        make_visible(profile, sid)
    except OSError as e:
        sys.stderr.write("couldn't link the transcript into %s: %s\r\n" % (profile, e))
    argv = resume_argv(sid, profile)
    os.execvp(argv[0], argv)


def session_record(cove_sess):
    return _load(os.path.join(AGENTS, cove_sess + ".json"), {})


def listing(cove_sess="", pid=-1):
    """pid: the termling's live claude, if any; the account it runs on is the
    config dir holding its session file."""
    out = limits()
    rec = session_record(cove_sess) if cove_sess else {}
    live = claude_session_info(pid) if pid > 0 else {}
    sid = live.get("sessionId") or (rec.get("id", "") if rec.get("agent", "claude") == "claude" else "")
    current = (live.get("profile") or known(sid)[0] or "") if sid else ""
    rows = []
    for n in names():
        r = {"name": n, "logged_in": logged_in(n), "current": n == current}
        if n in out:
            r["out_until"] = out[n]["until"]
            r["label"] = "%s · out until %s" % (n, until_label(out[n]["until"]))
        else:
            r["label"] = n if r["logged_in"] else n + " · not logged in"
        rows.append(r)
    return {"session": cove_sess, "claude_session": sid, "current": current, "profiles": rows}


def cmd_switch(args):
    """Move a termling's Claude conversation to another account: remember the
    choice, and if the agent is running and idle, restart it there in place.
    A sleeping agent just wakes on the new account later."""
    cove_sess, profile = args[0], args[1]
    pid = int(args[2]) if len(args) > 2 and args[2].lstrip("-").isdigit() else -1
    pane = int(args[3]) if len(args) > 3 and args[3].isdigit() else -1
    rec = session_record(cove_sess)
    info = claude_session_info(pid) if pid > 0 else {}
    sid = info.get("sessionId") or rec.get("id")
    if not sid:
        print("%s: no Claude session recorded for this termling" % cove_sess)
        return 1
    set_pref(sid, profile)
    print("%s (%s): resumes on %s from now on" % (cove_sess, sid, profile))
    if pid <= 0 or pane < 0:
        return 0
    import importlib.util
    here = os.path.dirname(os.path.abspath(__file__))
    spec = importlib.util.spec_from_file_location("cove_sleep", os.path.join(here, "cove-sleep.py"))
    sl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sl)
    if os.path.basename(sl.ps("-o", "comm=", "-p", str(pid)).strip()) != "claude":
        print("pid %d isn't claude any more; left as is" % pid)
        return 1
    if info.get("status") != "idle":   # busy, waiting on a prompt, running a shell
        print("Claude is %s; it moves to %s the next time it resumes" % (info.get("status") or "not idle", profile))
        return 1
    if not sl.stop(pid):
        print("pid %d wouldn't stop" % pid)
        return 1
    time.sleep(1.5)   # the shell redraws its prompt
    line = "\x15 %s\r" % resume_cmd("claude", sid, profile)
    p = subprocess.run([sl.KITTEN, "@", "--to", sl.SOCK, "send-text", "--match", "id:%d" % pane, line],
                       capture_output=True, text=True)
    if p.returncode:
        print("send-text failed: %s" % (p.stderr or p.stdout).strip())
        return 1
    return 0


def claude_session_info(pid):
    """sessions/PID.json from whichever account's config dir the agent runs in
    (with "profile": that account)."""
    for n in names():
        r = _load(os.path.join(config_dir(n), "sessions", "%d.json" % pid), None)
        if isinstance(r, dict):
            return dict(r, profile=n)
    return {}


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    cmd, args = argv[0], argv[1:]
    if cmd == "resume" and len(args) >= 2:
        return cmd_resume(args)
    if cmd == "list":
        sess = args[args.index("--session") + 1] if "--session" in args else ""
        pid = int(args[args.index("--pid") + 1]) if "--pid" in args else -1
        data = listing(sess, pid)
        if "--json" in args:
            print(json.dumps(data))
        else:
            for r in data["profiles"]:
                print("%s %s" % ("*" if r["current"] else " ", r["label"]))
        return 0
    if cmd == "switch" and len(args) >= 2:
        return cmd_switch(args)
    if cmd == "mark" and len(args) >= 2:
        record_limit(args[0], args[1])
        return 0
    if cmd == "clear" and args:
        os.makedirs(STATE, exist_ok=True)
        with open(LIMITS, "a") as f:
            f.write(json.dumps({"profile": args[0], "clear": True, "at": time.time()}) + "\n")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
