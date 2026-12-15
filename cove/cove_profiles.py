#!/usr/bin/env python3
"""cove_profiles.py -- resume Claude agents on an account that has usage left.

Several Claude accounts sit side by side as `agent-profile` profiles: one config
dir each (~/.local/share/vibux/agent-profiles/claude/NAME; "default" is
~/.claude). A resumed agent (cove-wake, unpark, cove-recover, cove-refresh)
used to come back on the default account, which may be out of its weekly
limit; this picks the account instead.

    cove_profiles.py resume claude SID [--profile NAME] [--dry]   exec the agent on the best account
    cove_profiles.py list [--session COVE_SESS] [--pid PID] [--json]   accounts, which are out and until when
    cove_profiles.py switch COVE_SESS PROFILE [PID PANE] [--auto-copy]  move a termling's Claude to PROFILE
                     (restarts it now if idle, or stuck on a limit; --auto-copy answers Claude's
                     "copy to <account> and continue" prompt)
    cove_profiles.py medic SESS:PID:PANE ...              JSON: which of these agents are stuck on a limit, and where to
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
    """The agent-profile choice; `auto` resolves to the account with the most left."""
    try:
        with open(SELECTION) as f:
            n = f.readline().strip()
    except OSError:
        return "default"
    if n == "auto":
        b = best_by_usage()
        return b or "default"
    return n if NAME_RE.match(n) else "default"


_USAGE = {"at": 0.0, "rows": []}


def usage_rows():
    """agent-profile's view of each account: weekly use from the dashboard plus
    these limit records ([] if agent-profile can't say). Cached a minute here;
    agent-profile caches the dashboard read for 5."""
    if time.time() - _USAGE["at"] < 60:
        return _USAGE["rows"]
    rows = []
    try:
        r = subprocess.run([AGENT_PROFILE, "usage", "--json"], capture_output=True, text=True, timeout=30)
        rows = json.loads(r.stdout) if r.returncode == 0 else []
    except (OSError, ValueError, subprocess.TimeoutExpired):
        rows = []
    _USAGE.update(at=time.time(), rows=rows)
    return rows


def used_pct(name):
    for r in usage_rows():
        if r.get("name") == name:
            return r.get("pct")
    return None


def best_by_usage(exclude=()):
    """The logged-in account, not out, with the least used this week."""
    out = limits()
    ok = [r for r in usage_rows() if r.get("logged_in") and not r.get("out")
          and r["name"] not in out and r["name"] not in exclude and NAME_RE.match(r["name"])]
    if not ok:
        return None
    return min(ok, key=lambda r: (r["pct"] if r.get("pct") is not None else 50,
                                  r.get("resets") or 9e18, r.get("default", False)))["name"]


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


def _load_first(path):
    """The first JSON value in path, ignoring what trails it. Claude rewrites
    sessions/PID.json in place without truncating, so a renamed session's file
    can end in a stray "}" that json.load rejects (and then the switch read
    every such agent as "not idle")."""
    try:
        with open(path) as f:
            return json.JSONDecoder().raw_decode(f.read().lstrip())[0]
    except (OSError, ValueError):
        return None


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
    b = best_by_usage(exclude=(prefer,))
    if b and b in names():
        return b, why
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
    dst = os.path.join(pdir, sid + ".jsonl")
    if os.path.islink(dst) and not os.path.islink(pdir):
        os.unlink(dst)   # an old file symlink: claude --resume doesn't see those
    elif os.path.exists(dst):
        return True
    src = os.path.dirname(real)
    os.makedirs(os.path.dirname(pdir), exist_ok=True)
    if not os.path.lexists(pdir):
        os.symlink(src, pdir)   # the whole project, as the profiles were set up
        return True
    # A hard link, not a symlink: claude --resume skips a transcript that is a
    # symlinked file ("No conversation found"). Same inode, so appends from
    # either account still land in the one file.
    try:
        os.link(real, dst)
    except OSError as e:
        sys.stderr.write("couldn't hard-link the transcript into %s (%s); a symlink may not resume\r\n" % (profile, e))
        os.symlink(real, dst)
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
    choice, and if the agent is running and idle (or stuck on a usage limit on
    an account that is out), restart it there in place.
    A sleeping agent just wakes on the new account later."""
    if "--host" in args:
        return cmd_switch_remote(args)
    cove_sess, profile = args[0], args[1]
    pid = claude_pid(int(args[2]) if len(args) > 2 and args[2].lstrip("-").isdigit() else -1)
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
    # A turn that hits the usage limit leaves the status at "busy" while Claude
    # sits at its prompt, and that is the case the switch is for: an agent on an
    # account that is out can't be doing work, so restart it whatever it says.
    out = info.get("profile") in limits()
    if info.get("status") != "idle" and not out:   # busy, waiting on a prompt, running a shell
        print("Claude is %s; it moves to %s the next time it resumes" % (info.get("status") or "not idle", profile))
        return 1
    if not sl.stop(pid):
        print("pid %d wouldn't stop" % pid)
        return 1
    note_move(cove_sess)
    time.sleep(1.5)   # the shell redraws its prompt
    line = "\x15 %s\r" % resume_cmd("claude", sid, profile)
    p = subprocess.run([sl.KITTEN, "@", "--to", sl.SOCK, "send-text", "--match", "id:%d" % pane, line],
                       capture_output=True, text=True)
    if p.returncode:
        print("send-text failed: %s" % (p.stderr or p.stdout).strip())
        return 1
    if "--auto-copy" in args:
        rc = answer_copy_prompt(sl, pane, profile)
        if rc == 0:
            nudge(sl.KITTEN, sl.SOCK, pane)
        return rc
    return 0


COPY_PROMPT = "belongs to another account"
# Claude's dialogs on resuming another account's conversation, each with the
# option the medic picks: the copy choice, then the "shares its history" confirm.
ACCOUNT_DIALOGS = [("belongs to another account", lambda l: "Copy to" in l and "continue" in l),
                   ("shares its history", lambda l: l.strip().lstrip("❯").strip() == "Continue")]


def account_dialog(tail):
    """(index of the option to pick, index of the ❯ cursor) if one of Claude's
    account dialogs is on screen, else None."""
    for text, pick in ACCOUNT_DIALOGS:
        if any(text in l for l in tail):
            want = next((i for i, l in enumerate(tail) if pick(l)), -1)
            at = max((i for i, l in enumerate(tail) if l.lstrip().startswith("❯")), default=-1)
            return (want, at) if want >= 0 and at >= 0 else (-1, -1)
    return None


def claude_ready(tail):
    """Claude's input box is up and no account dialog is."""
    return account_dialog(tail) is None and screen_dialog(tail) == "" and _input_box(tail)


def _input_box(tail):
    bottom = max((i for i, l in enumerate(tail) if "─" * 20 in l), default=-1)
    top = max((i for i in range(bottom) if "─" in tail[i]), default=-1)
    return bottom > 0 and top >= 0 and bottom - top <= 8 and any(
        l.lstrip().startswith("❯") for l in tail[top + 1:bottom])


def answer_copy_prompt(sl, pane, profile, wait_s=90, resume_mark="resume claude"):
    """Claude (2.1.347+) won't resume a conversation another account started
    until someone picks "Copy to <account> and continue" and then confirms
    "Continue" (it shares the history). The medic moves agents on its own, so
    it answers both: ❯ to the option, Enter, and again for the next dialog. 0
    once Claude's input box is up with no dialog left (after the resume line:
    the old Claude's box above it doesn't count), 1 if it never gets there.
    Every kitten call is bounded, and so is the whole wait."""
    def screen():
        try:
            r = subprocess.run([sl.KITTEN, "@", "--to", sl.SOCK, "get-text", "--match", "id:%d" % pane],
                               capture_output=True, text=True, timeout=10)
        except subprocess.TimeoutExpired:
            return []
        return r.stdout.rstrip().splitlines()[-40:] if r.returncode == 0 else []

    def keys(s):
        try:
            subprocess.run([sl.KITTEN, "@", "--to", sl.SOCK, "send-text", "--match", "id:%d" % pane, s],
                           capture_output=True, timeout=10)
        except subprocess.TimeoutExpired:
            pass

    end, answered = time.time() + wait_s, 0
    while time.time() < end:
        time.sleep(1.0)
        tail = screen()
        d = account_dialog(tail)
        if d is None:
            # Claude repaints the whole screen, so once it is up the resume line is gone.
            cmd = max((i for i, l in enumerate(tail) if resume_mark in l), default=-1)
            if claude_ready(tail[cmd + 1:]):
                print("resumed on %s%s" % (profile, " (answered %d account prompt%s)" % (
                    answered, "" if answered == 1 else "s") if answered else ""))
                return 0
            continue
        want, at = d
        if want < 0:
            continue
        keys("\x1b[B" * (want - at) if want > at else "\x1b[A" * (at - want))
        time.sleep(0.4)
        keys("\r")
        answered += 1
        time.sleep(1.5)
    print("Claude didn't come back to its prompt on %s within %ds; left for the user" % (profile, wait_s))
    return 1


def last_limit(sid):
    """The newest usage-limit record for this conversation (the StopFailure
    hook's), else {}."""
    try:
        with open(LIMITS) as f:
            lines = f.readlines()[-800:]
    except OSError:
        return {}
    best = {}
    for line in lines:
        if sid in line:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("session") == sid and float(r.get("at") or 0) >= float(best.get("at") or 0):
                best = r
    return best


def old_account_limit(sid, cur, text, at):
    """True if `text`, a limit line on this conversation's screen, is one it hit
    on another account before it moved to `cur`: a limit for this conversation
    is on record under another account with the same reset time. A resumed
    Claude redraws its history, and an idle one keeps showing that old line
    long after MOVE_QUIET_S."""
    until = parse_reset(text, at)
    if not until:
        return False
    try:
        with open(LIMITS) as f:
            lines = f.readlines()[-800:]
    except OSError:
        return False
    for line in lines:
        if sid not in line:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("session") != sid or (r.get("profile") or "default") == cur or r.get("clear"):
            continue
        if parse_reset(r.get("text", ""), float(r.get("at") or 0)) == until:
            return True
    return False


# --- medic: agents stuck on a usage limit, local or on a cove-remote host -----------

KITTEN_SOCK = None


def _kitten():
    """(kitten path, socket) the way cove-sleep.py finds them."""
    global KITTEN_SOCK
    if KITTEN_SOCK is None:
        import importlib.util
        here = os.path.dirname(os.path.abspath(__file__))
        spec = importlib.util.spec_from_file_location("cove_sleep", os.path.join(here, "cove-sleep.py"))
        sl = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sl)
        KITTEN_SOCK = (sl.KITTEN, sl.SOCK)
    return KITTEN_SOCK


