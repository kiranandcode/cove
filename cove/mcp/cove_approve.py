"""Approval for agents acting on termlings they did not spawn.

An agent drives its own descendants freely (send / kill / place). For any other
termling it calls request_action with the targets, the exact action and a
reason. Targets that are already allowed (its own children, or a live grant
from an earlier approval) need nothing more; the rest go to the user as ONE
approval card in the Cove. The user approves or denies the batch, can untick
single termlings, and for typing/moving can grant the agent N minutes on those
termlings. Default is deny: nothing runs until the user decides, and a request
nobody answers expires.

Files, under $KITTY_COVE_DIR/approvals/:
  <id>.request.json   written here (the asking agent's MCP server)
  <id>.decision.json  written ONLY by the Cove's approval card (Godot), on a
                      click by the user. No MCP tool writes or edits one: an
                      agent cannot approve its own request.
  <id>.lock           claimed by whichever process executes the decision
  <id>.result.json    what ran, per termling
Every step is appended to ~/.local/state/cove/approvals.jsonl: who asked, for
what and why, the decision and who made it, and each action that ran (including
ones allowed by a grant).

Threat model: this guards the agent's tool boundary. A same-user process can
still write files or run `kitten @` directly; that is outside what the Cove's
MCP tools can stop, and is what the existing permission prompts are for.
"""
import json
import os
import re
import time
import uuid

KINDS = ("send", "kill", "place")
EXPIRE_S = 1800          # an unanswered request is dropped after 30 minutes
MAX_TARGETS = 64
MAX_OPEN = 3             # pending requests per asking agent
GRANT_MINUTES = (0, 10, 30, 60)
LOG = os.path.expanduser("~/.local/state/cove/approvals.jsonl")


def adir(api):
    return os.path.join(api.DIR, "approvals")


RID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}\Z")


def _path(api, rid, kind):
    if not RID.match(str(rid)):
        raise ValueError("bad approval request id %r" % rid)
    return os.path.join(adir(api), "%s.%s.json" % (rid, kind)) if kind != "lock" else \
        os.path.join(adir(api), rid + ".lock")


def _load(path):
    try:
        with open(path) as f:
            v = json.load(f)
        return v if isinstance(v, dict) else None
    except (OSError, ValueError):
        return None


def _write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + "." + uuid.uuid4().hex[:6] + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1)
    os.replace(tmp, path)


def log(event, **kw):
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a") as f:
        f.write(json.dumps(dict({"ts": round(time.time(), 3), "event": event}, **kw)) + "\n")


def _who(t):
    t = t or {}
    return {k: t.get(k) for k in ("session", "id", "name", "agent", "cwd", "host") if t.get(k) not in (None, "")}


def describe(action):
    """The exact action, in words, as the card shows it."""
    k = action.get("kind")
    if k == "send":
        bits = []
        if action.get("keys"):
            bits.append("press " + " ".join(action["keys"]))
        if action.get("text") or not action.get("keys"):
            bits.append("type %s%s" % (json.dumps(action.get("text", "")),
                                       " then Enter" if action.get("enter", True) else " (no Enter)"))
        return ", then ".join(bits)
    if k == "kill":
        return "close (end its shell and agent; its own children are left alone)"
    if k == "place":
        if action.get("frame"):
            return "move into frame %s" % json.dumps(action.get("frame_name") or action["frame"])
        return "move to %s" % action.get("pos")
    return str(k)


# --- grants --------------------------------------------------------------------

