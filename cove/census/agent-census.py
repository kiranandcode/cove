#!/usr/bin/env python3
"""agent-census -- report this host's Claude Code / Codex / opencode sessions to the
dashboard, and wake the ones it asks for.

Every 5 minutes (launchd on the Mac, a systemd --user timer on Linux) it reads the
agents' own records for sessions active in the last 8 days

    claude    ~/.claude/projects/*/SESSION.jsonl (+ SESSION/subagents/*.jsonl)
    codex     ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl
    opencode  ~/.local/share/opencode/opencode.db

and POSTs, per session: its project (the git repo its cwd is in, worktrees folded
into the main checkout), hourly usage in token units, its state (working / idle /
limited / closed, with when a usage limit resets) and whether it is `live`: an
agent process for it is running in a terminal this script can type into (a Cove
termling on the Mac, a cove-remote session on any host). The answer may carry
wake orders: type a message + Enter into a session (one that stopped on a usage
limit that has since reset). Their results go back right away, or with the next
census if that fails.

    agent-census.py               one run
    agent-census.py --print       print the census JSON; post nothing, wake nothing
    agent-census.py --summary     projects and states, for a human; post nothing
    agent-census.py --dry-run     build it, post nothing, wake nothing (with
                                  --wakes JSON|@FILE: show how those orders would go)
    agent-census.py --no-wake     post, but only say how the returned wakes would go
    agent-census.py --full        send every session (else: changed + open ones;
                                  a full resend happens once a day anyway)
    agent-census.py --loop SECS   run forever, every SECS seconds

Contract: see cove/census/README.md. Files are read incrementally (an offset and
mtime per file, in ~/.local/state/agent-census/cache.json), so a run after the
first only reads what was appended. Failures are quiet: one log line per change of
trouble. Stdlib only; macOS and Linux.

Environment: AGENTS_DASHBOARD_URL (default https://dashboard.kirancodes.me),
DASHBOARD_TOKEN (else from ~/.config/skills-sync/env), AGENT_CENSUS_HOST,
AGENT_CENSUS_STATE (state dir), COVE_KITTEN, COVE_KITTY_SOCKET, COVE_REMOTE.
"""
import base64
import fcntl
import hashlib
import glob
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:  # python < 3.9
    ZoneInfo = None

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
STATE_DIR = os.path.expanduser(os.environ.get("AGENT_CENSUS_STATE", "~/.local/state/agent-census"))
CACHE = os.path.join(STATE_DIR, "cache.json")
PENDING = os.path.join(STATE_DIR, "wake-results.json")
SENT = os.path.join(STATE_DIR, "sent.json")   # per-session hashes of the last census the dashboard took
FULL_EVERY = 86400   # resend everything this often
BASE_URL = os.environ.get("AGENTS_DASHBOARD_URL", "https://dashboard.kirancodes.me").rstrip("/")
ENV_FILE = os.path.join(HOME, ".config", "skills-sync", "env")
CLAUDE_PROJECTS = os.path.join(HOME, ".claude", "projects")
CLAUDE_SESSIONS = os.path.join(HOME, ".claude", "sessions")
CODEX_SESSIONS = os.path.join(HOME, ".codex", "sessions")
OPENCODE_DB = os.path.join(HOME, ".local", "share", "opencode", "opencode.db")
COVE_STATE = "/tmp/cove/state.json"
REMOTE_DIR = os.path.join(HOME, ".cache", "cove-remote")
SOCK = os.environ.get("COVE_KITTY_SOCKET", "unix:/tmp/cove-kitty")

WINDOW = 8 * 86400          # sessions (and usage) this recent are reported
WORKING_S = 120             # live and written this recently = working
GIT_TTL = 7 * 86400         # how long a cwd's project lookup is trusted
AGENTS = ("claude", "codex", "opencode")
IS_MAC = sys.platform == "darwin"


def log(msg):
    print("%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg), flush=True)


# --- time ---------------------------------------------------------------------

def parse_ts(s):
    """RFC3339 (with Z or offset, any fraction) -> epoch seconds, else None."""
    if not s or not isinstance(s, str):
        return None
    try:
        s = s.replace("Z", "+00:00")
        if "." in s:   # fromisoformat before 3.11 wants exactly 3 or 6 fraction digits
            head, _, rest = s.partition(".")
            m = re.match(r"(\d+)(.*)", rest)
            if m:
                s = head + "." + (m.group(1) + "000000")[:6] + m.group(2)
        d = datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.timestamp()
    except ValueError:
        return None


def rfc3339(t):
    if t is None:
        return None
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def hour_key(t):
    return datetime.fromtimestamp(t - t % 3600, timezone.utc).strftime("%Y-%m-%dT%H:00:00Z")


MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}


def _tz(name):
    if ZoneInfo is None or not name:
        return None
    try:
        return ZoneInfo(name.strip())
    except Exception:
        return None


def next_occurrence(after, hour, minute, tz, month=None, day=None):
    """The first moment >= `after` (epoch) that is hour:minute in tz, on month/day
    if given (trying this year and the next), else on any day."""
    base = datetime.fromtimestamp(after, tz)
    if month:
        for year in (base.year - 1, base.year, base.year + 1):
            try:
                d = datetime(year, month, day, hour, minute, tzinfo=tz)
            except ValueError:
                continue
            if d.timestamp() >= after - 60:
                return d.timestamp()
        return None
    d = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    while d.timestamp() < after - 60:
        d += timedelta(days=1)
    return d.timestamp()


def _clock(h, m, ampm):
    h, m = int(h), int(m or 0)
    if ampm:
        ampm = ampm.lower()
        if h == 12:
            h = 0
        if ampm == "pm":
            h += 12
    return h, m


# "You've hit your weekly limit · resets Nov 9 at 5pm (America/New_York)"
# "You've hit your session limit · resets 10pm (America/Los_Angeles)"
# "You've hit your monthly spend limit · raise it at ... · your weekly limit resets 1pm (America/New_York)"
CLAUDE_LIMIT_RE = re.compile(
    r"(weekly|session|five.hour|opus|sonnet)[^·•()]*limit\b[^()]*?resets\s+"
    r"(?:([A-Z][a-z]{2})[a-z]*\s+(\d{1,2})(?:,?\s+\d{4})?\s+at\s+)?"
    r"(\d{1,2})(?::(\d{2}))?\s*([ap]m)?\s*\(([^)]+)\)", re.I)


def parse_claude_limit(text, at):
    """(kind, resets_at epoch|None) from a Claude limit message written at `at`."""
    m = CLAUDE_LIMIT_RE.search(text or "")
    if not m:
        kind = "session" if re.search(r"session limit|5.hour", text or "", re.I) else (
            "weekly" if re.search(r"weekly", text or "", re.I) else None)
        return kind, None
    which, mon, day, h, mi, ampm, tzname = m.groups()
    kind = "session" if which.lower() in ("session", "five hour", "five-hour") else "weekly"
    tz = _tz(tzname)
    if tz is None:
        return kind, None
    hour, minute = _clock(h, mi, ampm)
    month = MONTHS.get(mon[:3].lower()) if mon else None
    return kind, next_occurrence(at, hour, minute, tz, month, int(day) if day else None)