def screen_lines(pane):
    """The termling's screen (the last 60 lines), or [] if kitty can't say."""
    k, sock = _kitten()
    try:
        r = subprocess.run([k, "@", "--to", sock, "get-text", "--match", "id:%d" % pane],
                           capture_output=True, text=True, timeout=10)
    except (subprocess.TimeoutExpired, OSError):
        return []
    return r.stdout.rstrip().splitlines()[-60:] if r.returncode == 0 else []


LIMIT_DIALOG = re.compile(r"continue automatically at (\d{1,2}(?::\d\d)?\s*[ap]m)", re.I)


def screen_dialog(lines):
    """Claude's own limit dialog ("What do you want to do? 1. Stop and wait for
    limit to reset 2. Wait here, then continue automatically at 9pm ..."), shown
    when the account it runs on is out right now. A limit line for it, else ""."""
    tail = lines[-16:]
    if not any("Stop and wait for limit to reset" in l for l in tail):
        return ""
    m = next((LIMIT_DIALOG.search(l) for l in tail if LIMIT_DIALOG.search(l)), None)
    return "You've hit your limit · resets %s" % m.group(1).replace(" ", "") if m else "You've hit your limit"


# A turn in progress: "esc to interrupt", or the spinner line ("✢ Infusing… (24s ·").
SPINNER = re.compile(r"^\s*[✢✳✶✻✽·*]\s+\S+…\s+\(\d+[sm]")