def grants(api, now=None):
    """Live grants: [{id, requester, sessions, kind, until, by}]."""
    now = now or time.time()
    out = []
    d = adir(api)
    try:
        names = os.listdir(d)
    except OSError:
        return out
    for n in names:
        if not n.endswith(".decision.json"):
            continue
        rid = n[:-len(".decision.json")]
        if not RID.match(rid):
            continue
        dec = _load(os.path.join(d, n)) or {}
        req = _load(_path(api, rid, "request")) or {}
        if not _decision_valid(req, dec) or dec.get("decision") != "approve":
            continue
        minutes = int(dec.get("grant_minutes") or 0)
        kind = req["action"]["kind"]
        if minutes <= 0 or kind == "kill":
            continue
        until = float(dec["ts"]) + 60 * min(minutes, max(GRANT_MINUTES))
        if until > now:
            out.append({"id": rid, "requester": req["requester"]["session"],
                        "sessions": list(dec.get("sessions") or []), "kind": kind,
                        "until": int(until), "by": dec.get("by")})
    return out


def grant_for(api, requester, target, kind):
    if not requester or not target or kind == "kill":
        return None
    for g in grants(api):
        if g["requester"] == requester and g["kind"] == kind and target in g["sessions"]:
            return g
    return None


def allowed(api, t, kind):
    """Why the calling agent may act on termling t without asking: "child",
    a grant id, or None (it must ask)."""
    me = api.my_session()
    sess = (t or {}).get("session") or ""
    if me and sess and api._is_descendant(sess, me):
        return "child"
    g = grant_for(api, me, sess, kind)
    return ("grant:" + g["id"]) if g else None


# --- validating a decision -----------------------------------------------------

def _decision_valid(req, dec):
    """A decision counts only if it names this request, came while the request
    was open, and approves only termlings that were asked about."""
    if not req or not dec or dec.get("id") != req.get("id"):
        return False
    if dec.get("decision") not in ("approve", "deny"):
        return False
    try:
        ts = float(dec["ts"])
    except (KeyError, TypeError, ValueError):
        return False
    if not (float(req["ts"]) - 5 <= ts <= float(req["expires"])):
        return False
    asked = {t["session"] for t in req.get("needs", [])}
    if not set(dec.get("sessions") or []) <= asked:
        return False
    if dec.get("decision") == "approve" and req["action"]["kind"] == "kill" and dec.get("grant_minutes"):
        return False
    return True


# --- doing it ------------------------------------------------------------------

def _do(api, t, action):
    """Run the action on one termling (looked up again by session)."""
    sess = t["session"]
    cur = api._term(sess)
    if cur is None:
        raise ValueError("termling %s is gone" % sess)
    k = action["kind"]
    if k == "send":
        cur = api._reattached(cur)
        for key in action.get("keys") or []:
            api._kitten("send-key", "--match", "id:%d" % int(cur["pane_id"]), str(key))
        text = str(action.get("text") or "")
        if text or not action.get("keys"):
            api._type(cur, text, bool(action.get("enter", True)))
        return {"ok": True}
    if k == "place":
        cmd = {"cmd": "place", "id": cur["id"], "teleport": bool(action.get("teleport", False))}
        if action.get("frame"):
            cmd["zone"] = action["frame"]
        if action.get("pos"):
            cmd["pos"] = action["pos"]
        api.send(api.CMDS, cmd)
        return {"ok": True}
    if k == "kill":
        return {"ok": True, "killed": api._end_sessions([sess])}
    raise ValueError("unknown action %r" % k)


def run_on(api, targets, action):
    out = {}
    for t in targets:
        try:
            out[t["session"]] = _do(api, t, action)
        except Exception as e:
            out[t["session"]] = {"ok": False, "error": str(e)}
    return out