# Codex: "You've hit your usage limit. ... try again at Nov 4th, 2026 1:35 AM." (or "at 7:39 PM.")
CODEX_LIMIT_RE = re.compile(
    r"try again (?:at|on)\s+(?:([A-Z][a-z]{2})[a-z]*\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(?:(\d{4})\s+)?)?"
    r"(\d{1,2}):(\d{2})\s*([AP]M)?", re.I)


def parse_codex_limit(text, at, tzname=None):
    m = CODEX_LIMIT_RE.search(text or "")
    if not m:
        return None
    mon, day, year, h, mi, ampm = m.groups()
    tz = _tz(tzname)   # None: this machine's local time (naive datetimes), DST included
    hour, minute = _clock(h, mi, ampm)
    if not mon:   # "try again at 7:39 PM."
        return next_occurrence(at, hour, minute, tz)
    month = MONTHS.get(mon[:3].lower())
    if not month:
        return None
    if year:
        try:
            return datetime(int(year), month, int(day), hour, minute, tzinfo=tz).timestamp()
        except ValueError:
            return None
    return next_occurrence(at, hour, minute, tz, month, int(day))


# --- usage units ------------------------------------------------------------------

def model_factor(model):
    m = (model or "").lower()
    if "opus" in m or "fable" in m:
        return 1.0
    if "sonnet" in m:
        return 0.6
    if "haiku" in m:
        return 0.2
    return 1.0   # gpt-5*/codex and anything unknown


def add_usage(agg, t, model, inp, out, cr, cc):
    """Add one assistant message's tokens to agg's hourly buckets."""
    if not (inp or out or cr or cc):
        return
    units = (inp + 1.25 * cc + 0.1 * cr + 5 * out) * model_factor(model)
    b = agg["usage"].setdefault(hour_key(t), [0.0, 0, 0, 0, 0])
    b[0] += units
    b[1] += inp
    b[2] += out
    b[3] += cr
    b[4] += cc


def new_agg():
    return {"sid": None, "cwd": None, "title": None, "started": None, "last": None,
            "prompt": None, "model": None, "limit": None, "usage": {}, "headless": None}


def touch(agg, t):
    if t is None:
        return
    if agg["started"] is None or t < agg["started"]:
        agg["started"] = t
    if agg["last"] is None or t > agg["last"]:
        agg["last"] = t


def clean_title(s):
    s = " ".join((s or "").split())
    return s[:120] if s else None


# --- incremental file reading ---------------------------------------------------------

def read_new(path, ent):
    """The complete lines appended to path since ent['off'] (resetting ent if the
    file shrank), advancing ent['off']. Returns (lines, reset)."""
    try:
        st = os.stat(path)
    except OSError:
        return [], False
    reset = False
    if st.st_size < ent.get("off", 0) or st.st_ino != ent.get("ino", st.st_ino):
        reset = True
    if reset:
        for k in list(ent):
            del ent[k]
    ent["ino"], ent["mtime"] = st.st_ino, st.st_mtime
    off = ent.get("off", 0)
    if st.st_size == off:
        return [], reset
    return _stream_lines(path, ent, off, st.st_size), reset


def _stream_lines(path, ent, off, size):
    """The complete lines in path between off and size, one at a time, so a
    250 MB transcript is never held whole; ent['off'] advances past each."""
    with open(path, "rb") as f:
        f.seek(off)
        while off < size:
            line = f.readline(size - off)
            if not line.endswith(b"\n"):
                return   # a line still being written: next run
            off += len(line)
            ent["off"] = off
            yield line[:-1]


# --- Claude ---------------------------------------------------------------------------

NOT_PROMPT = ("<local-command", "<task-notification", "<system-reminder", "Caveat:", "<bash-stdout",
              "<bash-stderr", "[Request interrupted")


def claude_user_text(msg):
    """The text a person typed, from a Claude user record's message, else None."""
    c = msg.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        texts = []
        for x in c:
            if not isinstance(x, dict):
                continue
            if x.get("type") == "tool_result":
                return None
            if x.get("type") == "text":
                texts.append(x.get("text") or "")
        return "\n".join(texts) if texts else None
    return None


def claude_file(path, ent, main):
    """Fold the new lines of one Claude transcript into ent['agg']."""
    lines, reset = read_new(path, ent)
    if "agg" not in ent:
        ent["agg"] = new_agg()
    agg = ent["agg"]
    for line in lines:
        if b'"type":"assistant"' not in line and b'"type":"user"' not in line:
            continue
        if b'"type":"user"' in line and b'"tool_use_id"' in line and b'"type":"assistant"' not in line:
            # A tool result: activity, but no prompt and no usage. Skip the parse.
            m = re.search(rb'"timestamp":"([^"]+)"', line)
            if m and main:
                touch(agg, parse_ts(m.group(1).decode()))
                agg["limit"] = None
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        typ = d.get("type")
        if typ not in ("assistant", "user"):
            continue
        if main and agg.get("headless") is None and d.get("entrypoint"):
            # claude -p and the Agent SDK: "sdk-cli", "sdk-py", "sdk-ts"
            agg["headless"] = str(d["entrypoint"]).startswith("sdk")
        t = parse_ts(d.get("timestamp"))
        msg = d.get("message") or {}
        if typ == "assistant":
            mid = msg.get("id")
            if d.get("error") == "rate_limit" or (d.get("isApiErrorMessage") and d.get("apiErrorStatus") == 429):
                if main:
                    text = "".join(x.get("text", "") for x in msg.get("content") or [] if isinstance(x, dict))
                    kind, resets = parse_claude_limit(text, t or time.time())
                    q = d.get("quotaLimits") or {}
                    if isinstance(q.get("resetsAt"), (int, float)) and q["resetsAt"] > 0:
                        resets = float(q["resetsAt"])
                    rlt = str(q.get("rateLimitType") or "")
                    if rlt.startswith("five_hour"):
                        kind = "session"
                    elif rlt.startswith("seven_day"):
                        kind = "weekly"
                    agg["limit"] = {"kind": kind, "resets": resets, "at": t}
                    touch(agg, t)
                continue
            if mid and mid == ent.get("last_mid"):
                if main:
                    touch(agg, t)
                continue   # the same message again, one line per content block
            ent["last_mid"] = mid
            model = msg.get("model")
            if model and model != "<synthetic>":
                agg["model"] = model
            u = msg.get("usage") or {}
            if t is not None and model != "<synthetic>":
                add_usage(agg, t, model, int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0),
                          int(u.get("cache_read_input_tokens") or 0), int(u.get("cache_creation_input_tokens") or 0))
            if main:
                touch(agg, t)
                agg["limit"] = None
        else:
            if not main or d.get("isSidechain"):
                continue
            if agg["cwd"] is None and d.get("cwd"):
                agg["cwd"] = d["cwd"]
            if d.get("isMeta") or d.get("isCompactSummary") or d.get("isVisibleInTranscriptOnly"):
                touch(agg, t)
                continue
            text = claude_user_text(msg)
            touch(agg, t)
            if text is None:
                continue
            s = text.lstrip()
            if s.startswith(NOT_PROMPT):
                continue
            agg["limit"] = None
            if t and (agg["prompt"] is None or t > agg["prompt"]):
                agg["prompt"] = t
            if agg["title"] is None and not s.startswith("<"):
                agg["title"] = clean_title(s)
            elif agg["title"] is None:
                m = re.search(r"<command-name>([^<]*)</command-name>.*?(?:<command-args>([^<]*)</command-args>)?", s, re.S)
                if m:
                    agg["title"] = clean_title("%s %s" % (m.group(1), m.group(2) or ""))
        if main and agg["cwd"] is None and d.get("cwd"):
            agg["cwd"] = d["cwd"]
    return agg