def busy_screen(lines):
    return any("esc to interrupt" in l or SPINNER.search(l) for l in lines[-12:])


def screen_limit(lines):
    """The usage-limit line if this Claude screen shows a turn that ended on
    one and nothing since: no reply (⏺) or message (❯ text) after it, nothing
    running, and an empty input box. Else ""."""
    # The input box: a bottom border (a run of ─) and, above the ❯ line, a top
    # border that may carry a title ("… (Branch) ─") so holds only a little ─.
    bottom = max((i for i, l in enumerate(lines) if "─" * 20 in l), default=-1)
    top = max((i for i in range(bottom) if "─" in lines[i]), default=-1)
    if bottom < 0 or top < 0 or bottom - top > 8:
        return ""
    prompt = lines[top + 1: bottom]
    if any(l.strip() not in ("", "❯") for l in prompt):
        return ""   # something typed, or not a Claude prompt box
    if busy_screen(lines):
        return ""   # mid-turn
    above = lines[:top]
    hit = max((i for i, l in enumerate(above) if LIMIT_RE.search(l)), default=-1)
    if hit < 0 or len(above) - hit > 14:
        return ""
    for l in above[hit + 1:]:
        t = l.strip()
        if t.startswith("❯") and t != "❯":
            return ""   # a later message
        if t.startswith("⏺") and "How is Claude doing" not in t:
            return ""   # a later reply
    return above[hit].strip().lstrip("⎿").strip()


