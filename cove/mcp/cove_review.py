"""Termling inventory, conservative proposals, approval checks and archival.

No agent tool grants approval. The Godot review dialog writes decisions tied to
an immutable review and fingerprint. Closing rechecks the facts before acting.
"""
import concurrent.futures
import fcntl
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import struct
import time
import uuid

from cove_resources import pty_usage, slot_usage

IDLE_SECONDS = 3600
APPROVAL_SECONDS = 1800
SESSION = re.compile(r"cove-\d+\Z")


def load(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    with tmp.open("x") as stream:
        os.chmod(tmp, 0o600)
        json.dump(value, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)


def git_facts(cwd):
    # Self-contained: the same read-only probe is sent to reachable remote hosts.
    import hashlib
    import os
    import subprocess
    result = {"repo": None, "dirty": None, "unpushed": None}
    def git(*args):
        return subprocess.run(["git", "--no-optional-locks", "-c", "status.relativePaths=false", "-C", cwd, *args],
                              capture_output=True, timeout=8,
                              env=dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C"))
    try:
        if not cwd or not os.path.isdir(cwd):
            return dict(result, error="cwd unavailable")
        root = git("rev-parse", "--show-toplevel")
        if root.returncode:
            if b"not a git repository" in root.stderr:
                return dict(result, repo=False, dirty=False, unpushed=0)
            return dict(result, error=root.stderr.decode(errors="replace")[:250])
        result.update(repo=True, root=os.fsdecode(root.stdout).strip())
        status = git("status", "--porcelain=v1", "-z", "--untracked-files=all")
        diff = git("diff", "HEAD", "--binary", "--no-ext-diff", "--no-textconv")
        head = git("rev-parse", "HEAD")
        refs = git("for-each-ref", "--format=%(objectname)", "refs/remotes")
        ahead = git("rev-list", "--count", "--all", "HEAD", "--not", "--remotes")
        if status.returncode or diff.returncode or head.returncode or refs.returncode or ahead.returncode:
            return dict(result, error="git probe incomplete (including unborn HEAD)")
        digest = hashlib.sha256(status.stdout + diff.stdout)
        # A changed untracked file must invalidate an explicit dirty-work approval.
        for record in status.stdout.split(b"\0"):
            if record.startswith(b"?? "):
                path = os.path.join(result["root"], os.fsdecode(record[3:]))
                stat = os.lstat(path)
                digest.update(str((stat.st_mtime_ns, stat.st_size, stat.st_ino)).encode())
        result.update(dirty=bool(status.stdout), head=head.stdout.decode().strip(),
                      changes=status.stdout.decode(errors="replace").replace("\0", "\n"),
                      work_hash=digest.hexdigest(),
                      unpushed=int(ahead.stdout) if refs.stdout.strip() else None,
                      remote_refs=bool(refs.stdout.strip()))
        if not refs.stdout.strip():
            result["error"] = "no remote refs; publication unknown (no fetch performed)"
        return result
    except (OSError, ValueError, subprocess.SubprocessError) as err:
        return dict(result, error=str(err))


def cwd_facts(host, cwd, connected=True):
    if not host:
        return git_facts(cwd)
    if not connected or not re.fullmatch(r"[\w.-]+", host) or host.startswith("-"):
        return {"repo": None, "dirty": None, "unpushed": None, "error": "remote host unavailable"}
    # BatchMode never prompts or wakes an agent. No remote files are written.
    code = inspect.getsource(git_facts) + "\nimport json,sys; print(json.dumps(git_facts(sys.argv[1])))"
    command = "python3 -c " + shlex.quote(code) + " " + shlex.quote(cwd)
    try:
        proc = subprocess.run(["ssh", "-oBatchMode=yes", "-oConnectTimeout=3",
                               "-oStrictHostKeyChecking=yes", host, command],
                              capture_output=True, text=True, timeout=35)
        if proc.returncode:
            return {"repo": None, "dirty": None, "unpushed": None,
                    "error": f"{host}: " + proc.stderr.strip()[-250:]}
        return json.loads(proc.stdout)
    except subprocess.TimeoutExpired:
        return {"repo": None, "dirty": None, "unpushed": None, "error": f"{host}: Git probe timed out"}
    except (OSError, ValueError) as err:
        return {"repo": None, "dirty": None, "unpushed": None, "error": str(err)[:250]}


def ending(screen, event):
    tail = "\n".join(screen.strip().splitlines()[-18:])
    if re.search(r"usage limit|rate.limit|out of (extra )?usage|hit your limit|quota exceeded", tail, re.I):
        return "usage_limit"
    if re.search(r"Traceback \(most recent|panic:|segmentation fault|fatal error|agent.*crash", tail, re.I):
        return "crash"
    if re.search(r"\?\s*$|would you like|shall I|please (confirm|choose|approve)|waiting for (your|user)", tail, re.I | re.M):
        return "question"
    # Stop only means a turn ended. It is not proof the task finished.
    if event == "done" or re.search(r"^\s*(?:[•●✓]\s*)?(?:DONE|COMPLETED|APPROVED):", tail):
        return "finished"
    return "unclear"


def classify(fact):
    git = fact["git"]
    if fact.get("busy"):
        return "keep", "Agent or foreground work is busy."
    if fact.get("pending"):
        return "keep", "Notification says the user is needed."
    if git.get("dirty"):
        return "check", "Working directory has uncommitted changes."
    if git.get("unpushed"):
        return "check", f"Repository has {git['unpushed']} commits absent from known remote refs."
    if fact["ending"] == "question":
        return "check", "Screen ends with a possible unanswered question."
    if fact.get("agent") == "shell":
        return "keep", "Shell may hold a long-running command or a sleeping agent."
    if fact.get("live_children"):
        return "keep", "Has live child termlings."
    if fact.get("attention"):
        return "check", "Attention notification has not been resolved."
    if (fact.get("screen_error") or fact.get("busy") is None or fact.get("attention") is None
            or git.get("repo") is None or git.get("dirty") is None or git.get("unpushed") is None):
        return "check", "Screen, activity, attention or Git safety facts are incomplete."
    if fact["ending"] != "finished":
        return "check", f"Agent ending is {fact['ending']}; completion is unconfirmed."
    if fact.get("idle_seconds") is None or fact["idle_seconds"] < IDLE_SECONDS:
        return "check", "A full hour of inactivity is not established."
    return "close", "Finished; idle at least one hour; clean work and no known unpushed commits."


def fingerprint(fact):
    keys = ("session", "pane_id", "kitty_pid", "window_pid", "host", "cwd", "agent", "busy",
            "attention", "notification", "last_activity", "screen_hash", "git", "live_children", "ending")
    return hashlib.sha256(json.dumps({k: fact.get(k) for k in keys}, sort_keys=True).encode()).hexdigest()


def windows(api):
    data = json.loads(api._kitten("ls"))
    return {w["id"]: w for osw in data for tab in osw.get("tabs", []) for w in tab.get("windows", [])}


def identity_matches(term, window):
    session = term.get("session", "")
    if not SESSION.fullmatch(session) or not window.get("pid"):
        return False
    argv = window.get("cmdline", [])
    commands = [argv] + [p.get("cmdline", []) for p in window.get("foreground_processes", [])]
    actual = set()
    for command in commands:
        names = {os.path.basename(arg) for arg in command[:2]}
        if names & {"abduco", "cove-reattach.sh"}:
            actual.update(arg for arg in command if SESSION.fullmatch(arg))
    if actual:
        return actual == {session}
    # COVE_SESSION may be inherited from the spawning parent. Never use it as
    # identity evidence. Only a startup wrapper with its explicit spawn identity
    # can be matched before the abduco argv has appeared in kitty's process list.
    return ("cove-shell.sh" in {os.path.basename(arg) for arg in argv[:2]}
            and window.get("env", {}).get("COVE_SPAWN_SESSION") == session)


def inventory(api, terms=None):
    state = api.read_state()
    lineage = api.read_lineage()
    live_terms = api._terms(lineage)
    if terms is None:
        terms = live_terms
    else:
        sessions = {t.get("session") for t in terms}
        terms = [t for t in live_terms if t.get("session") in sessions]
        if len(terms) != len(sessions):
            raise ValueError("session disappeared during review")
    now = time.time()
    try:
        live_windows = windows(api)
    except (OSError, ValueError, subprocess.SubprocessError):
        live_windows = {}
    # Probe once per host/cwd. Four workers bound SSH, git and kitty load.
    locations = {(t.get("host") or lineage.get(t.get("session"), {}).get("host", ""), t.get("cwd", ""),
                  t.get("link_up", True)) for t in terms}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        git = dict(zip(locations, pool.map(lambda p: cwd_facts(*p), locations)))
    queued = {q.get("session") for q in state.get("attention_queue", [])}
    alive = {t.get("session") for t in state.get("terminals", [])}
    def gather(t):
        sess = t.get("session", "")
        lin = lineage.get(sess, {})
        host = t.get("host") or lin.get("host", "")
        fact = {k: t.get(k) for k in ("id", "pane_id", "name", "agent", "busy", "attention", "cwd", "project", "title")}
        fact.update(session=sess, host=host or socket.gethostname(), remote=bool(host),
                    kitty_pid=api._kitty_pid(), parent=lin.get("parent"),
                    children=[s for s, r in lineage.items() if r.get("parent") == sess],
                    lineage=lin, git=git[(host, t.get("cwd", ""), t.get("link_up", True))])
        fact["live_children"] = sorted(s for s in fact["children"] if s in alive)
        fact["project"] = fact["project"] or Path(t.get("cwd") or "/").name
        ev = api._events(sess) if SESSION.fullmatch(sess) else []
        status = load(Path(api.STATUS) / (sess + ".json"), {}) if SESSION.fullmatch(sess) else {}
        latest = max([*ev, status], key=lambda e: e.get("ts", 0), default={})
        event = latest.get("state", latest.get("event", t.get("last_event", "")))
        fact["notification"] = {"event": event, "ts": latest.get("ts"), "summary": latest.get("summary", ""), "queued": sess in queued}
        fact["pending"] = event in {"needs_you", "blocked", "Notification"}
        stamps = [v for v in (t.get("last_activity"), latest.get("ts")) if isinstance(v, (float, int)) and v > 0]
        # Header word 15 is native PTY-output time, not a render timestamp.
        # Verify the pane too: stale files from earlier kitty runs can persist.
        try:
            with (Path(api.DIR) / f"term-{int(t['id'])}.rgba").open("rb") as frame:
                header = struct.unpack("<16I", frame.read(64))
            if header[0] == 0x4B4D454E and (header[6] | header[7] << 32) == t["pane_id"] and 0 < header[15] <= now:
                stamps.append(header[15])
        except (OSError, ValueError, KeyError, struct.error):
            pass
        if SESSION.fullmatch(sess):
            try:
                mode, stamp = (Path(api.DIR) / "activity" / sess).read_text().split()
                activity = float(stamp)
                stamps.append(activity)
                if mode == "working":
                    fact["busy"] = True
            except (OSError, ValueError):
                pass
        fact["last_activity"] = max(stamps, default=None)
        fact["activity_source"] = "board output / hook timestamp" if stamps else "unknown"
        fact["idle_seconds"] = max(0, now - max(stamps)) if stamps else None
        window = live_windows.get(t.get("pane_id"), {})
        fact["window_pid"] = window.get("pid")
        fact["closable"] = identity_matches(t, window)
        try:
            if not fact["closable"]:
                raise ValueError("live session identity not verified")
            screen = api._kitten("get-text", "--match", f"id:{t['pane_id']}", "--extent", "screen")
            fact["screen_tail"] = "\n".join(screen.splitlines()[-60:])
            fact["screen_hash"] = hashlib.sha256(screen.encode()).hexdigest()
        except (OSError, ValueError, subprocess.SubprocessError) as err:
            fact.update(screen_tail="", screen_hash="", screen_error=str(err))
        sleeping = re.search(r"💤\s+(claude|codex|opencode)\s+asleep", fact["screen_tail"])
        if fact["agent"] == "shell" and sleeping:
            fact.update(agent=sleeping[1], asleep=True, agent_source="Cove sleeping-agent banner")
        fact["ending"] = ending(fact["screen_tail"], event) if fact["agent"] != "shell" else "shell"
        fact["verdict"], fact["reason"] = classify(fact)
        fact["deterministic_verdict"] = fact["verdict"]
        fact["fingerprint"] = fingerprint(fact)
        return fact
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        facts = list(pool.map(gather, terms))
    return {"created": now, "inventory": facts, "ptys": pty_usage(),
            "slots": slot_usage(api.DIR, api._kitty_pid(), state.get("terminals", []))}


def review(api, args):
    report = inventory(api)
    decisions = args.get("decisions", [])
    by_session = {f["session"]: f for f in report["inventory"]}
    for decision in decisions:
        fact = by_session.get(decision.get("id"))
        if not fact or fact["deterministic_verdict"] != "check":
            raise ValueError("agent decisions may only refine check proposals")
        if decision.get("fingerprint") != fact["fingerprint"]:
            raise ValueError("facts changed; review again before refining")
        verdict, reason = decision.get("verdict"), str(decision.get("reason", "")).strip()
        if verdict not in {"close", "keep", "check"} or not reason or "\n" in reason:
            raise ValueError("each agent decision needs a verdict and one-line evidence reason")
        fact.update(verdict=verdict, reason=reason, reviewed_by=api.my_session())
    report["counts"] = {v: sum(f["verdict"] == v for f in report["inventory"]) for v in ("close", "keep", "check")}
    if not args.get("dry_run", False):
        report["review_id"] = uuid.uuid4().hex
        report["review_path"] = str(Path(api.DIR) / "reviews" / (report["review_id"] + ".json"))
        atomic_json(report["review_path"], report)
        atomic_json(Path(api.DIR) / "review-current.json", report)
        try:
            report["ui"] = api.send(api.CMDS, {"cmd": "review_open"})
        except ValueError as err:
            report["ui"] = {"ok": False, "error": str(err)}
    return report


def approval_error(fact, approval, review_id, now):
    if approval.get("review_id") != review_id or approval.get("fingerprint") != fact["fingerprint"]:
        return "missing approval or facts changed"
    age = now - approval.get("ts", 0)
    if not 0 <= age <= APPROVAL_SECONDS or approval.get("decision") != "close":
        return "approval expired or rejected"
    if not fact.get("closable") or fact.get("busy"):
        return "session identity unavailable or termling is busy"
    if approval.get("scope") != "individual" and (fact["deterministic_verdict"] != "close" or fact["git"].get("dirty") is not False):
        return "requires individual approval (including uncommitted or uncertain work)"
    return None


def archive(root, fact, screen, scrollback, approval):
    date = time.strftime("%Y-%m-%d")
    target = Path(root) / date / (fact["session"] + "-" + uuid.uuid4().hex)
    target.mkdir(parents=True, mode=0o700)
    for name, content in (("screen.txt", screen), ("scrollback.txt", scrollback)):
        with (target / name).open("x") as stream:
            os.chmod(target / name, 0o600)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
    atomic_json(target / "metadata.json", {"termling": fact, "approval": approval, "archived_at": time.time()})
    # Persist directory entries before any process termination.
    for directory in (target, target.parent, target.parent.parent):
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return target


def close(api, ids, archive_root=None, review_id=None):
    if not isinstance(ids, list) or not ids or any(not isinstance(s, str) or not SESSION.fullmatch(s) for s in ids):
        raise ValueError("ids must be nonempty stable cove-<digits> sessions")
    directory = Path(api.DIR)
    results = []
    with (directory / "review-close.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        report = load(directory / "review-current.json", {})
        if review_id is not None and review_id != report.get("review_id"):
            raise ValueError("another review replaced this sheet; reopen review")
        review_id = report.get("review_id", "")
        for sess in dict.fromkeys(ids):
            record = {"session": sess, "closed": False}
            results.append(record)
            try:
                if load(directory / "review-current.json", {}).get("review_id") != review_id:
                    raise ValueError("another review replaced this sheet")
                original = next((f for f in report.get("inventory", []) if f["session"] == sess), None)
                if not original or not re.fullmatch(r"[a-f0-9]{32}", review_id):
                    raise ValueError("no current user review for session")
                approval_path = directory / "reviews" / (review_id + "." + sess + ".approval.json")
                approval = load(approval_path, {})
                term = next((t for t in api._terms() if t.get("session") == sess), None)
                if not term:
                    raise ValueError("session no longer exists")
                fact = inventory(api, [term])["inventory"][0]
                error = approval_error(fact, approval, review_id, time.time())
                if error:
                    raise ValueError(error)
                # An approval cannot be replayed, even after a partial close failure.
                approval_path.unlink()
                match = ["--match", f"id:{fact['pane_id']}"]
                screen = api._kitten("get-text", *match, "--extent", "screen")
                scrollback = api._kitten("get-text", *match, "--extent", "all")
                if hashlib.sha256(screen.encode()).hexdigest() != fact["screen_hash"]:
                    raise ValueError("screen changed during archive; review again")
                target = archive(archive_root or Path.home() / ".cove/archive", fact, screen, scrollback, approval)
                record["archive"] = str(target)
                # Recheck after archival too: output, work, identities and children may change.
                fresh = inventory(api, [term])["inventory"][0]
                if fingerprint(fresh) != fact["fingerprint"] or not fresh["closable"]:
                    raise ValueError("facts changed during archive; review again")
                if load(directory / "review-current.json", {}).get("review_id") != review_id:
                    raise ValueError("another review replaced this sheet during archive")
                # End only this session; never cascade into unapproved children.
                if fact["remote"]:
                    subprocess.run([str(Path(api.HERE).parent / "bin/cove-remote"), "kill", fact["host"], sess],
                                   capture_output=True, text=True, timeout=20, check=True)
                    record["remote_ended"] = True
                ended = api._kill_session(sess)
                if not ended and fact["pane_id"] in windows(api):
                    raise ValueError("abduco session not found; archive kept, window left open")
                record["abduco_ended"] = True
                # Killing abduco usually closes its attach window. Do not close a reused id.
                remaining = windows(api).get(fact["pane_id"])
                if remaining:
                    if remaining.get("pid") != fact["window_pid"] or not identity_matches(term, remaining):
                        raise ValueError("window identity changed after abduco exit")
                    api._kitten("close-window", *match)
                    if fact["pane_id"] in windows(api):
                        raise ValueError("kitty window is still open; archive kept")
                if api._pids_of_session(sess)[0] is not None:
                    raise ValueError("abduco still alive; archive kept")
                record["closed"] = True
                atomic_json(target / "result.json", record)
            except (OSError, ValueError, subprocess.SubprocessError) as err:
                record["error"] = str(err)
    return {"results": results, "ptys": pty_usage()}


if __name__ == "__main__":
    import argparse
    import cove_mcp
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--resources", action="store_true")
    parser.add_argument("--apply", type=Path)
    args = parser.parse_args()
    if args.apply:
        request = load(args.apply, {})
        try:
            result = close(cove_mcp, request.get("ids"), review_id=request.get("review_id", ""))
        except (OSError, ValueError, subprocess.SubprocessError) as err:
            result = {"error": str(err)}
        atomic_json(str(args.apply) + ".result.json", result)
    elif args.resources:
        atomic_json(Path(cove_mcp.DIR) / "resources.json", {
            "ptys": pty_usage(), "slots": slot_usage(cove_mcp.DIR, cove_mcp._kitty_pid(), cove_mcp._terms())})
    else:
        print(json.dumps(review(cove_mcp, {"dry_run": args.dry_run}), indent=2))