def scan_claude(cache, cutoff):
    files = cache.setdefault("claude", {})
    seen = set()
    sessions = {}
    try:
        projects = os.listdir(CLAUDE_PROJECTS)
    except OSError:
        projects = []
    for p in projects:
        pdir = os.path.join(CLAUDE_PROJECTS, p)
        try:
            names = os.listdir(pdir)
        except OSError:
            continue
        for n in names:
            path = os.path.join(pdir, n)
            if n.endswith(".jsonl"):
                sid, main = n[:-6], True
            elif os.path.isdir(os.path.join(path, "subagents")):
                sid, main = n, False
            else:
                continue
            paths = [path] if main else glob.glob(os.path.join(path, "subagents", "*.jsonl"))
            for fp in paths:
                try:
                    mt = os.path.getmtime(fp)
                except OSError:
                    continue
                if mt < cutoff:
                    continue
                seen.add(fp)
                ent = files.setdefault(fp, {})
                if ent.get("mtime") != mt or "agg" not in ent:
                    claude_file(fp, ent, main)
                ent["sid"] = sid
                s = sessions.setdefault(sid, {"files": [], "mtime": 0})
                s["files"].append((main, ent["agg"]))
                s["mtime"] = max(s["mtime"], mt)
    for fp in list(files):
        if fp not in seen:
            del files[fp]
    out = []
    for sid, s in sessions.items():
        agg = merge([a for m, a in s["files"] if m] or [new_agg()], [a for m, a in s["files"] if not m])
        agg["sid"], agg["mtime"] = sid, s["mtime"]
        if agg["cwd"] is None and not any(m for m, _ in s["files"]):
            continue   # only subagents changed; the main transcript is older than the window
        out.append(agg)
    return out


def merge(mains, extras):
    """One session record: the main transcript's fields, everyone's usage."""
    agg = dict(mains[0])
    usage = {}
    for a in mains + extras:
        for h, b in a["usage"].items():
            u = usage.setdefault(h, [0.0, 0, 0, 0, 0])
            for i in range(5):
                u[i] += b[i]
    agg["usage"] = usage
    return agg


# --- Codex ----------------------------------------------------------------------------

CODEX_SKIP = ("<environment_context", "# AGENTS.md", "<user_instructions", "<turn_aborted", "<permissions",
              "<user_shell_command", "<skill", "<subagent", "<goal")


def codex_usage(u):
    """(input, output, cache_read, cache_creation) from an OpenAI usage object,
    whose input_tokens include the cached ones."""
    inp = int(u.get("input_tokens") or 0)
    cr = int(u.get("cached_input_tokens") or 0)
    cc = int(u.get("cache_write_input_tokens") or 0)
    return max(inp - cr - cc, 0), int(u.get("output_tokens") or 0), cr, cc


def codex_file(path, ent):
    lines, reset = read_new(path, ent)
    if "agg" not in ent:
        ent["agg"] = new_agg()
    agg = ent["agg"]
    for line in lines:
        if not line.startswith(b"{"):
            continue
        # Skip the bulky record kinds that carry nothing we need without parsing them.
        head = line[:160]
        if (b'"type":"response_item"' in head and b'"type":"message"' not in line[:260]) or b'"type":"world_state"' in head:
            m = re.search(rb'"timestamp":"([^"]+)"', head)
            if m and ent.get("root"):
                touch(agg, parse_ts(m.group(1).decode()))
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        typ, p = d.get("type"), d.get("payload") or {}
        t = parse_ts(d.get("timestamp"))
        if typ == "session_meta":
            ent["sid"] = p.get("session_id") or p.get("id")
            ent["root"] = not p.get("parent_thread_id") and (p.get("session_id") in (None, p.get("id")))
            if ent["root"]:
                agg["cwd"] = p.get("cwd")
                agg["headless"] = p.get("originator") == "codex_exec" or p.get("source") == "exec"
                touch(agg, parse_ts(p.get("timestamp")) or t)
            continue
        root = ent.get("root", True)
        if typ == "turn_context":
            if p.get("model"):
                agg["model"] = p["model"]
            continue
        if typ == "token_usage_record":
            ent["tur"] = True
            if t is not None:
                add_usage(agg, t, agg["model"] or "codex", *codex_usage(p.get("usage") or {}))
            if root:
                touch(agg, t)
                agg["limit"] = None
            continue
        if typ == "event_msg":
            et = p.get("type")
            if et == "token_count":
                info = p.get("info") or {}
                rl = p.get("rate_limits")
                if isinstance(rl, dict):
                    ent["rl"] = rl
                if not ent.get("tur") and info.get("last_token_usage") and t is not None:
                    tot = (info.get("total_token_usage") or {}).get("total_tokens")
                    if tot != ent.get("last_tot"):   # older codex repeats an unchanged count
                        ent["last_tot"] = tot
                        add_usage(agg, t, agg["model"] or "codex", *codex_usage(info["last_token_usage"]))
                if root:
                    touch(agg, t)
                continue
            err = p.get("error") if isinstance(p.get("error"), dict) else (p if et == "error" else None)
            if root and err:
                info = err.get("codex_error_info")
                info = info if isinstance(info, str) else json.dumps(info or "")
                if "usage_limit" in info or "usage limit" in (err.get("message") or "").lower():
                    agg["limit"] = codex_limit(err.get("message") or "", t or time.time(), ent.get("rl"))
                    touch(agg, t)
                    continue
            if root and et == "user_message":
                agg["limit"] = None
            continue
        if typ == "response_item" and p.get("type") == "message" and root:
            touch(agg, t)
            if p.get("role") == "user":
                text = "\n".join(x.get("text") or "" for x in p.get("content") or [] if isinstance(x, dict))
                s = text.lstrip()
                if not s or s.startswith(CODEX_SKIP):
                    continue
                agg["limit"] = None
                if t and (agg["prompt"] is None or t > agg["prompt"]):
                    agg["prompt"] = t
                if agg["title"] is None:
                    agg["title"] = clean_title(s)
            elif p.get("role") == "assistant":
                agg["limit"] = None
    return agg