def remote_link(sess):
    """What `cove-remote attach` says this termling runs on another host
    ({host, pid, connected, ...}), else {}."""
    r = _load(os.path.join(os.environ.get("KITTY_COVE_DIR", "/tmp/cove"), "remote", sess + ".json"), {})
    return r if isinstance(r, dict) and r.get("host") else {}


def profile_email(name):
    try:
        with open(_claude_json(name)) as f:
            return (json.load(f).get("oauthAccount") or {}).get("emailAddress") or ""
    except (OSError, ValueError):
        return ""


def email_profile(email):
    """The local profile logged in as `email` (first that is), else ""."""
    for n in names():
        if logged_in(n) and profile_email(n) == email:
            return n
    return ""


# Runs on the remote host (python3 -), argv: inspect PID | move PID EMAIL.
# The remote keeps one config dir per account: ~/.autopilot/claude/<email>.
REMOTE_PY = r"""
import glob, json, os, platform, signal, subprocess, sys, time
cmd, pid = sys.argv[1], int(sys.argv[2])
H = os.path.expanduser("~")
def first(p):
    try:
        return json.JSONDecoder().raw_decode(open(p).read().lstrip())[0]
    except (OSError, ValueError):
        return {}
def alive(p):
    try:
        os.kill(p, 0)
        return True
    except OSError:
        return False
def proc(p):
    # (env, argv, cwd) of a process: /proc on Linux, ps/lsof on macOS.
    if platform.system() == "Linux":
        env = dict(l.split("=", 1) for l in open("/proc/%d/environ" % p).read().split("\0") if "=" in l)
        return env, open("/proc/%d/cmdline" % p).read().split("\0")[:-1], os.readlink("/proc/%d/cwd" % p)
    args = subprocess.run(["ps", "-o", "args=", "-p", str(p)], capture_output=True, text=True).stdout.strip()
    withenv = subprocess.run(["ps", "-E", "-o", "command=", "-p", str(p)], capture_output=True, text=True).stdout.strip()
    if not args:
        raise OSError("no such process")
    env = dict(t.split("=", 1) for t in withenv[len(args):].split() if "=" in t)
    cwd = next((l[1:] for l in subprocess.run(["lsof", "-a", "-p", str(p), "-d", "cwd", "-Fn"],
               capture_output=True, text=True).stdout.splitlines() if l.startswith("n")), H)
    return env, args.split(), cwd
def account(d):
    # (email, logged in) of a Claude config dir.
    j = os.path.join(H, ".claude.json") if os.path.realpath(d) == os.path.realpath(os.path.join(H, ".claude")) \
        else os.path.join(d, ".claude.json")
    acct = first(j).get("oauthAccount") or {}
    email = acct.get("emailAddress") or (os.path.basename(d.rstrip("/")) if "@" in os.path.basename(d.rstrip("/")) else "")
    return email, bool(acct) or os.path.exists(os.path.join(d, ".credentials.json"))
def dirs(ccd):
    out = [os.path.join(H, ".claude")]
    for pat in (os.path.join(os.path.dirname(ccd.rstrip("/")), "*"), H + "/.autopilot/claude/*",
                H + "/.local/share/vibux/agent-profiles/claude/*"):
        out += [d for d in glob.glob(pat) if os.path.isdir(d)]
    return list(dict.fromkeys(out))
try:
    env, argv, cwd = proc(pid)
except (OSError, ValueError) as e:
    print(json.dumps({"error": "pid %d: %s" % (pid, e)})); sys.exit()
ccd = env.get("CLAUDE_CONFIG_DIR", os.path.join(H, ".claude"))
sid = first(os.path.join(ccd, "sessions", "%d.json" % pid)).get("sessionId", "")
# A deleted cwd (a removed workspace) reads "path (deleted)" on Linux: resume
# from the nearest folder that still exists (--resume finds the transcript anyway).
cwd = cwd[:-10] if cwd.endswith(" (deleted)") else cwd
while not os.path.isdir(cwd) and cwd not in ("", "/"):
    cwd = os.path.dirname(cwd)
out = {"ccd": ccd, "email": account(ccd)[0], "cwd": cwd or H, "argv": argv, "sid": sid}
if cmd == "move":
    want = sys.argv[3]
    to = next((d for d in dirs(ccd) if account(d) == (want, True)), "")
    if not to:
        out["error"] = "no logged-in %s account on this host" % want
    else:
        src = glob.glob(os.path.join(ccd, "projects", "*", sid + ".jsonl")) if sid else []
        if not src:
            out["error"] = "no transcript for %s under %s" % (sid, ccd)
        else:
            proj = os.path.basename(os.path.dirname(src[0]))
            pdir = os.path.join(to, "projects", proj)
            os.makedirs(pdir, exist_ok=True)
            dst = os.path.join(pdir, sid + ".jsonl")
            if os.path.islink(dst) and not os.path.islink(pdir):
                os.unlink(dst)
            if not os.path.exists(dst):
                os.link(os.path.realpath(src[0]), dst)   # a hard link: --resume skips symlinked files
            side = src[0][:-6]
            if os.path.isdir(side) and not os.path.lexists(dst[:-6]):
                os.symlink(os.path.realpath(side), dst[:-6])
            out["to"] = to
            os.kill(pid, signal.SIGTERM)
            for _ in range(150):
                if not alive(pid):
                    break
                time.sleep(0.1)
            else:
                os.kill(pid, signal.SIGKILL)
                time.sleep(0.5)
            out["stopped"] = not alive(pid)
print(json.dumps(out))
"""