def execute(api, rid):
    """Carry out a decided request, once. Returns its result, or None while the
    user hasn't decided. Safe to call from several processes: one claims it."""
    res = _load(_path(api, rid, "result"))
    if res:
        return res
    req = _load(_path(api, rid, "request"))
    if not req:
        raise ValueError("no approval request %r" % rid)
    dec = _load(_path(api, rid, "decision"))
    now = time.time()
    if dec is None:
        if now <= float(req["expires"]) and not os.path.exists(_path(api, rid, "cancel")):
            return None
        cancelled = os.path.exists(_path(api, rid, "cancel"))
        dec = {"id": rid, "decision": "deny", "ts": now, "sessions": [],
               "by": "cancelled" if cancelled else "expired",
               "via": "the Cove could not show it" if cancelled else "no answer within %d min" % (EXPIRE_S // 60)}
    try:
        fd = os.open(_path(api, rid, "lock"), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
    except FileExistsError:
        # Someone else is running it; wait for their result.
        for _ in range(600):
            res = _load(_path(api, rid, "result"))
            if res:
                return res
            time.sleep(0.2)
        raise ValueError("approval %s is still being carried out" % rid)
    if dec.get("by") not in ("expired", "cancelled") and not _decision_valid(req, dec):
        dec = {"id": rid, "decision": "deny", "ts": now, "sessions": [], "by": "invalid decision file",
               "via": "rejected: it did not match the request"}
    approved = dec["decision"] == "approve"
    ok_sessions = set(dec.get("sessions") or []) if approved else set()
    unticked = [t["session"] for t in req["needs"] if t["session"] not in ok_sessions]
    grant = int(dec.get("grant_minutes") or 0) if approved else 0
    log("decided", id=rid, requester=req["requester"], decision=dec["decision"],
        approved=sorted(ok_sessions), unticked=unticked if approved else [],
        grant_minutes=grant, by=dec.get("by"), via=dec.get("via"))
    results = {}
    if approved and ok_sessions:
        targets = [t for t in req["needs"] if t["session"] in ok_sessions] + list(req.get("allowed", []))
        results = run_on(api, targets, req["action"])
        log("executed", id=rid, requester=req["requester"], action=req["action"],
            results=results, approved_by=dec.get("by"))
    status = "approved" if approved and ok_sessions else ("expired" if dec.get("by") == "expired" else "denied")
    res = {"request_id": rid, "status": status, "action": describe(req["action"]),
           "approved": sorted(ok_sessions), "denied": unticked if approved else [t["session"] for t in req["needs"]],
           "results": results, "decided_by": dec.get("by"), "decided_at": int(float(dec["ts"]))}
    if grant and req["action"]["kind"] != "kill":
        res["grant"] = {"minutes": grant, "sessions": sorted(ok_sessions), "kind": req["action"]["kind"],
                        "until": int(float(dec["ts"]) + 60 * grant)}
    _write(_path(api, rid, "result"), res)
    return res


def _await(api, rid, wait):
    deadline = time.time() + max(0.0, wait)
    decided_at = None
    while True:
        res = _load(_path(api, rid, "result"))
        if res:
            return res
        req = _load(_path(api, rid, "request")) or {}
        if os.path.exists(_path(api, rid, "decision")) or (req and time.time() > float(req.get("expires", 0))):
            # The Cove starts the executor; take over if it hasn't within a few seconds.
            decided_at = decided_at or time.time()
            if time.time() - decided_at > 3:
                res = execute(api, rid)
                if res:
                    return res
        if time.time() >= deadline:
            return {"request_id": rid, "status": "pending",
                    "hint": "Waiting for the user in the Cove. Call request_status(request_id) to wait again."}
        time.sleep(0.25)


# --- the tools -----------------------------------------------------------------

def _action(api, args):
    kind = str(args.get("action") or "")
    if kind not in KINDS:
        raise ValueError("action must be one of %s" % ", ".join(KINDS))
    a = {"kind": kind}
    if kind == "send":
        text = args.get("text")
        keys = [str(k) for k in (args.get("keys") or [])]
        if text in (None, "") and not keys:
            raise ValueError("send needs text and/or keys")
        a.update(text=str(text or ""), keys=keys, enter=bool(args.get("enter", True)))
    elif kind == "place":
        if args.get("frame"):
            zid, _ = api._container_rect(str(args["frame"]))
            a.update(frame=zid, frame_name=str(args["frame"]))
        elif args.get("pos"):
            a["pos"] = [float(v) for v in args["pos"]][:2]
        else:
            raise ValueError("place needs frame or pos")
        a["teleport"] = bool(args.get("teleport", False))
    return a


def request(api, args):
    reason = str(args.get("reason") or "").strip()
    if not reason:
        raise ValueError("give a reason: the user sees it on the approval card")
    me_t = api.require_me()
    me = me_t.get("session") or api.my_session()
    if not me:
        raise ValueError("no COVE_SESSION: can't tell the user who is asking")
    refs = args.get("targets") or []
    if isinstance(refs, (str, int)):
        refs = [refs]
    if not refs:
        raise ValueError("targets: the termlings to act on (id, name or session)")
    if len(refs) > MAX_TARGETS:
        raise ValueError("at most %d targets per request" % MAX_TARGETS)
    action = _action(api, args)
    targets, missing, seen = [], [], set()
    for r in refs:
        t = api._term(r)
        if t is None or not t.get("session"):
            missing.append(str(r))
        elif t["session"] not in seen:
            seen.add(t["session"])
            targets.append(t)
    if missing:
        raise ValueError("no termling (with a session) for: %s" % ", ".join(missing))
    ok, needs = [], []
    for t in targets:
        why = allowed(api, t, action["kind"])
        (ok if why else needs).append(dict(_who(t), allowed_by=why) if why else _who(t))
    if not needs:
        results = run_on(api, ok, action)
        for t in ok:
            log("acted", requester=_who(me_t), target=t["session"], action=action,
                allowed_by=t["allowed_by"], reason=reason, result=results.get(t["session"]))
        return {"status": "allowed", "action": describe(action), "results": results,
                "allowed_by": {t["session"]: t["allowed_by"] for t in ok}}
    mine = [n for n in _open_requests(api) if n.get("requester", {}).get("session") == me]
    if len(mine) >= MAX_OPEN:
        raise ValueError("you already have %d approval requests waiting for the user; "
                         "wait on those (request_status) first" % len(mine))
    rid = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    now = time.time()
    req = {"id": rid, "ts": now, "expires": now + EXPIRE_S, "requester": _who(me_t),
           "action": action, "summary": describe(action), "reason": reason[:2000],
           "needs": needs, "allowed": ok}
    _write(_path(api, rid, "request"), req)
    log("requested", id=rid, requester=req["requester"], action=action, reason=req["reason"],
        targets=[t["session"] for t in needs], already_allowed=[t["session"] for t in ok])
    try:
        api.send(api.CMDS, {"cmd": "approval_open", "id": rid})
    except ValueError as e:
        if "unknown command" in str(e):
            # This Cove can't show the card: never leave a request nobody can answer.
            open(_path(api, rid, "cancel"), "w").close()
            execute(api, rid)
            raise ValueError("this Cove has no approval card yet (update and reload it); request denied")
    try:
        api._notify(me_t, "needs_you", "asks to %s on %d termling%s: %s" % (
            describe(action)[:80], len(needs), "" if len(needs) == 1 else "s", reason[:120]))
    except Exception:
        pass
    wait = min(float(args.get("wait", 300)), float(EXPIRE_S))
    return _await(api, rid, wait)


def status(api, args):
    rid = str(args.get("request_id") or "")
    req = _load(_path(api, rid, "request")) if RID.match(rid) else None
    if not req:
        raise ValueError("no approval request %r" % rid)
    me = api.my_session()
    if req["requester"].get("session") != me:
        raise ValueError("approval request %s isn't yours" % rid)
    return _await(api, rid, min(float(args.get("wait", 300)), float(EXPIRE_S)))


def _open_requests(api):
    out = []
    try:
        names = sorted(os.listdir(adir(api)))
    except OSError:
        return out
    now = time.time()
    for n in names:
        if n.endswith(".request.json"):
            rid = n[:-len(".request.json")]
            if not RID.match(rid):
                continue
            if any(os.path.exists(_path(api, rid, k)) for k in ("decision", "result", "cancel")):
                continue
            req = _load(os.path.join(adir(api), n))
            if req and now <= float(req.get("expires", 0)):
                out.append(req)
    return out