def codex_limit(message, at, rl):
    """{kind, resets, at} for a Codex usage-limit stop, from the last rate_limits
    snapshot (the exhausted window) or else the message's "try again at"."""
    kind, resets = None, None
    if isinstance(rl, dict):
        wins = [w for w in (rl.get("primary"), rl.get("secondary")) if isinstance(w, dict)]
        full = [w for w in wins if (w.get("used_percent") or 0) >= 99.5] or wins
        reached = str(rl.get("rate_limit_reached_type") or "")
        for w in sorted(full, key=lambda w: -(w.get("window_minutes") or 0)):
            if w.get("resets_at"):
                resets = float(w["resets_at"])
                kind = "weekly" if (w.get("window_minutes") or 0) >= 1440 else "session"
                break
        if "week" in reached or "secondary" in reached:
            kind = "weekly"
    parsed = parse_codex_limit(message, at)
    if parsed and (resets is None or resets < at):
        resets = parsed
        kind = kind or ("weekly" if parsed - at > 86400 else "session")
    # Out of workspace credits: no window, no reset time (kind and resets stay null).
    return {"kind": kind, "resets": resets, "at": at}


def scan_codex(cache, cutoff):
    files = cache.setdefault("codex", {})
    seen = set()
    sessions = {}
    for path in glob.glob(os.path.join(CODEX_SESSIONS, "*", "*", "*", "rollout-*.jsonl")):
        try:
            mt = os.path.getmtime(path)
        except OSError:
            continue
        if mt < cutoff:
            continue
        seen.add(path)
        ent = files.setdefault(path, {})
        if ent.get("mtime") != mt or "agg" not in ent:
            codex_file(path, ent)
        sid = ent.get("sid")
        if not sid:
            continue
        s = sessions.setdefault(sid, {"files": [], "mtime": 0})
        s["files"].append((ent.get("root", True), ent["agg"]))
        s["mtime"] = max(s["mtime"], mt)
    for fp in list(files):
        if fp not in seen:
            del files[fp]
    out = []
    for sid, s in sessions.items():
        mains = [a for r, a in s["files"] if r]
        extras = [a for r, a in s["files"] if not r]
        if not mains:
            # Only a child thread (a guardian review, a subagent) was active; its
            # parent's rollout is older. Report usage under the parent anyway.
            mains = [dict(extras[0], limit=None, title=None, prompt=None)]
            extras = extras[1:]
        agg = merge(mains, extras)
        agg["sid"], agg["mtime"] = sid, s["mtime"]
        out.append(agg)
    return out


# --- opencode ---------------------------------------------------------------------------