def remote_call(host, *args, timeout=40):
    try:
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host,
                            "python3", "-", *[str(a) for a in args]],
                           input=REMOTE_PY, capture_output=True, text=True, timeout=timeout)
        return json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else \
            {"error": (r.stderr or "no answer").strip()[-200:]}
    except (subprocess.TimeoutExpired, OSError, ValueError) as e:
        return {"error": "%s: %s" % (host, e)}


def resume_argv_remote(argv, sid):
    """The remote agent's own command line, resuming `sid`: its flags kept,
    any first prompt (after a bare --) and resume/continue flags dropped."""
    a = argv[1:]
    if "--" in a:
        a = a[:a.index("--")]
    keep, skip = [], False
    for x in a:
        if skip:
            skip = False
            continue
        if x in ("--resume", "-r", "--session-id"):
            skip = True
            continue
        if x in ("--continue", "-c") or x.startswith("--resume="):
            continue
        keep.append(x)
    return [argv[0] or "claude"] + keep + ["--resume", sid]


MOVES = os.path.join(STATE, "medic-moves.json")   # cove session -> when the medic last moved it
MOVE_QUIET_S = 600


def moved_recently(sess, now=None):
    return (now or time.time()) - float(_load(MOVES, {}).get(sess, 0)) < MOVE_QUIET_S