def scan_opencode(cache, cutoff):
    try:
        st = os.stat(OPENCODE_DB)
    except OSError:
        return []
    wal = 0
    try:
        wal = os.path.getmtime(OPENCODE_DB + "-wal")
    except OSError:
        pass
    sig = [st.st_size, st.st_mtime, wal, int(cutoff // 3600)]
    oc = cache.get("opencode") or {}
    if oc.get("sig") == sig:
        return oc.get("sessions", [])
    out = []
    try:
        con = sqlite3.connect("file:%s?mode=ro" % OPENCODE_DB, uri=True, timeout=5)
        rows = con.execute("SELECT id, parent_id, directory, title, time_created, time_updated FROM session"
                           " WHERE time_updated >= ?", (cutoff * 1000,)).fetchall()
        info = {r[0]: r for r in rows}
        parent = {r[0]: r[1] for r in rows}

        def root(sid):
            seen = set()
            while parent.get(sid) and sid not in seen:
                seen.add(sid)
                p = parent[sid]
                if p not in parent:
                    r = con.execute("SELECT id, parent_id, directory, title, time_created, time_updated FROM session"
                                    " WHERE id = ?", (p,)).fetchone()
                    if not r:
                        break
                    info[r[0]], parent[r[0]] = r, r[1]
                sid = p
            return sid

        aggs = {}
        for sid in list(info):
            rid = root(sid)
            r = info.get(rid)
            if rid not in aggs and r:
                a = aggs[rid] = new_agg()
                a.update(sid=rid, cwd=r[2], title=clean_title(r[3]), mtime=r[5] / 1000)
                touch(a, r[4] / 1000)
            a = aggs.get(rid)
            if a is None:
                continue
            last_role = None
            for created, data in con.execute("SELECT time_created, data FROM message WHERE session_id = ?"
                                             " AND time_created >= ? ORDER BY time_created", (sid, cutoff * 1000)):
                try:
                    m = json.loads(data)
                except ValueError:
                    continue
                t = created / 1000
                if sid == rid:
                    touch(a, t)
                if m.get("role") == "user":
                    if sid == rid:
                        a["prompt"] = max(a["prompt"] or 0, t)
                        a["limit"] = None
                    continue
                if m.get("role") != "assistant":
                    continue
                if m.get("modelID"):
                    a["model"] = m["modelID"]
                tok = m.get("tokens") or {}
                cache_t = tok.get("cache") or {}
                add_usage(a, t, m.get("modelID"), int(tok.get("input") or 0),
                          int(tok.get("output") or 0) + int(tok.get("reasoning") or 0),
                          int(cache_t.get("read") or 0), int(cache_t.get("write") or 0))
                if sid == rid:
                    err = m.get("error") or {}
                    ed = err.get("data") or {}
                    msg = str(ed.get("message") or "")
                    if ed.get("statusCode") == 429 or re.search(r"rate limit|usage limit|quota", msg, re.I):
                        a["limit"] = {"kind": None, "resets": None, "at": t}
                    elif not err:
                        a["limit"] = None
                last_role = m.get("role")
        con.close()
        for a in aggs.values():
            a["mtime"] = max(a.get("mtime") or 0, a["last"] or 0)
            out.append(a)
    except sqlite3.Error as e:
        log("opencode.db: %s" % e)
        return oc.get("sessions", [])
    cache["opencode"] = {"sig": sig, "sessions": out}
    return out


# --- projects ---------------------------------------------------------------------------

def norm_remote(url):
    u = (url or "").strip()
    if not u:
        return None
    u = re.sub(r"^[a-z+]+://", "", u)
    u = re.sub(r"^[^@/]+@", "", u)            # user@ (and user:pass@)
    m = re.match(r"^([^/:]+)(?::\d+)?[:/](.+)$", u)
    if not m:
        return None
    host, path = m.group(1).lower(), m.group(2)
    path = re.sub(r"\.git/?$", "", path.strip("/"))
    if host == "ssh.github.com":
        host = "github.com"
    return "%s/%s" % (host, path) if path else None


def git(cwd, *args):
    try:
        r = subprocess.run(["git", "-C", cwd] + list(args), capture_output=True, text=True, timeout=5,
                           env=dict(os.environ, GIT_OPTIONAL_LOCKS="0"))
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def project_of(cwd, host, cache):
    """(project_key, name) for a cwd, with the lookup cached per cwd."""
    projects = cache.setdefault("projects", {})
    now = time.time()
    hit = projects.get(cwd)
    if hit and (now - hit[2] < GIT_TTL or hit[0].startswith(("github", "gitlab", "path:"))):
        # A repo found once stays its project, even after a worktree is deleted.
        if not (hit[0].startswith("dir:") and now - hit[2] >= GIT_TTL):
            return hit[0], hit[1]
    key, name = "dir:%s:%s" % (host, cwd), os.path.basename(cwd.rstrip("/")) or cwd
    if cwd and os.path.isdir(cwd):
        common = git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if common:
            common = os.path.normpath(common)
            root = os.path.dirname(common) if os.path.basename(common) == ".git" else common
            if os.path.basename(common) != ".git":
                # A bare repo (repo.git, or .bare beside the worktrees): its parent.
                root = os.path.dirname(common) if os.path.basename(common) in (".bare", "bare") else common
            remote = norm_remote(git(cwd, "config", "--get", "remote.origin.url"))
            if remote:
                key, name = remote, remote.rsplit("/", 1)[-1]
            else:
                key, name = "path:%s:%s" % (host, root), os.path.basename(root.rstrip("/"))
                if name.endswith(".git"):
                    name = name[:-4]
    elif hit:
        return hit[0], hit[1]
    projects[cwd] = [key, name, now]
    return key, name


# --- processes and terminals ------------------------------------------------------------

def proc_table():
    """pid -> (ppid, argv list) for every process."""
    try:
        out = subprocess.run(["ps", "-Ao", "pid=,ppid=,args="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    procs = {}
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 2:
            continue
        try:
            procs[int(parts[0])] = (int(parts[1]), (parts[2] if len(parts) > 2 else "").split())
        except ValueError:
            continue
    return procs


def agent_kind(argv):
    """'claude' / 'codex' / 'opencode' if argv is that agent's TUI, else None."""
    if not argv:
        return None
    a0 = os.path.basename(argv[0])
    if a0 in ("node", "bun") and len(argv) > 1:
        a0 = os.path.basename(argv[1])
        argv = argv[1:]
    if a0 == "codex" and any(x in ("app-server", "exec", "mcp", "mcp-server", "proto") for x in argv[1:3]):
        return None   # codex's background daemons, not a TUI
    if a0 in AGENTS:
        if a0 == "claude" and any(x in ("-p", "--print") for x in argv[1:]):
            return None
        return a0
    return None


def cwd_of(pid):
    if not IS_MAC:
        try:
            return os.readlink("/proc/%d/cwd" % pid)
        except OSError:
            return ""
    try:
        out = subprocess.run(["/usr/sbin/lsof", "-a", "-d", "cwd", "-p", str(pid), "-Fn"],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return next((l[1:] for l in out.splitlines() if l.startswith("n")), "")


def started_at(pid):
    if not IS_MAC:
        try:
            with open("/proc/%d/stat" % pid) as f:
                ticks = int(f.read().rsplit(")", 1)[1].split()[19])
            with open("/proc/stat") as f:
                btime = next(int(l.split()[1]) for l in f if l.startswith("btime"))
            return btime + ticks / os.sysconf("SC_CLK_TCK")
        except (OSError, ValueError, StopIteration, IndexError):
            return 0.0
    try:
        s = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                           timeout=5).stdout.strip()
        return datetime.strptime(s, "%a %b %d %H:%M:%S %Y").timestamp() if s else 0.0
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0.0


def remote_sessions():
    """cove-remote sessions on this host: child pid -> session name."""
    out = {}
    for p in glob.glob(os.path.join(REMOTE_DIR, "*", "info.json")):
        try:
            with open(p) as f:
                info = json.load(f)
            out[int(info["pid"])] = str(info["session"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return out


def cove_panes():
    """Cove (abduco) session name -> kitty window id, from the Cove's state.json."""
    try:
        with open(COVE_STATE) as f:
            st = json.load(f)
    except (OSError, ValueError):
        return {}
    return {t["session"]: int(t["pane_id"]) for t in st.get("terminals", [])
            if t.get("session") and t.get("pane_id") is not None}


def terminal_of(pid, procs, remotes, panes):
    """How to type into the terminal pid runs in: {"via": "remote", "session"} for a
    cove-remote session on this host, {"via": "kitty", "pane", "cove"} for a Cove
    termling, else None. Also returns the pid of the session's top process."""
    seen = set()
    q = pid
    while q and q not in seen and q in procs:
        seen.add(q)
        if q in remotes:
            return {"via": "remote", "session": remotes[q]}, q
        argv = procs[q][1]
        if argv and os.path.basename(argv[0]) == "abduco":
            m = re.search(r"\s-A\s+(\S+)", " ".join(argv))
            if m and m.group(1) in panes:
                return {"via": "kitty", "pane": panes[m.group(1)], "cove": m.group(1)}, q
        q = procs[q][0]
    return None, None


def claude_pid_sessions():
    """Live Claude pid -> sessionId, status, statusUpdatedAt from ~/.claude/sessions."""
    out = {}
    for p in glob.glob(os.path.join(CLAUDE_SESSIONS, "*.json")):
        try:
            pid = int(os.path.basename(p)[:-5])
            with open(p) as f:
                info = json.load(f)
        except (OSError, ValueError):
            continue
        if info.get("sessionId"):
            out[pid] = info
    return out


def find_live(sessions_by_tool, procs):
    """(tool, sid) -> {"pid", "term", "asleep"} for agent processes running now."""
    remotes = remote_sessions()
    panes = cove_panes()
    claude_info = claude_pid_sessions()
    live = {}

    def put(tool, sid, pid, asleep=False):
        term, _ = terminal_of(pid, procs, remotes, panes)
        cur = live.get((tool, sid))
        if cur and cur.get("term") and not term:
            return
        live[(tool, sid)] = {"pid": pid, "term": term, "asleep": asleep}

    by_cwd = {}   # codex/opencode processes needing the cwd match
    for pid, (ppid, argv) in procs.items():
        # cove-wake.py AGENT SID: an agent the Cove put to sleep, resumed by typing.
        i = next((k for k, x in enumerate(argv) if x.endswith("cove-wake.py")), -1)
        if i >= 0 and len(argv) > i + 2 and argv[i + 1] in AGENTS:
            put(argv[i + 1], argv[i + 2], pid, asleep=True)
            continue
        kind = agent_kind(argv)
        if not kind:
            continue
        if kind == "claude":
            info = claude_info.get(pid)
            if info and info.get("kind", "interactive") == "interactive":
                put("claude", info["sessionId"], pid)
            continue
        # An explicit session id in argv: codex resume SID, opencode --session SID.
        sid = None
        for k, x in enumerate(argv):
            if kind == "codex" and x == "resume" and k + 1 < len(argv) and not argv[k + 1].startswith("-"):
                sid = argv[k + 1]
            if kind == "opencode" and x in ("--session", "-s") and k + 1 < len(argv):
                sid = argv[k + 1]
        if sid and (kind, sid) in sessions_by_tool:
            put(kind, sid, pid)
            continue
        by_cwd.setdefault(kind, []).append(pid)
    # The rest the way cove-sleep.py does it: the one session of that kind in the
    # process's cwd written since it started; two agents in one cwd are ambiguous.
    for kind, pids in by_cwd.items():
        cwds = {pid: cwd_of(pid) for pid in pids}
        for pid in pids:
            cwd = cwds[pid]
            if not cwd or list(cwds.values()).count(cwd) > 1:
                continue
            since = started_at(pid)
            cands = [a for (tool, sid), a in sessions_by_tool.items()
                     if tool == kind and a.get("cwd") == cwd and (a.get("mtime") or 0) >= since - 5]
            if len(cands) == 1:
                put(kind, cands[0]["sid"], pid)
    return live


# --- the census -----------------------------------------------------------------------

def host_name(cache):
    h = os.environ.get("AGENT_CENSUS_HOST")
    if h:
        return h
    c = cache.get("host")
    if c and time.time() - c[1] < 86400:
        return c[0]
    name = None
    for ts in ("tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale"):
        try:
            r = subprocess.run([ts, "status", "--self", "--json"], capture_output=True, text=True, timeout=5)
            dns = (json.loads(r.stdout).get("Self") or {}).get("DNSName") or ""
            if dns:
                name = dns.split(".")[0]
                break
        except (OSError, ValueError, subprocess.TimeoutExpired, AttributeError):
            continue
    if not name and IS_MAC:
        try:
            name = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True,
                                  timeout=5).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    name = (name or socket.gethostname().split(".")[0]).lower()
    cache["host"] = [name, time.time()]
    try:   # the budget hook reads it rather than asking tailscale on every tool call
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(os.path.join(STATE_DIR, "host"), "w") as f:
            f.write(name + "\n")
    except OSError:
        pass
    return name


def jwt_email(tok):
    try:
        p = tok.split(".")[1]
        p += "=" * (-len(p) % 4)
        return json.loads(base64.urlsafe_b64decode(p)).get("email")
    except (IndexError, ValueError, AttributeError):
        return None


def accounts():
    out = {}
    try:
        with open(os.path.join(HOME, ".claude.json")) as f:
            e = (json.load(f).get("oauthAccount") or {}).get("emailAddress")
        if e:
            out["claude"] = e
    except (OSError, ValueError, AttributeError):
        pass
    try:
        with open(os.path.join(HOME, ".codex", "auth.json")) as f:
            e = jwt_email(((json.load(f).get("tokens") or {}).get("id_token")) or "")
        if e:
            out["codex"] = e
    except (OSError, ValueError, AttributeError):
        pass
    return out


def build(cache, now=None):
    """The census body (minus wake_results), and the live map for waking."""
    now = now or time.time()
    cutoff = now - WINDOW
    host = host_name(cache)
    found = {}
    for tool, scan in (("claude", scan_claude), ("codex", scan_codex), ("opencode", scan_opencode)):
        try:
            for a in scan(cache, cutoff):
                found[(tool, a["sid"])] = a
        except Exception as e:   # one broken store mustn't sink the rest
            log("%s scan failed: %r" % (tool, e))
    procs = proc_table()
    live = find_live(found, procs)
    hour_cut = hour_key(cutoff)
    sessions = []
    for (tool, sid), a in found.items():
        lv = live.get((tool, sid))
        if (a.get("last") or 0) < cutoff and not lv:
            continue
        lim = a.get("limit")
        if lim:
            state = "limited"
        elif not lv:
            state = "closed"
        elif not lv["asleep"] and now - (a.get("mtime") or 0) < WORKING_S:
            state = "working"
        else:
            state = "idle"
        cwd = a.get("cwd") or ""
        key, name = project_of(cwd, host, cache) if cwd else ("dir:%s:?" % host, "?")
        usage = [{"hour": h, "units": round(b[0], 1), "input": b[1], "output": b[2], "cache_read": b[3],
                  "cache_creation": b[4]} for h, b in sorted(a["usage"].items()) if h >= hour_cut]
        sessions.append({
            "tool": tool, "session_id": sid, "cwd": cwd, "project_key": key, "project_name": name,
            "title": a.get("title"), "started_at": rfc3339(a.get("started")), "last_active_at": rfc3339(a.get("last")),
            "last_user_prompt_at": rfc3339(a.get("prompt")), "state": state,
            "limit_kind": lim.get("kind") if lim else None,
            "limit_resets_at": rfc3339(lim.get("resets")) if lim else None,
            "live": bool(lv and lv.get("term")), "model": a.get("model"), "usage": usage,
        })
    sessions = collapse_headless(sessions, [(tool, sid) for (tool, sid), a in found.items() if a.get("headless")])
    sessions.sort(key=lambda s: s["last_active_at"] or "", reverse=True)
    return {"host": host, "accounts": accounts(), "sessions": sessions}, live, procs


def collapse_headless(sessions, headless):
    """claude -p / SDK (and codex exec) sessions, which nobody can type into, folded
    into one synthetic closed session per (project, tool): their usage counts, their
    hundreds of one-shot ids don't."""
    hl = set(headless)
    out, groups = [], {}
    for s in sessions:
        if (s["tool"], s["session_id"]) not in hl or s["live"]:
            out.append(s)
            continue
        g = groups.get((s["project_key"], s["tool"]))
        if g is None:
            g = groups[(s["project_key"], s["tool"])] = dict(
                s, session_id="sdk:" + hashlib.sha1(s["project_key"].encode()).hexdigest()[:12],
                state="closed", live=False, limit_kind=None, limit_resets_at=None, last_user_prompt_at=None,
                usage={}, n=0, models={})
            g["cwd"] = s["cwd"]
        g["n"] += 1
        for f, pick in (("started_at", min), ("last_active_at", max)):
            vals = [v for v in (g[f], s[f]) if v]
            g[f] = pick(vals) if vals else None
        if s["model"]:
            g["models"][s["model"]] = g["models"].get(s["model"], 0) + 1
        for u in s["usage"]:
            b = g["usage"].setdefault(u["hour"], {"hour": u["hour"], "units": 0.0, "input": 0, "output": 0,
                                                   "cache_read": 0, "cache_creation": 0})
            for k in ("units", "input", "output", "cache_read", "cache_creation"):
                b[k] += u[k]
    for g in groups.values():
        g["title"] = "headless runs (%d session%s)" % (g["n"], "" if g["n"] == 1 else "s")
        g["model"] = max(g["models"], key=g["models"].get) if g["models"] else None
        g["usage"] = [dict(b, units=round(b["units"], 1)) for _, b in sorted(g["usage"].items())]
        del g["n"], g["models"]
        out.append(g)
    return out


# --- cache ----------------------------------------------------------------------------

def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(json.dumps(obj, separators=(",", ":")))
    os.replace(tmp, path)


def load_cache():
    c = load_json(CACHE, {})
    if c.get("version") != 2:   # 2: aggregates carry "headless"
        c = {"version": 2}
    return c


# --- the dashboard ------------------------------------------------------------------------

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


class Trouble(Exception):
    pass


def post(body):
    tok = token()
    if not tok:
        raise Trouble("no DASHBOARD_TOKEN in %s" % ENV_FILE)
    data = json.dumps(body, separators=(",", ":")).encode()
    req = urllib.request.Request(BASE_URL + "/api/agents/census", data=data, method="POST",
                                 headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json",
                                          "Accept": "application/json", "User-Agent": "agent-census"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read().decode() or "{}"
    except urllib.error.HTTPError as e:
        raise Trouble("dashboard: HTTP %d" % e.code)   # 404 until the endpoint is deployed
    except (urllib.error.URLError, OSError) as e:
        raise Trouble("dashboard unreachable: %s" % getattr(e, "reason", e))
    try:
        ans = json.loads(raw)
    except ValueError:
        raise Trouble("dashboard: not JSON")
    return ans if isinstance(ans, dict) else {}


def trouble(cache, what):
    """Log a problem once, not every run it lasts."""
    if what != cache.get("trouble"):
        cache["trouble"] = what
        log(what if what else "dashboard ok again")


# --- waking ------------------------------------------------------------------------

def kitten_path():
    for p in (os.environ.get("COVE_KITTEN"),
              os.path.join(HERE, "..", "..", "kitty", "launcher", "kitty.app", "Contents", "MacOS", "kitten"),
              os.path.join(HOME, "Documents", "code", "kitty", "kitty", "launcher", "kitty.app", "Contents", "MacOS",
                           "kitten"),
              shutil.which("kitten")):
        if p and os.access(p, os.X_OK):
            return p
    return None


def remote_path():
    for p in (os.environ.get("COVE_REMOTE"), os.path.join(HERE, "..", "bin", "cove-remote"),
              shutil.which("cove-remote"), os.path.join(HOME, ".local", "bin", "cove-remote"),
              os.path.join(HOME, "Documents", "code", "kitty", "cove", "bin", "cove-remote")):
        if p and os.access(p, os.X_OK):
            return p
    return None


def run(cmd, timeout=20):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    return p.returncode == 0, (p.stderr or p.stdout).strip()


def kitty_check(kitten, term):
    """The kitty window is still the Cove termling we think (its foreground is that
    abduco session's client)."""
    try:
        p = subprocess.run([kitten, "@", "--to", SOCK, "ls", "--match", "id:%d" % term["pane"]],
                           capture_output=True, text=True, timeout=10)
        for ow in json.loads(p.stdout):
            for tab in ow.get("tabs", []):
                for w in tab.get("windows", []):
                    if w.get("id") == term["pane"]:
                        fg = " ".join(" ".join(x.get("cmdline") or []) for x in w.get("foreground_processes") or [])
                        return term["cove"] in fg or (w.get("env") or {}).get("COVE_SESSION") == term["cove"]
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    return False


def type_into(term, text, enter=True):
    """Type text (then Enter) into a terminal. (ok, detail)."""
    if term["via"] == "remote":
        rp = remote_path()
        if not rp:
            return False, "no cove-remote binary"
        cmd = [rp, "local-send"] + ([] if enter else ["--no-enter"]) + [term["session"], text]
        ok, err = run(cmd, timeout=30)
        return ok, ("sent to cove-remote session %s" % term["session"]) if ok else ("cove-remote: " + err)
    kitten = kitten_path()
    if not kitten:
        return False, "no kitten binary"
    if not kitty_check(kitten, term):
        return False, "kitty window %d is no longer %s" % (term["pane"], term["cove"])
    m = ["--match", "id:%d" % term["pane"]]
    if text:
        # auto: bracketed paste when the program asked for it (Claude Code), so the
        # text arrives as one paste; Enter separately once the TUI has taken it.
        ok, err = run([kitten, "@", "--to", SOCK, "send-text"] + m + ["--bracketed-paste=auto", "--", text])
        if not ok:
            return False, "send-text: " + err
    if enter:
        if text:
            time.sleep(0.6)
        ok, err = run([kitten, "@", "--to", SOCK, "send-text"] + m + ["--", "\r"])
        if not ok:
            return False, "send-text: " + err
    return True, "sent to kitty window %d" % term["pane"]


def describe(term):
    if term["via"] == "remote":
        return "cove-remote session %s" % term["session"]
    return "kitty window %d (%s)" % (term["pane"], term["cove"])


def wait_awake(tool, sid, term, timeout=90):
    """After nudging a cove-wake.py placeholder: wait until the agent it resumes is up
    in that terminal (for Claude, until its session file names sid). True if so."""
    end = time.time() + timeout
    while time.time() < end:
        time.sleep(1.5)
        procs = proc_table()
        remotes, panes = remote_sessions(), cove_panes()
        info = claude_pid_sessions() if tool == "claude" else {}
        for pid, (_, argv) in procs.items():
            if agent_kind(argv) != tool:
                continue
            t, _ = terminal_of(pid, procs, remotes, panes)
            if not t or describe(t) != describe(term):
                continue
            if tool == "claude" and (info.get(pid) or {}).get("sessionId") != sid:
                continue
            time.sleep(4 if tool == "claude" else 6)   # let the TUI draw its prompt
            return True
    return False


def wake(order, live, dry):
    """Carry out one wake order: {"id","tool","session_id","message"}. Returns the
    result record (None when dry)."""
    tool, sid = order.get("tool"), order.get("session_id")
    msg = str(order.get("message") or "Your usage limit has reset. Carry on where you left off.")
    lv = live.get((tool, sid))
    res = {"id": order.get("id"), "ok": False, "detail": ""}
    if not lv or not lv.get("term"):
        res["detail"] = "no live terminal for %s %s on this host" % (tool, sid)
        if dry:
            log("dry run: wake %s: %s" % (order.get("id"), res["detail"]))
            return None
        return res
    term = lv["term"]
    if dry:
        log("dry run: wake %s: would %stype %r + Enter into %s (%s %s, pid %d)"
            % (order.get("id"), "wake the sleeping agent, then " if lv["asleep"] else "", msg[:60],
               describe(term), tool, sid, lv["pid"]))
        return None
    if lv["asleep"]:
        # cove-wake.py resumes on any key; an escape byte is pushed back to nobody,
        # so the resumed agent starts with an empty prompt. Then type the message.
        ok, detail = type_into(term, "\x1b", enter=False)
        if not ok:
            res["detail"] = "waking: " + detail
            return res
        if not wait_awake(tool, sid, term):
            res["detail"] = "woke %s but %s didn't come up within 90 s" % (describe(term), tool)
            return res
    ok, detail = type_into(term, msg)
    res["ok"], res["detail"] = ok, (detail + (" (after resuming it)" if lv["asleep"] and ok else ""))
    return res


# --- one run -------------------------------------------------------------------------

def session_hash(s):
    return hashlib.sha1(json.dumps(s, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def select_changed(sessions, old, full):
    """(new hash map, sessions to send): those changed since the last census the
    dashboard took, plus every live / working / idle one (the dashboard closes
    sessions it saw open that a census leaves out); all of them when full."""
    hashes, out = {}, []
    for s in sessions:
        k = "%s/%s" % (s["tool"], s["session_id"])
        h = hashes[k] = session_hash(s)
        if full or old.get(k) != h or s["live"] or s["state"] in ("working", "idle"):
            out.append(s)
    return hashes, out


def summary(body):
    """A human digest: projects with session states, then totals."""
    by = {}
    for s in body["sessions"]:
        p = by.setdefault(s["project_key"], {"name": s["project_name"], "states": {}, "units": 0.0, "tools": set()})
        p["states"][s["state"]] = p["states"].get(s["state"], 0) + 1
        p["units"] += sum(u["units"] for u in s["usage"])
        p["tools"].add(s["tool"])
    lines = ["host %s  accounts %s" % (body["host"], body.get("accounts"))]
    for k, p in sorted(by.items(), key=lambda kv: -kv[1]["units"]):
        st = " ".join("%s:%d" % kv for kv in sorted(p["states"].items()))
        lines.append("%-28s %10.2fM  %-24s %-15s %s" % (p["name"][:28], p["units"] / 1e6, st,
                                                        ",".join(sorted(p["tools"])), k))
    tot = {}
    for s in body["sessions"]:
        tot[s["state"]] = tot.get(s["state"], 0) + 1
    lines.append("%d sessions in %d projects: %s; live %d" % (
        len(body["sessions"]), len(by), " ".join("%s %d" % kv for kv in sorted(tot.items())),
        sum(1 for s in body["sessions"] if s["live"])))
    for s in body["sessions"]:
        if s["state"] == "limited":
            lines.append("  limited %-8s %s %-14s %-7s resets %s  live=%s  %s" % (
                s["tool"], s["session_id"][:8], s["project_name"][:14], s["limit_kind"], s["limit_resets_at"],
                s["live"], (s["title"] or "")[:50]))
    return "\n".join(lines)


def once(args):
    os.makedirs(STATE_DIR, exist_ok=True)
    lock = open(os.path.join(STATE_DIR, "lock"), "w")
    fcntl.flock(lock, fcntl.LOCK_EX)   # a manual run waits for the timer's
    cache = load_cache()
    t0 = time.time()
    body, live, _ = build(cache)
    took = time.time() - t0
    save_json(CACHE, cache)
    if args.print:
        json.dump(body, sys.stdout, indent=1)
        print()
        return
    if args.summary:
        print(summary(body))
        print("(built in %.1f s)" % took)
        return
    pending = load_json(PENDING, [])
    if args.dry_run:
        sent = load_json(SENT, {})
        full = args.full or time.time() - sent.get("full_at", 0) >= FULL_EVERY
        _, delta = select_changed(body["sessions"], sent.get("hashes", {}), full)
        log("dry run: %d sessions, %d would be sent%s (%d bytes) (%.1f s); not posted; %d wake results pending"
            % (len(body["sessions"]), len(delta), " (full)" if full else "",
               len(json.dumps(dict(body, sessions=delta), separators=(",", ":"))), took, len(pending)))
        orders = []
        if args.wakes:
            src = args.wakes
            if src.startswith("@"):
                src = open(src[1:]).read()
            orders = json.loads(src)
            orders = orders.get("wakes", []) if isinstance(orders, dict) else orders
        for o in orders:
            wake(o, live, True)
        return
    sent = load_json(SENT, {})
    full = args.full or time.time() - sent.get("full_at", 0) >= FULL_EVERY
    hashes, delta = select_changed(body["sessions"], sent.get("hashes", {}), full)
    body["sessions"] = delta
    # Every live/working/idle session is in it, so the dashboard may close the open
    # ones it doesn't list (even when the list is empty). Not on wake-results posts.
    body["live_complete"] = True
    body["wake_results"] = pending
    try:
        ans = post(body)
    except Trouble as e:
        trouble(cache, str(e))
        save_json(CACHE, cache)
        return
    trouble(cache, None)
    # Only a census the dashboard took moves the baseline.
    save_json(SENT, {"hashes": hashes, "full_at": time.time() if full else sent.get("full_at", 0)})
    if pending:
        save_json(PENDING, [])
    results = []
    for o in ans.get("wakes") or []:
        if not isinstance(o, dict) or o.get("tool") not in AGENTS or not o.get("session_id"):
            continue
        r = wake(o, live, args.no_wake)
        if r is not None:
            log("wake %s %s %s: %s %s" % (o.get("id"), o["tool"], o["session_id"], "ok" if r["ok"] else "FAILED",
                                          r["detail"]))
            results.append(r)
    if results:
        try:
            post({"host": body["host"], "accounts": body["accounts"], "sessions": [], "wake_results": results})
        except Trouble as e:
            log("wake results kept for the next census (%s)" % e)
            save_json(PENDING, load_json(PENDING, []) + results)
    save_json(CACHE, cache)


def main():
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--print", action="store_true", help="print the census JSON; post nothing, wake nothing")
    ap.add_argument("--summary", action="store_true", help="print projects and states; post nothing")
    ap.add_argument("--dry-run", action="store_true", help="post nothing, wake nothing")
    ap.add_argument("--wakes", help="with --dry-run: wake orders (JSON, or @FILE) to plan")
    ap.add_argument("--no-wake", action="store_true", help="post, but only describe the wakes returned")
    ap.add_argument("--full", action="store_true", help="send every session, not just the changed and open ones")
    ap.add_argument("--loop", type=float, metavar="SECONDS", help="run every SECONDS")
    args = ap.parse_args()
    if not args.loop:
        once(args)
        return
    # One loop per machine: the Cove starts one on every launch.
    os.makedirs(STATE_DIR, exist_ok=True)
    loop_lock = open(os.path.join(STATE_DIR, "loop.lock"), "w")
    try:
        fcntl.flock(loop_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return
    while True:
        try:
            once(args)
        except Exception as e:   # never die over one bad run
            log("run failed: %r" % e)
        time.sleep(max(args.loop, 10))


if __name__ == "__main__":
    main()