def note_move(sess):
    m = _load(MOVES, {})
    m = {k: v for k, v in m.items() if time.time() - float(v) < 86400}
    m[sess] = time.time()
    os.makedirs(STATE, exist_ok=True)
    with open(MOVES + ".tmp", "w") as f:
        json.dump(m, f)
    os.replace(MOVES + ".tmp", MOVES)


def medic_plan(agents, skipped=None):
    """Which of `agents` ([(cove session, pid, pane)], Claude ones) to move.

    One is stuck when its screen shows its last turn ended on a usage limit and
    nothing since (screen_limit), or, for a local one, when the StopFailure
    hook recorded a limit and its status hasn't changed after. cove-remote
    termlings are judged by their screen (the hook isn't on the remote) and the
    account is read on the host. It moves to pick()'s account; if every account
    is out there is nowhere to go and it stays."""
    out, now = [], time.time()

    def skip(sess, why):
        # Why an agent that shows a limit wasn't planned (skipped: [(sess, why)]),
        # so a check can tell "not stuck" from "stuck but left".
        if skipped is not None and why:
            skipped.append((sess, why))

    for sess, pid, pane in agents:
        lines = screen_lines(pane) if pane >= 0 else []
        # Claude's limit dialog is always fresh. A limit line is too, unless the
        # medic just moved this agent: a resumed Claude redraws its history,
        # whose last line may be the old account's limit.
        lim = screen_dialog(lines) or ("" if moved_recently(sess, now) else screen_limit(lines))
        if not lim and screen_limit(lines):
            skip(sess, "moved in the last %d min; its limit line is from before" % (MOVE_QUIET_S // 60))
        link = remote_link(sess)
        if link:
            if not lim or not link.get("connected", False):
                skip(sess, "" if not lim else "remote link to %s is down" % link["host"])
                continue
            ri = remote_call(link["host"], "inspect", int(link.get("pid", -1)))
            if ri.get("error") or not ri.get("sid"):
                skip(sess, "remote inspect on %s failed: %s" % (link["host"], ri.get("error") or "no session id"))
                continue
            cur = email_profile(ri["email"])
            if not cur:
                skip(sess, 'account has no local profile')
                continue   # an account no local profile knows: nowhere to judge from
            sid, hit, text = ri["sid"], now, lim
        else:
            info = claude_session_info(pid)
            sid = info.get("sessionId")
            if not sid:
                skip(sess, 'no Claude session file')
                continue
            cur = info["profile"]
            rec = last_limit(sid)
            hit, text = float(rec.get("at") or 0), rec.get("text", "")
            if lim and not screen_dialog(lines) and old_account_limit(sid, cur, lim, now):
                skip(sess, "its limit line is from the account it moved off")
                continue
            if lim:
                hit, text = now, lim
            elif not hit or info.get("statusUpdatedAt", 0) / 1000.0 > hit + 2 or now - hit > 6 * 3600 \
                    or float(_load(MOVES, {}).get(sess, 0)) > hit:
                skip(sess, "")   # not stuck
                continue   # no limit since it last moved
        if cur not in limits():
            # Note it for the account it runs on (the hook may have filed it
            # under another, or not be on that host), with the time it hit so
            # the reset parses right. A limit that has reset since is no reason
            # to move.
            until = parse_reset(text, hit) or hit + UNPARSED_S
            if until <= now:
                skip(sess, 'limit already reset')
                continue
            os.makedirs(STATE, exist_ok=True)
            with open(LIMITS, "a") as f:
                f.write(json.dumps({"profile": cur, "text": text, "session": sid,
                                    "source": "medic", "at": hit}) + "\n")
        to, why = pick(cur)
        if to == cur or to in limits():   # every account is out: a restart gains nothing
            skip(sess, 'every account is out')
            continue
        item = {"session": sess, "pid": pid, "pane": pane, "sid": sid, "from": cur, "to": to, "why": why}
        if link:
            item.update(host=link["host"], rpid=int(link.get("pid", -1)), to_email=profile_email(to))
            if not item["to_email"]:
                skip(sess, 'no email for target account')
                continue
        out.append(item)
    return out


NUDGE = ("Your last turn stopped on a usage limit; the Cove moved you to another account with usage. "
         "Carry on where you left off.")


def nudge(kitten, sock, pane):
    """The turn that hit the limit never ran: ask the resumed agent to carry on."""
    try:
        # Text, then Enter on its own: an Enter inside the same paste doesn't submit.
        subprocess.run([kitten, "@", "--to", sock, "send-text", "--match", "id:%d" % pane, NUDGE],
                       capture_output=True, timeout=10)
        time.sleep(0.5)
        subprocess.run([kitten, "@", "--to", sock, "send-text", "--match", "id:%d" % pane, "\r"],
                       capture_output=True, timeout=10)
        print("asked it to carry on")
    except subprocess.TimeoutExpired:
        pass


def needs_you(sess, pane, summary):
    """Queue a termling for the user's attention, as the cove MCP's status
    (needs_you) does: status/<session>.json plus a line in notify.jsonl."""
    d = os.environ.get("KITTY_COVE_DIR", "/tmp/cove")
    now = int(time.time())
    try:
        os.makedirs(os.path.join(d, "status"), exist_ok=True)
        tmp = os.path.join(d, "status", sess + ".json.tmp")
        with open(tmp, "w") as f:
            json.dump({"ts": now, "state": "needs_you", "summary": summary, "by": "medic"}, f)
        os.replace(tmp, os.path.join(d, "status", sess + ".json"))
        with open(os.path.join(d, "notify.jsonl"), "a") as f:
            f.write(json.dumps({"ts": now, "pane": pane, "session": sess, "event": "needs_you",
                                "summary": summary, "cwd": "", "project": ""}) + "\n")
    except OSError:
        pass


def cmd_switch_remote(args):
    """switch SESS PROFILE PID PANE --host H --rpid N [--auto-copy]: stop the
    agent on H, make its conversation visible to PROFILE's account there, and
    type its own command line back, resuming on that account."""
    cove_sess, profile, pane = args[0], args[1], int(args[3])
    host = args[args.index("--host") + 1]
    rpid = int(args[args.index("--rpid") + 1])
    email = profile_email(profile)
    if not email:
        print("%s: no email for profile %s" % (cove_sess, profile))
        return 1
    before = remote_call(host, "inspect", rpid)
    if before.get("error") or os.path.basename(before.get("argv", [""])[0]) != "claude":
        print("%s: pid %d on %s isn't claude any more (%s); left as is" % (cove_sess, rpid, host, before.get("error", "")))
        return 1
    if before["email"] == email:
        print("%s: already on %s" % (cove_sess, email))
        return 0
    r = remote_call(host, "move", rpid, email)
    if r.get("error") or not r.get("stopped"):
        print("%s on %s: %s" % (cove_sess, host, r.get("error") or "pid %d wouldn't stop" % rpid))
        return 1
    note_move(cove_sess)
    print("%s (%s on %s): stopped on %s, resuming on %s" % (cove_sess, r["sid"], host, before["email"], email))
    time.sleep(1.5)   # the login shell draws its prompt
    import shlex
    line = "cd %s && env -u ANTHROPIC_API_KEY CLAUDE_CONFIG_DIR=%s %s" % (
        shlex.quote(r["cwd"]), shlex.quote(r["to"]), " ".join(shlex.quote(x) for x in resume_argv_remote(r["argv"], r["sid"])))
    k, sock = _kitten()
    p = subprocess.run([k, "@", "--to", sock, "send-text", "--match", "id:%d" % pane, "\x15 " + line + "\r"],
                       capture_output=True, text=True, timeout=10)
    if p.returncode:
        print("send-text failed: %s" % (p.stderr or p.stdout).strip())
        return 1
    if "--auto-copy" in args:
        import types
        rc = answer_copy_prompt(types.SimpleNamespace(KITTEN=k, SOCK=sock), pane, email,
                                resume_mark="-u ANTHROPIC")
        if rc == 0:
            nudge(k, sock, pane)
        return rc
    return 0


def claude_pid(pid):
    """The termling's Claude process. Cove's scan can hand over the shell that
    started it (`zsh -lc claude "..."` names claude on its command line), so
    look down the tree for the real one; the pid as given if none is found."""
    if pid <= 0:
        return pid
    todo, seen = [pid], set()
    while todo and len(seen) < 64:
        p = todo.pop(0)
        if p in seen:
            continue
        seen.add(p)
        try:
            comm = subprocess.run(["/bin/ps", "-o", "comm=", "-p", str(p)],
                                  capture_output=True, text=True, timeout=5).stdout.strip()
            if os.path.basename(comm) == "claude":
                return p
            kids = subprocess.run(["/usr/bin/pgrep", "-P", str(p)],
                                  capture_output=True, text=True, timeout=5).stdout.split()
        except (OSError, subprocess.SubprocessError):
            break
        todo += [int(k) for k in kids if k.isdigit()]
    return pid


def claude_session_info(pid):
    """sessions/PID.json from whichever account's config dir the agent runs in
    (with "profile": that account)."""
    for n in names():
        r = _load_first(os.path.join(config_dir(n), "sessions", "%d.json" % pid))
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
        pid = claude_pid(int(args[args.index("--pid") + 1]) if "--pid" in args else -1)
        data = listing(sess, pid)
        if "--json" in args:
            print(json.dumps(data))
        else:
            for r in data["profiles"]:
                print("%s %s" % ("*" if r["current"] else " ", r["label"]))
        return 0
    if cmd == "switch" and len(args) >= 2:
        if "--auto-copy" not in args:
            return cmd_switch(args)
        # The medic's switch: nobody is watching, so if it gives up, put the
        # termling in the user's "needs you" queue with why.
        import contextlib, io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cmd_switch(args)
        sys.stdout.write(buf.getvalue())
        if rc:
            last = (buf.getvalue().strip().splitlines() or ["the account switch failed"])[-1]
            needs_you(args[0], int(args[3]) if len(args) > 3 and args[3].isdigit() else -1,
                      "out of usage; couldn't move it to %s: %s" % (args[1], last))
        return rc
    if cmd == "medic":
        # medic SESSION:PID:PANE ... -> JSON list of agents to move (no side
        # effects but noting a misfiled limit). Cove.gd sends a shoggoth to each,
        # which runs `switch ... --auto-copy` when it gets there.
        agents = []
        for a in args:
            try:
                s_, p_, q_ = a.rsplit(":", 2)
                agents.append((s_, int(p_), int(q_)))
            except ValueError:
                continue
        print(json.dumps(medic_plan(agents)))
        return 0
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
